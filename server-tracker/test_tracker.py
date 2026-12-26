"""Offline protocol regressions. All sockets and HTTP requests are mocked."""
import importlib.util
import json
from pathlib import Path
import socket
import unittest
from unittest.mock import MagicMock, call, patch


SPEC = importlib.util.spec_from_file_location("dutymapper_tracker_under_test", Path(__file__).with_name("tracker.py"))
tracker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tracker)

IP, PORT = "158.69.3.22", 25565
NONCE = "0123456789abcdef"
PREFIX = b"\xff\xff\xff\xff"


def info_line(values):
    return ("\\" + "\\".join(str(part) for pair in values.items() for part in pair)).encode("latin-1")


def packet(header, values, players=()):
    return PREFIX + header + b"\n" + info_line(values) + b"\n" + b"\n".join(players)


def iw4x_info(**overrides):
    info = {
        "challenge": NONCE, "gamename": "IW4", "hostname": "^1>XI<^7ShatterpointMW2",
        "clients": "2", "bots": "10", "sv_maxclients": "18", "gametype": "ftag",
        "mapname": "mp_afghan", "sv_running": "1", "matchtype": "2",
        "protocol": "153", "version": "r5510", "fs_game": "mods/shatterpoint",
    }
    info.update(overrides)
    return info


def http_response(body):
    response = MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = json.dumps(body).encode()
    return response


class AskTests(unittest.TestCase):
    def test_connects_exact_udp_endpoint_before_sending_and_validates_response(self):
        sock = MagicMock()
        wire = packet(b"infoResponse", iw4x_info())
        sock.recv.return_value = wire
        with patch.object(tracker.socket, "socket", return_value=sock) as factory, \
                patch.object(tracker.time, "monotonic", side_effect=[10.0, 10.042]):
            lines, rtt = tracker.ask(IP, PORT, b"getinfo\n" + NONCE.encode(),
                                     expected=b"infoResponse", challenge=NONCE)
        factory.assert_called_once_with(socket.AF_INET, socket.SOCK_DGRAM)
        # Connected UDP's kernel filtering restricts recv() to this exact source.
        sock.assert_has_calls([
            call.settimeout(2.5), call.connect((IP, PORT)),
            call.send(PREFIX + b"getinfo\n" + NONCE.encode()), call.recv(65535), call.close(),
        ])
        sock.recvfrom.assert_not_called()
        self.assertEqual(lines, wire.split(b"\n"))
        self.assertEqual(rtt, 42)

    def test_rejects_wrong_response_header_or_missing_prefix(self):
        for wire in [
            packet(b"statusResponse", iw4x_info()),
            packet(b"print", iw4x_info()),
            packet(b"infoResponse", iw4x_info())[4:],
            PREFIX + b"infoResponse",
        ]:
            with self.subTest(wire=wire[:32]):
                sock = MagicMock()
                sock.recv.return_value = wire
                with patch.object(tracker.socket, "socket", return_value=sock):
                    result = tracker.ask(IP, PORT, b"getinfo\n" + NONCE.encode(), tries=1,
                                         expected=b"infoResponse", challenge=NONCE)
                self.assertEqual(result, (None, None))
                sock.close.assert_called_once()

    def test_rejects_missing_or_wrong_nonce(self):
        for returned_nonce in [None, "old-response"]:
            with self.subTest(nonce=returned_nonce):
                values = iw4x_info()
                if returned_nonce is None:
                    values.pop("challenge")
                else:
                    values["challenge"] = returned_nonce
                sock = MagicMock()
                sock.recv.return_value = packet(b"infoResponse", values)
                with patch.object(tracker.socket, "socket", return_value=sock):
                    result = tracker.ask(IP, PORT, b"getinfo\n" + NONCE.encode(), tries=1,
                                         expected=b"infoResponse", challenge=NONCE)
                self.assertEqual(result, (None, None))

    def test_retries_with_fresh_socket_after_mismatched_nonce(self):
        first, second = MagicMock(), MagicMock()
        first.recv.return_value = packet(b"infoResponse", iw4x_info(challenge="stale"))
        second.recv.return_value = packet(b"infoResponse", iw4x_info())
        with patch.object(tracker.socket, "socket", side_effect=[first, second]):
            lines, _ = tracker.ask(IP, PORT, b"getinfo\n" + NONCE.encode(),
                                   expected=b"infoResponse", challenge=NONCE)
        self.assertEqual(tracker.cvars(lines[1])["challenge"], NONCE)
        first.close.assert_called_once()
        second.close.assert_called_once()

    def test_timeout_closes_socket_and_returns_no_response(self):
        sock = MagicMock()
        sock.recv.side_effect = socket.timeout()
        with patch.object(tracker.socket, "socket", return_value=sock):
            self.assertEqual(tracker.ask(IP, PORT, b"getinfo\n" + NONCE.encode(), tries=1), (None, None))
        sock.close.assert_called_once()


class IW4xHttpTests(unittest.TestCase):
    def test_exact_bot_flags_preserve_zero_ping_humans(self):
        roster = [
            {"name": "Human " + str(i), "score": -2, "ping": 0, "test_client": flag}
            for i, flag in enumerate([0, "0", False])
        ] + [
            {"name": "Bot " + str(i), "score": 5, "ping": 100, "test_client": flag}
            for i, flag in enumerate([1, "1", True])
        ]
        response = http_response({"status": {"gamename": "IW4", "matchtype": "2"}, "players": roster})
        with patch.object(tracker.urllib.request, "urlopen", return_value=response) as open_url:
            status, players = tracker.iw4x_http_status(IP, PORT)
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, f"http://{IP}:{PORT}/info")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(open_url.call_args.kwargs, {"timeout": 2.5})
        response.read.assert_called_once_with(262145)
        self.assertEqual(status["gamename"], "IW4")
        self.assertEqual([p["bot"] for p in players], [False] * 3 + [True] * 3)
        self.assertEqual(players[0]["ping"], 0)
        self.assertEqual(players[0]["score"], -2)

    def test_rejects_wrong_game_missing_bot_flags_and_bad_roster(self):
        cases = [
            {"status": {"gamename": "T6"}, "players": []},
            {"status": {"gamename": "IW4"}, "players": None},
            {"status": {"gamename": "IW4"}, "players": [{"name": "No flag"}]},
            {"status": {"gamename": "IW4"}, "players": [{"test_client": "unknown"}]},
            {"status": {"gamename": "IW4"}, "players": [{"test_client": 2}]},
            {"status": {"gamename": "IW4"}, "players": [{"test_client": 0}] * 129},
        ]
        for body in cases:
            with self.subTest(body=str(body)[:120]), \
                    patch.object(tracker.urllib.request, "urlopen", return_value=http_response(body)):
                with self.assertRaises(ValueError):
                    tracker.iw4x_http_status(IP, PORT)

    def test_rejects_oversized_http_response(self):
        response = http_response({})
        response.read.return_value = b" " * 262145
        with patch.object(tracker.urllib.request, "urlopen", return_value=response):
            with self.assertRaisesRegex(ValueError, "too large"):
                tracker.iw4x_http_status(IP, PORT)


class IW4xCheckTests(unittest.TestCase):
    def run_check(self, info=None, rows=None, http=None, http_error=None):
        info = iw4x_info() if info is None else info
        first = (packet(b"infoResponse", info).split(b"\n"), 24) if info else (None, None)
        second = (rows, 25) if rows else (None, None)
        with patch.object(tracker.secrets, "token_hex", return_value=NONCE), \
                patch.object(tracker, "ask", side_effect=[first, second]) as ask, \
                patch.object(tracker, "iw4x_http_status", return_value=http,
                             side_effect=http_error) as get_http:
            report = tracker.check(IP, PORT, "iw4x")
        return report, ask, get_http

    def test_http_roster_provides_exact_counts_and_metadata(self):
        report, _, _ = self.run_check(http=({"gamename": "IW4", "matchtype": "2", "mapname": "mp_rust"}, [
            {"name": "Spectating human", "score": 0, "ping": 0, "bot": False},
            {"name": "Player", "score": 20, "ping": 55, "bot": False},
            {"name": "Bot", "score": 4, "ping": 0, "bot": True},
        ]))
        self.assertTrue(report["online"])
        self.assertEqual(report["game"], "iw4x")
        self.assertEqual(report["info"]["g_humanplayers"], "2")
        self.assertEqual(report["info"]["iw4x_bots"], "1")
        self.assertEqual(report["info"]["iw4x_counts_source"], "http")
        self.assertEqual(report["info"]["mapname"], "mp_rust")
        self.assertFalse(report["players"][0]["bot"])

    def test_udp_fallback_does_not_subtract_bots_or_spectators(self):
        report, ask, get_http = self.run_check(http_error=OSError("HTTP disabled"))
        self.assertTrue(report["online"])
        self.assertEqual(report["info"]["g_humanplayers"], "2")
        self.assertEqual(report["info"]["iw4x_bots_and_spectators"], "10")
        self.assertNotIn("iw4x_bots", report["info"])
        self.assertEqual(report["info"]["iw4x_counts_source"], "udp")
        self.assertEqual(report["info"]["sv_hostname"], "^1>XI<^7ShatterpointMW2")
        self.assertEqual(report["info"]["g_gametype"], "ftag")
        self.assertEqual(report["players"], [])
        self.assertEqual(report["rtt_ms"], 24)
        ask.assert_has_calls([
            call(IP, PORT, b"getinfo\n" + NONCE.encode(), expected=b"infoResponse", challenge=NONCE),
            call(IP, PORT, b"getstatus\n" + NONCE.encode(), tries=1, expected=b"statusResponse", challenge=NONCE),
        ])
        get_http.assert_called_once_with(IP, PORT)

    def test_valid_udp_status_rows_do_not_use_ping_as_bot_flag(self):
        rows = packet(b"statusResponse", {"gamename": "IW4", "challenge": NONCE},
                      [b'0 0 "Zero ping human"', b'-3 65 "Another human"', b'malformed row']).split(b"\n")
        report, _, _ = self.run_check(rows=rows, http_error=OSError())
        self.assertEqual(len(report["players"]), 2)
        self.assertEqual(report["players"][0], {"name": "Zero ping human", "score": 0, "ping": 0, "bot": False})
        self.assertEqual(report["info"]["g_humanplayers"], "2")

    def test_wrong_game_status_roster_is_ignored_after_valid_getinfo(self):
        rows = packet(b"statusResponse", {"gamename": "T6"}, [b'1 30 "Wrong game player"']).split(b"\n")
        report, _, _ = self.run_check(rows=rows, http_error=OSError())
        self.assertTrue(report["online"])
        self.assertEqual(report["players"], [])

    def test_wrong_game_or_nonrunning_getinfo_is_offline(self):
        for values in [iw4x_info(gamename="T6"), iw4x_info(gamename=""),
                       iw4x_info(sv_running="0"), iw4x_info(matchtype="0"), {}]:
            with self.subTest(info=values):
                report, ask, get_http = self.run_check(info=values, http_error=OSError())
                self.assertEqual(report, {"ip": IP, "port": PORT, "game": "iw4x", "online": False})
                self.assertEqual(ask.call_count, 1)
                get_http.assert_not_called()

    def test_http_nonrunning_match_is_offline(self):
        report, _, _ = self.run_check(http=({"gamename": "IW4", "matchtype": "0"}, []))
        self.assertFalse(report["online"])

    def test_empty_http_roster_is_online_with_zero_counts(self):
        report, _, _ = self.run_check(http=({"gamename": "IW4", "matchtype": "2"}, []))
        self.assertTrue(report["online"])
        self.assertEqual(report["info"]["g_humanplayers"], "0")
        self.assertEqual(report["info"]["iw4x_bots"], "0")


class CoD4RegressionTests(unittest.TestCase):
    def test_legacy_banner_signature_remains_stable(self):
        report = {"online": True, "info": {"mapname": "mp_fallenx", "g_gametype": "ftag",
                  "sv_hostname": "XI", "g_humanplayers": "2"}, "players": [{}, {}, {}]}
        expected = (f"{tracker.BANNER_STYLE}|mp_fallenx|ftag|XI", "3|2")
        self.assertEqual(tracker.looks(report), expected)
        report["game"] = "cod4"
        self.assertEqual(tracker.looks(report), expected)

    def test_iw4x_banner_signature_tracks_bot_totals_and_count_source(self):
        report = {"online": True, "game": "iw4x", "info": {"mapname": "mp_afghan", "g_gametype": "ftag",
                  "sv_hostname": "XI MW2", "g_humanplayers": "0", "iw4x_bots": "10",
                  "iw4x_counts_source": "http"}, "players": [{}] * 10}
        self.assertEqual(tracker.looks(report)[1], "10|0|10|http")
        report["online"] = False
        self.assertEqual(tracker.looks(report), (f"{tracker.BANNER_STYLE}|offline", ""))

    def test_existing_cod4_queries_player_rows_and_human_count_remain_supported(self):
        rows = packet(b"statusResponse", {"sv_hostname": "XI CoD4X", "mapname": "mp_fallenx", "g_gametype": "ftag"},
                      [b'40 64 "Human"', b'5 0 "Bot"', b'-2 40 "^1Colour player"']).split(b"\n")
        more = packet(b"infoResponse", {"g_humanplayers": "2"}).split(b"\n")
        with patch.object(tracker, "ask", side_effect=[(rows, 35), (more, 30)]) as ask, \
                patch.object(tracker, "check_iw4x") as iw4x:
            report = tracker.check("158.69.3.22", 28984)
        ask.assert_has_calls([call("158.69.3.22", 28984, b"getstatus"),
                              call("158.69.3.22", 28984, b"getinfo xxx", tries=1)])
        iw4x.assert_not_called()
        self.assertTrue(report["online"])
        self.assertEqual(report["info"]["g_humanplayers"], "2")
        self.assertEqual(len(report["players"]), 3)
        self.assertEqual(report["players"][2]["score"], -2)
        self.assertEqual(report["rtt_ms"], 35)

    def test_cod4x_summary_when_full_roster_is_lost(self):
        data = {"hostname": "^1XI", "gametype": "ftag", "mapname": "mp_compact",
                "sv_maxclients": "40", "clients": "38", "g_humanplayers": "38", "challenge": NONCE}
        reply = packet(b"infoResponse", data).split(b"\n")
        with patch.object(tracker.secrets, "token_hex", return_value=NONCE), \
                patch.object(tracker, "ask", side_effect=[(None, None), (reply, 34)]) as ask:
            result = tracker.check(IP, PORT)
        ask.assert_called_with(IP, PORT, b"getinfo " + NONCE.encode() + b"\n",
                               expected=b"infoResponse", challenge=NONCE)
        self.assertTrue(result["online"])
        self.assertEqual(result["players"], [])
        self.assertEqual(result["info"]["sv_hostname"], "^1XI")
        self.assertEqual(result["info"]["g_gametype"], "ftag")
        self.assertEqual(result["info"]["mapname"], "mp_compact")
        self.assertEqual(result["rtt_ms"], 34)
        self.assertEqual(tracker.looks(result)[1], "38|38|getinfo")

    def test_cod4x_summary_rejects_missing_or_contradictory_counts(self):
        valid = {"hostname": "XI", "gametype": "ftag", "mapname": "mp_compact",
                 "sv_maxclients": "40", "clients": "12", "g_humanplayers": "2"}
        for key, value in [("mapname", ""), ("g_humanplayers", "13"), ("clients", "41"),
                           ("sv_maxclients", "999"), ("g_humanplayers", ""), ("clients", "-1")]:
            reply = packet(b"infoResponse", {**valid, key: value}).split(b"\n")
            with self.subTest(key=key, value=value), \
                    patch.object(tracker, "ask", side_effect=[(None, None), (reply, 20)]):
                self.assertFalse(tracker.check(IP, PORT)["online"])

    def test_cod4_timeout_stays_offline(self):
        with patch.object(tracker, "ask", return_value=(None, None)):
            self.assertEqual(tracker.check(IP, 28984), {"ip": IP, "port": 28984, "online": False})


class T4CheckTests(unittest.TestCase):
    """World at War on Plutonium T4: replies as server 158.69.3.22:28963 sends them."""
    STATUS = {"fs_game": "mods/mp_xi_freezetag", "g_gametype": "tdm", "gamename": "PT4MP", "mapname": "mp_deadline",
              "shortversion": "r5417", "sv_hostname": ">XI< SHATTERPOINT", "sv_maxclients": "42", "challenge": NONCE}
    INFO = {"challenge": NONCE, "hostname": ">XI< SHATTERPOINT", "mapname": "mp_deadline", "sv_maxclients": "42", "gametype": "tdm"}

    def run_t4(self, status, info=None):
        replies = [(packet(b"statusResponse", *status).split(b"\n"), 41) if status else (None, None),
                   (packet(b"infoResponse", info).split(b"\n"), 40) if info else (None, None)]
        with patch.object(tracker.secrets, "token_hex", return_value=NONCE), \
                patch.object(tracker, "ask", side_effect=replies) as ask:
            return tracker.check(IP, 28963, "t4"), ask

    def test_roster_with_people_and_bots(self):
        report, ask = self.run_t4((self.STATUS, [b'5 48 "^1Player"', b'0 999 "bot0"', b'0 0 "Local"']))
        ask.assert_called_once_with(IP, 28963, b"getstatus " + NONCE.encode(), tries=3,
                                    expected=b"statusResponse", challenge=NONCE)
        self.assertEqual((report["game"], report["online"], report["rtt_ms"]), ("t4", True, 41))
        self.assertEqual(report["info"]["mapname"], "mp_deadline")
        self.assertEqual([p["ping"] for p in report["players"]], [48, 999, 0])
        self.assertEqual(tracker.looks(report)[1], "3||2")

    def test_empty_server_is_online(self):
        report, _ = self.run_t4((self.STATUS,))
        self.assertTrue(report["online"])
        self.assertEqual(report["players"], [])

    def test_other_games_are_not_world_at_war(self):
        for name in ("PT6MP", "Call of Duty 4", "IW4"):
            with self.subTest(name=name):
                report, _ = self.run_t4(({**self.STATUS, "gamename": name},))
                self.assertFalse(report["online"])
        report, _ = self.run_t4(({**self.STATUS, "gamename": "Call of Duty: World at War"},))
        self.assertTrue(report["online"])

    def test_lost_roster_is_neither_offline_nor_empty(self):
        self.assertIsNone(self.run_t4(None, self.INFO)[0])

    def test_no_answer_is_offline(self):
        self.assertEqual(self.run_t4(None)[0], {"ip": IP, "port": 28963, "game": "t4", "online": False})


T6_PORT = 28962


def t6_info(**overrides):
    values = {"gamename": "PT6MP", "hostname": "XI BO2", "mapname": "mp_raid",
              "gametype": "tdm", "sv_maxclients": "18", "fs_game": "mods/shatterpoint"}
    values.update(overrides)
    return values


class T6CheckTests(unittest.TestCase):
    def run_t6(self, status=None, info=None, players=(), ip=IP, headers=(b"statusResponse", b"infoResponse")):
        sockets = [MagicMock(), MagicMock()]
        for sock, values, header, roster in zip(sockets, [status, info], headers, [players, ()]):
            if values is None:
                sock.recv.side_effect = socket.timeout()
            else:
                sock.recv.return_value = packet(header, values, roster)
        with patch.object(tracker.socket, "socket", side_effect=sockets) as factory, \
                patch.object(tracker.secrets, "token_hex", return_value=NONCE), \
                patch.object(tracker, "t6_snapshot", return_value=None), \
                patch.object(tracker.urllib.request, "urlopen", side_effect=AssertionError("T6 must not use HTTP")):
            report = tracker.check(ip, T6_PORT, "t6")
        return report, sockets, factory

    def test_exact_endpoint_nul_commands_and_normalized_status(self):
        report, sockets, _ = self.run_t6(status=t6_info(), info=t6_info(clients="2"),
                                        players=[b'9 0 "Zero ping player"', b'-1 60 "Player"'])
        self.assertTrue(report["online"])
        self.assertEqual(report["game"], "t6")
        for sock in sockets:
            sock.connect.assert_called_once_with((IP, T6_PORT))
            sock.close.assert_called_once()
        sockets[0].send.assert_called_once_with(PREFIX + b"getstatus\0")
        sockets[1].send.assert_called_once_with(PREFIX + b"getinfo " + NONCE.encode() + b"\0")
        self.assertEqual(report["info"]["sv_hostname"], "XI BO2")
        self.assertEqual(report["info"]["g_gametype"], "tdm")
        self.assertEqual(report["info"]["mapname"], "mp_raid")
        self.assertEqual(report["info"]["sv_maxclients"], "18")
        self.assertEqual(report["info"]["fs_game"], "mods/shatterpoint")
        self.assertEqual(report["info"]["t6_clients"], "2")
        self.assertEqual(report["info"]["t6_counts_source"], "udp")
        self.assertEqual(report["info"]["g_humanplayers"], "2")
        self.assertEqual(report["info"]["t6_bots"], "0")
        self.assertTrue(all(p["bot"] is False for p in report["players"]))
        self.assertEqual(report["players"][0]["ping"], 0)

    def test_getinfo_fallback_without_echoed_challenge(self):
        report, _, _ = self.run_t6(info=t6_info(clients="7"))
        self.assertTrue(report["online"])
        self.assertEqual(report["info"]["t6_clients"], "7")
        self.assertEqual(report["players"], [])
        self.assertNotIn("g_humanplayers", report["info"])
        self.assertNotIn("t6_bots", report["info"])

    def test_rejects_supplied_mismatched_challenge(self):
        report, _, _ = self.run_t6(info=t6_info(clients="2", challenge="old-query"))
        self.assertFalse(report["online"])

    def test_rejects_wrong_headers_or_missing_oob_prefix(self):
        for headers in [(b"infoResponse", b"statusResponse"), (b"print", b"print")]:
            with self.subTest(headers=headers):
                report, _, _ = self.run_t6(status=t6_info(), info=t6_info(), headers=headers)
                self.assertFalse(report["online"])
        sock = MagicMock()
        sock.recv.return_value = packet(b"statusResponse", t6_info())[4:]
        with patch.object(tracker, "t6_snapshot", return_value=None), \
                patch.object(tracker.socket, "socket", return_value=sock), \
                patch.object(tracker.secrets, "token_hex", return_value=NONCE):
            self.assertFalse(tracker.check(IP, T6_PORT, "t6")["online"])

    def test_wrong_status_header_can_fall_back_to_valid_getinfo(self):
        report, _, _ = self.run_t6(status=t6_info(), info=t6_info(clients="4"),
                                  headers=(b"print", b"infoResponse"))
        self.assertTrue(report["online"])
        self.assertEqual(report["info"]["t6_clients"], "4")

    def test_explicit_different_identity_is_rejected_even_on_known_endpoint(self):
        for identity in ["IW4", "Call of Duty 4", "IW5", "unknown-game"]:
            with self.subTest(identity=identity):
                report, _, factory = self.run_t6(status=t6_info(gamename=identity), info=t6_info())
                self.assertFalse(report["online"])
                self.assertEqual(factory.call_count, 1)
        report, _, _ = self.run_t6(status=t6_info(), info=t6_info(gamename="IW4"))
        self.assertFalse(report["online"])

    def test_registered_target_can_omit_identity_and_accept_both_t6_modes(self):
        status = t6_info()
        status.pop("gamename")
        report, _, _ = self.run_t6(status=status, players=[b'1 30 "Player"'])
        self.assertTrue(report["online"])
        self.assertEqual(report["info"]["t6_clients"], "1")
        self.assertNotIn("gamename", report["info"])
        report, _, _ = self.run_t6(status=status, info=t6_info(clients="1"), ip="192.0.2.10")
        self.assertTrue(report["online"])
        report, _, _ = self.run_t6(status=status, ip="192.0.2.10")
        self.assertTrue(report["online"])
        for identity in ["PT6", "PT6MP", "PT6ZM", "T6ZM", "PlutoniumT6ZM"]:
            with self.subTest(identity=identity):
                report, _, _ = self.run_t6(info=t6_info(gamename=identity, clients="2"), ip="192.0.2.10")
                self.assertTrue(report["online"])

    def test_valid_status_cvar_aliases_and_nul_termination(self):
        status = {"gamename": "T6", "sv_hostname": "XI status", "g_gametype": "ftag",
                  "mapname": "mp_hijacked", "maxclients": "18\0"}
        report, _, _ = self.run_t6(status=status, players=[b'2 15 "Player"\0'])
        self.assertTrue(report["online"])
        self.assertEqual(report["info"]["sv_hostname"], "XI status")
        self.assertEqual(report["info"]["g_gametype"], "ftag")
        self.assertEqual(report["info"]["sv_maxclients"], "18")
        self.assertEqual(report["info"]["t6_clients"], "1")

    def test_malformed_reported_counts_remain_unknown_without_status_roster(self):
        for value in ["-1", "129", "100000", "1.5", "NaN", " 2", "", "two"]:
            with self.subTest(value=value):
                report, _, _ = self.run_t6(info=t6_info(clients=value, g_humanplayers=value, sv_maxclients=value))
                self.assertTrue(report["online"])
                self.assertNotIn("t6_clients", report["info"])
                self.assertNotIn("g_humanplayers", report["info"])
                self.assertNotIn("t6_bots", report["info"])
                self.assertNotIn("sv_maxclients", report["info"])

    def test_invalid_reported_clients_falls_back_to_complete_status_roster(self):
        report, _, _ = self.run_t6(status=t6_info(clients="999"), players=[b'1 0 "Player"'])
        self.assertEqual(report["info"]["t6_clients"], "1")
        self.assertEqual(report["info"]["g_humanplayers"], "1")

    def test_partial_roster_is_not_a_total_count(self):
        report, _, _ = self.run_t6(status=t6_info(), players=[b'1 0 "Player"', b'malformed row'])
        self.assertTrue(report["online"])
        self.assertEqual(len(report["players"]), 1)
        self.assertNotIn("t6_clients", report["info"])
        self.assertNotIn("g_humanplayers", report["info"])

    def test_explicit_human_count_is_preserved_without_guessed_bot_total(self):
        report, _, _ = self.run_t6(info=t6_info(clients="12", g_humanplayers="2", bots="10", t6_bots="10"))
        self.assertEqual(report["info"]["t6_clients"], "12")
        self.assertEqual(report["info"]["g_humanplayers"], "2")
        self.assertNotIn("t6_bots", report["info"])
        report, _, _ = self.run_t6(info=t6_info(clients="2", g_humanplayers="3"))
        self.assertNotIn("g_humanplayers", report["info"])

    def test_reported_zero_clients_has_safe_zero_split(self):
        report, _, _ = self.run_t6(info=t6_info(clients="0"))
        self.assertEqual(report["info"]["t6_clients"], "0")
        self.assertEqual(report["info"]["g_humanplayers"], "0")
        self.assertEqual(report["info"]["t6_bots"], "0")

    def test_map_change_does_not_reuse_previous_map_roster(self):
        report, _, _ = self.run_t6(status=t6_info(), info=t6_info(mapname="mp_hijacked"), players=[b'1 20 "Player"'])
        self.assertTrue(report["online"])
        self.assertEqual(report["players"], [])
        self.assertNotIn("t6_clients", report["info"])

    def test_unanswered_or_nonrunning_endpoint_is_offline(self):
        expected = {"ip": IP, "port": T6_PORT, "game": "t6", "online": False}
        report, _, _ = self.run_t6()
        self.assertEqual(report, expected)
        report, _, _ = self.run_t6(info=t6_info(sv_running="0"))
        self.assertEqual(report, expected)
        report, _, _ = self.run_t6(info={"challenge": NONCE})
        self.assertEqual(report, expected)

    def test_banner_signature_tracks_total_and_explicit_human_count(self):
        report, _, _ = self.run_t6(info=t6_info(clients="12"))
        initial = tracker.looks(report)[1]
        self.assertEqual(initial, "0||12||udp")
        report["info"]["t6_clients"] = "13"
        self.assertNotEqual(tracker.looks(report)[1], initial)
        connected = tracker.looks(report)[1]
        report["info"]["g_humanplayers"] = "2"
        self.assertNotEqual(tracker.looks(report)[1], connected)

    def test_xi_udp_fallback_uses_prefix_without_ping_heuristic(self):
        report, _, _ = self.run_t6(status=t6_info(), info=t6_info(clients="3"),
                                  players=[b'1 80 "^1[3ARC] Bot"', b'2 0 "Human"', b'3 0 "Name [3arc]"'])
        self.assertEqual([player["bot"] for player in report["players"]], [True, False, False])
        self.assertEqual(report["info"]["g_humanplayers"], "2")
        self.assertEqual(report["info"]["t6_bots"], "1")

    def test_incomplete_udp_roster_does_not_derive_split_even_if_count_matches(self):
        report, _, _ = self.run_t6(status=t6_info(), info=t6_info(clients="1"),
                                  players=[b'1 0 "[3arc] Bot"', b'malformed row'])
        self.assertEqual(report["info"]["t6_clients"], "1")
        self.assertTrue(report["players"][0]["bot"])
        self.assertNotIn("g_humanplayers", report["info"])
        self.assertNotIn("t6_bots", report["info"])

    def test_other_t6_server_does_not_use_xi_prefix_rule(self):
        report, _, _ = self.run_t6(status=t6_info(), info=t6_info(clients="1"),
                                  players=[b'1 0 "[3arc] Player"'], ip="192.0.2.10")
        self.assertNotIn("bot", report["players"][0])
        self.assertNotIn("g_humanplayers", report["info"])
        self.assertNotIn("t6_bots", report["info"])


class T6SnapshotTests(unittest.TestCase):
    NOW = 1797033600
    URL = "https://panel.xtremeidiots.net/server-status/bo2.json"

    def snapshot(self, **overrides):
        body = {
            "schema": 1, "game": "t6", "address": f"{IP}:{T6_PORT}",
            "checked_at": tracker.datetime.fromtimestamp(self.NOW, tracker.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "online": True, "rtt_ms": 3,
            "info": {"gamename":"PT6MP", "sv_hostname":">XI< SHATTERPOINT", "mapname":"mp_skate",
                     "g_gametype":"tdm", "sv_maxclients":"18", "fs_game":"mods/xi_shatterpoint",
                     "t6_clients":"10", "t6_counts_source":"local-relay"},
            "players": [{"name":f"Player {i}" if i < 2 else f"[3arc] Bot {i}",
                         "score":i, "ping":50 if i < 2 else 0} for i in range(10)],
        }
        body.update(overrides)
        return body

    def read_snapshot(self, body=None, raw=None, final_url=None, status=200, now=None):
        response = http_response(self.snapshot() if body is None else body)
        if raw is not None:
            response.read.return_value = raw
        response.geturl.return_value = self.URL if final_url is None else final_url
        response.getcode.return_value = status
        opener = MagicMock()
        opener.open.return_value = response
        with patch.object(tracker.urllib.request, "build_opener", return_value=opener) as build, \
                patch.object(tracker.time, "time", return_value=self.NOW if now is None else now):
            report = tracker.t6_snapshot(IP, T6_PORT)
        return report, opener, response, build

    def test_observed_local_relay_shape_applies_confirmed_xi_bot_rule(self):
        body = self.snapshot()
        body["info"].update({"seckey":"must-not-escape", "secid":"must-not-escape", "hostaddr":"must-not-escape"})
        report, opener, response, build = self.read_snapshot(body)
        with patch.object(tracker, "t6_snapshot", return_value=report):
            report = tracker.check(IP, T6_PORT, "t6")
        self.assertTrue(report["online"])
        self.assertEqual(report["rtt_ms"], 3)
        self.assertEqual(report["info"]["mapname"], "mp_skate")
        self.assertEqual(report["info"]["t6_clients"], "10")
        self.assertEqual(report["info"]["t6_counts_source"], "local-relay")
        self.assertEqual(len(report["players"]), 10)
        for key in ("seckey", "secid", "hostaddr"):
            self.assertNotIn(key, report["info"])
        self.assertEqual(report["info"]["g_humanplayers"], "2")
        self.assertEqual(report["info"]["t6_bots"], "8")
        self.assertEqual(sum(player["bot"] for player in report["players"]), 8)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, self.URL)
        self.assertEqual(opener.open.call_args.kwargs, {"timeout":2.5})
        response.read.assert_called_once_with(65537)
        self.assertIsInstance(build.call_args.args[0], tracker.T6NoRedirect)

    def test_snapshot_precedes_udp_and_fresh_offline_is_authoritative(self):
        for report in [self.read_snapshot()[0], self.read_snapshot(self.snapshot(online=False, info=None, players=None))[0]]:
            with self.subTest(online=report["online"]), \
                    patch.object(tracker, "t6_snapshot", return_value=report), \
                    patch.object(tracker, "ask", side_effect=AssertionError("fresh snapshot does not need UDP")):
                self.assertEqual(tracker.check(IP, T6_PORT, "t6"), tracker.t6_server_rules(report))

    def test_other_addresses_have_no_snapshot_or_http_request(self):
        with patch.object(tracker.urllib.request, "build_opener", side_effect=AssertionError("not pinned")):
            self.assertIsNone(tracker.t6_snapshot("192.0.2.5", T6_PORT))
            self.assertIsNone(tracker.t6_snapshot(IP, T6_PORT + 1))
            self.assertIsNone(tracker.t6_snapshot("127.0.0.1", 28972))

    def test_stale_future_and_invalid_timestamps_are_rejected(self):
        for age in (-11, 91):
            with self.subTest(age=age):
                self.assertIsNone(self.read_snapshot(now=self.NOW + age)[0])
        for age in (-10, 90):
            with self.subTest(age=age):
                self.assertTrue(self.read_snapshot(now=self.NOW + age)[0]["online"])
        for checked_at in (None, "", "yesterday", "2026-12-11T00:00:00+03:00"):
            with self.subTest(checked_at=checked_at):
                self.assertIsNone(self.read_snapshot(self.snapshot(checked_at=checked_at))[0])

    def test_wrong_schema_identity_address_and_boolean_are_rejected(self):
        for override in ({"schema":2}, {"schema":True}, {"schema":"1"}, {"game":"iw4x"},
                         {"address":f"{IP}:28961"}, {"online":1}, {"online":"true"}):
            with self.subTest(override=override):
                self.assertIsNone(self.read_snapshot(self.snapshot(**override))[0])
        for info in ({"gamename":"IW4", "mapname":"mp_skate"}, {}, {"sv_hostname":9}):
            with self.subTest(info=info):
                self.assertIsNone(self.read_snapshot(self.snapshot(info=info))[0])

    def test_counts_must_be_bounded_and_consistent(self):
        for override in ({"t6_clients":"NaN"}, {"t6_clients":"129"}, {"t6_clients":10},
                         {"sv_maxclients":"-1"}, {"g_humanplayers":"11"},
                         {"g_humanplayers":"8", "t6_bots":"8"}):
            with self.subTest(override=override):
                body = self.snapshot()
                body["info"].update(override)
                self.assertIsNone(self.read_snapshot(body)[0])
        body = self.snapshot()
        body["info"].update({"g_humanplayers":"2", "t6_bots":"8"})
        report = self.read_snapshot(body)[0]
        self.assertEqual(report["info"]["g_humanplayers"], "2")
        self.assertEqual(report["info"]["t6_bots"], "8")

    def test_partial_or_empty_roster_does_not_replace_reported_total(self):
        for players in ([], [{"name":"Only returned player", "score":0, "ping":0}]):
            with self.subTest(players=players):
                report = self.read_snapshot(self.snapshot(players=players))[0]
                self.assertEqual(report["info"]["t6_clients"], "10")
                self.assertNotIn("g_humanplayers", report["info"])

    def test_explicit_incomplete_flags_survive_and_prevent_derived_counts(self):
        for flag in ({"roster_complete":False}, {"roster_incomplete":True}):
            with self.subTest(flag=flag):
                report = self.read_snapshot(self.snapshot(**flag))[0]
                with patch.object(tracker, "t6_snapshot", return_value=report):
                    result = tracker.check(IP, T6_PORT, "t6")
                self.assertEqual(len(result["players"]), 10)
                self.assertEqual(result["info"]["t6_clients"], "10")
                self.assertNotIn("g_humanplayers", result["info"])
                self.assertNotIn("t6_bots", result["info"])
                self.assertEqual(sum(player["bot"] for player in result["players"]), 8)
        self.assertIsNone(self.read_snapshot(self.snapshot(roster_complete="false"))[0])
        self.assertIsNone(self.read_snapshot(self.snapshot(roster_incomplete=1))[0])

    def test_malformed_roster_and_inconsistent_zero_are_rejected(self):
        for players in (None, {}, [None], [{"name":"P", "score":0}],
                        [{"name":"P", "score":True, "ping":0}],
                        [{"name":"P", "score":0, "ping":"0"}],
                        [{"name":"P", "score":0, "ping":0}] * 129):
            with self.subTest(players=players):
                self.assertIsNone(self.read_snapshot(self.snapshot(players=players))[0])
        body = self.snapshot()
        body["info"]["t6_clients"] = "0"
        self.assertIsNone(self.read_snapshot(body)[0])

    def test_invalid_http_json_size_redirect_or_rtt_is_rejected(self):
        for args in ({"raw":b"not-json"}, {"raw":b" " * 65537}, {"body":[]},
                     {"final_url":"https://other.invalid/status.json"}, {"status":302}):
            with self.subTest(args=list(args)):
                self.assertIsNone(self.read_snapshot(**args)[0])
        for rtt in (True, -1, 60001, "3"):
            with self.subTest(rtt=rtt):
                self.assertIsNone(self.read_snapshot(self.snapshot(rtt_ms=rtt))[0])
        self.assertIsNone(tracker.T6NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://other.invalid"))

    def test_unavailable_snapshot_uses_existing_udp_fallback(self):
        opener = MagicMock()
        opener.open.side_effect = OSError("unavailable")
        with patch.object(tracker.urllib.request, "build_opener", return_value=opener), \
                patch.object(tracker, "ask", side_effect=[(None, None),
                    ([PREFIX+b"infoResponse", info_line(t6_info(clients="3"))], 20)]):
            report = tracker.check(IP, T6_PORT, "t6")
        self.assertTrue(report["online"])
        self.assertEqual(report["info"]["t6_clients"], "3")
        self.assertEqual(report["info"]["t6_counts_source"], "udp")


class T6ServerRuleTests(unittest.TestCase):
    def report(self, names, total=None, **overrides):
        report = {"ip":IP, "port":T6_PORT, "game":"t6", "online":True,
                  "info":{"t6_clients":str(len(names) if total is None else total), "t6_counts_source":"local-relay"},
                  "players":[{"name":name, "score":0, "ping":0} for name in names]}
        report.update(overrides)
        return report

    def test_only_trimmed_color_stripped_case_insensitive_prefix_matches(self):
        names = ["[3arc] Bot", " ^1[3ARC]^7 Bot ", "^1[3^2arc]Bot", "\t[3aRc] Bot",
                 "Human [3arc]", "Human", "[3arcade]", "x[3arc]", ""]
        original = self.report(names)
        result = tracker.t6_server_rules(original)
        self.assertEqual([p["bot"] for p in result["players"]], [True] * 4 + [False] * 5)
        self.assertEqual(result["info"]["g_humanplayers"], "5")
        self.assertEqual(result["info"]["t6_bots"], "4")
        self.assertEqual([p["name"] for p in result["players"]], names)
        self.assertTrue(all("bot" not in player for player in original["players"]))

    def test_all_bots_stays_online_with_zero_humans(self):
        result = tracker.t6_server_rules(self.report([f"[3arc] Bot {i}" for i in range(10)]))
        self.assertTrue(result["online"])
        self.assertEqual(result["info"]["t6_clients"], "10")
        self.assertEqual(result["info"]["g_humanplayers"], "0")
        self.assertEqual(result["info"]["t6_bots"], "10")
        self.assertTrue(all(player["bot"] for player in result["players"]))

    def test_rule_is_scoped_to_exact_public_endpoint_and_online_reports(self):
        for override in ({"ip":"192.0.2.5"}, {"port":28963}, {"ip":"127.0.0.1", "port":28972}, {"online":False}):
            with self.subTest(override=override):
                original = self.report(["[3arc] Player"], **override)
                self.assertEqual(tracker.t6_server_rules(original), original)
                self.assertNotIn("bot", original["players"][0])

    def test_partial_unknown_and_incomplete_rosters_keep_unknown_totals(self):
        for original in [self.report(["[3arc] Bot"], total=10), self.report([], total=10),
                         self.report(["[3arc] Bot"], info={"t6_counts_source":"local-relay"}),
                         self.report(["[3arc] Bot"], roster_complete=False),
                         self.report(["[3arc] Bot"], roster_incomplete=True)]:
            with self.subTest(original=original):
                result = tracker.t6_server_rules(original)
                self.assertNotIn("g_humanplayers", result["info"])
                self.assertNotIn("t6_bots", result["info"])
                self.assertTrue(all(player["bot"] for player in result["players"]))


if __name__ == "__main__":
    unittest.main()

