#!/usr/bin/env python3
"""Playing a Qobuz search result through upmpdcli's OpenHome playlist.

The panel queues albums the way a control point does: SOAP calls on
upmpdcli's Playlist service (openhome.py), with the plugin's own track URLs
and a DIDL per track.  A fake Playlist service stands in for upmpdcli here;
it can fail an action the way upmpdcli does after MPD dropped its idle
connection ("Action Failed" once, fine on the next call), which is what the
retry rules must survive without ever inserting a track twice.
"""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import re
import struct
import sys
import tempfile
import threading
import unittest
import unittest.mock
from unittest.mock import patch
from xml.sax.saxutils import escape, unescape

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "omdrc-ctrl/src"
sys.path.insert(0, str(SRC))

import openhome  # noqa: E402
import qobuz_search as qs  # noqa: E402
import qobuz_web  # noqa: E402

SPEC = importlib.util.spec_from_file_location("omdrc_qobuz_play_app", SRC / "app.py")
APP = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(APP)


class FakePlaylist:
    """upmpdcli's Playlist service, as far as the panel uses it."""

    def __init__(self):
        self.tracks = []            # [(id, uri, metadata)]
        self.next_id = 1
        self.sought = None
        self.fail = set()           # actions whose next call fails
        self.fail_after_insert = False  # Insert fails, but the track went in
        self.calls = []

    def handle(self, action, args):
        self.calls.append(action)
        if action in self.fail:
            self.fail.discard(action)
            return None
        if action == "IdArray":
            ids = struct.pack(f">{len(self.tracks)}I", *[t[0] for t in self.tracks])
            return {"Token": "1", "Array": base64.b64encode(ids).decode()}
        if action == "DeleteAll":
            self.tracks = []
            return {}
        if action == "Insert":
            after = int(args["AfterId"])
            ids = [t[0] for t in self.tracks]
            pos = ids.index(after) + 1 if after else 0
            self.tracks.insert(pos, (self.next_id, args["Uri"], args["Metadata"]))
            self.next_id += 1
            if self.fail_after_insert:
                self.fail_after_insert = False
                return None
            return {"NewId": str(self.next_id - 1)}
        if action == "Read":
            track = next(t for t in self.tracks if t[0] == int(args["Id"]))
            return {"Uri": track[1], "Metadata": track[2]}
        if action == "SeekId":
            self.sought = int(args["Value"])
            return {}
        raise AssertionError(action)


def serve(fake):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            action = re.search(r"<u:(\w+) ", body).group(1)
            args = {m.group(1): unescape(m.group(2))
                    for m in re.finditer(r"<(\w+)>(.*?)</\1>", body, re.S)}
            answer = fake.handle(action, args)
            if answer is None:
                reply = (b'<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
                         b'<s:Body><s:Fault><detail><UPnPError xmlns="urn:schemas-upnp-org:control-1-0">'
                         b"<errorCode>501</errorCode><errorDescription>Action Failed</errorDescription>"
                         b"</UPnPError></detail></s:Fault></s:Body></s:Envelope>")
                self.send_response(500)
            else:
                out = "".join(f"<{k}>{escape(v)}</{k}>" for k, v in answer.items())
                reply = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
                         f'<s:Body><u:{action}Response xmlns:u="{openhome.PLAYLIST}">{out}'
                         f"</u:{action}Response></s:Body></s:Envelope>").encode()
                self.send_response(200)
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02},
                     daemon=True).start()
    return server


class OpenHomeCase(unittest.TestCase):
    def setUp(self):
        self.fake = FakePlaylist()
        self.server = serve(self.fake)
        self.url = f"http://127.0.0.1:{self.server.server_port}/ctl-Playlist"
        self.playlist = openhome.Playlist(self.url)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()


class PlaylistTest(OpenHomeCase):
    def test_insert_and_ids(self):
        a = self.playlist.insert(0, "http://x/1", "<DIDL-Lite/>")
        b = self.playlist.insert(a, "http://x/2", "<DIDL-Lite/>")
        self.assertEqual(self.playlist.ids(), [a, b])
        self.assertEqual(self.fake.tracks[0][2], "<DIDL-Lite/>")

    def test_a_repeatable_action_is_retried_once(self):
        self.fake.fail.add("DeleteAll")
        self.playlist.delete_all()
        self.assertEqual(self.fake.calls, ["DeleteAll", "DeleteAll"])

    def test_a_failed_insert_that_did_not_go_in_is_retried(self):
        self.fake.fail.add("Insert")
        new = self.playlist.insert(0, "http://x/1", "m")
        self.assertEqual([t[1] for t in self.fake.tracks], ["http://x/1"])
        self.assertEqual(new, self.fake.tracks[0][0])

    def test_a_failed_insert_that_went_in_is_not_repeated(self):
        first = self.playlist.insert(0, "http://x/1", "m")
        self.fake.fail_after_insert = True
        new = self.playlist.insert(first, "http://x/2", "m")
        self.assertEqual([t[1] for t in self.fake.tracks], ["http://x/1", "http://x/2"])
        self.assertEqual(new, self.fake.tracks[1][0])

    def test_a_refusal_names_the_action_and_upnp_error(self):
        self.fake.fail.add("Insert")
        self.fake.fail.add("IdArray")
        with patch.object(self.fake, "handle", side_effect=lambda a, k: None):
            with self.assertRaisesRegex(openhome.OpenHomeError, "501 Action Failed"):
                self.playlist.insert(0, "http://x/1", "m")

    def test_unreachable(self):
        with self.assertRaisesRegex(openhome.OpenHomeError, "cannot reach upmpdcli"):
            openhome.Playlist("http://127.0.0.1:9/ctl", timeout=1).ids()


class DiscoveryTest(unittest.TestCase):
    def renderer(self, location, name):
        return openhome.Renderer(location, name, location + "/ctl")

    def find(self, locations, local_hosts, name=""):
        return openhome.find_local_renderer(
            name, search=lambda st, t: locations,
            describe=lambda loc: self.renderer(loc, "box" if "10.0.0.5" in loc else "other"),
            local=lambda host: host in local_hosts)

    def test_a_renderer_on_another_machine_is_never_used(self):
        with self.assertRaises(openhome.OpenHomeError):
            self.find(["http://10.0.0.9:49152/d.xml"], {"10.0.0.5"})

    def test_the_local_one_is_chosen(self):
        r = self.find(["http://10.0.0.9:49152/d.xml", "http://10.0.0.5:49152/d.xml"],
                      {"10.0.0.5"})
        self.assertEqual(r.host, "10.0.0.5")

    def test_the_friendly_name_picks_among_local_ones(self):
        r = self.find(["http://127.0.0.1:1/d.xml", "http://10.0.0.5:49152/d.xml"],
                      {"10.0.0.5", "127.0.0.1"}, name="BOX")
        self.assertEqual(r.name, "box")

    def test_local_addresses_come_from_ip_or_ifconfig(self):
        from unittest import mock
        outputs = {
            "ip": "1: lo    inet 127.0.0.1/8 scope host lo\n"
                  "3: wlan0    inet 192.168.1.138/24 brd 192.168.1.255\n",
            "ifconfig": "lo0: flags=8049<UP>\n\tinet 127.0.0.1 netmask 0xff000000\n"
                        "tun0: flags=8051<UP>\n\tinet 172.20.0.38 --> 172.20.0.37\n",
        }
        for tool, expected in (("ip", ["127.0.0.1", "192.168.1.138"]),
                               ("ifconfig", ["127.0.0.1", "172.20.0.38"])):
            def run(argv, **_kw):
                if not argv[0].endswith(tool):
                    raise FileNotFoundError(argv[0])
                return mock.Mock(stdout=outputs[tool])
            with mock.patch.object(openhome.subprocess, "run", run):
                self.assertEqual(openhome.local_ipv4_addresses(), expected)

    def test_loopback_is_local(self):
        self.assertTrue(openhome.is_local_address("127.0.0.1"))
        self.assertFalse(openhome.is_local_address("192.0.2.1"))


class DidlTest(unittest.TestCase):
    def test_metadata_is_escaped_and_complete(self):
        text = openhome.didl("http://h:49149/qobuz/track/version/1/trackId/1?a=1&b=2",
                             "Tristan & Isolde: <Vorspiel>", artist="Orchestra",
                             album="Wagner", date="2025-01-10", label="Decca (UMO)",
                             track_number=1, disc_number=2, duration=3725)
        self.assertIn("<dc:title>Tristan &amp; Isolde: &lt;Vorspiel&gt;</dc:title>", text)
        self.assertIn("<dc:date>2025-01-10</dc:date>", text)
        self.assertIn("<dc:publisher>Decca (UMO)</dc:publisher>", text)
        self.assertIn('duration="1:02:05"', text)
        self.assertIn("trackId/1?a=1&amp;b=2</res>", text)

    def test_no_composer_role_reaches_the_artist_tag(self):
        # upmpdcli folds every upnp:artist into MPD's Artist, whatever its role.
        self.assertEqual(openhome.didl("u", "t", artist="A").count("<upnp:artist"), 1)


def raw_album(album_id="a1", label="PENTATONE", date="2025-01-10"):
    return {
        "id": album_id, "title": "Symphony No. 7", "version": "",
        "artist": {"name": "Bamberger Symphoniker"}, "composer": {"name": "Anton Bruckner"},
        "label": {"name": label}, "genre": {"name": "Symphonies"},
        "release_date_original": date, "image": {"small": "s.jpg", "large": "l.jpg"},
        "tracks_count": 3, "duration": 3900, "streamable": True,
        "tracks": {"items": [
            {"id": 11, "title": "I. Allegro moderato", "track_number": 1, "media_number": 1,
             "duration": 1200, "performer": {"name": "Jakub Hrusa"},
             "performers": "Jakub Hrusa, Conductor"},
            {"id": 12, "title": "II. Adagio", "track_number": 2, "media_number": 1,
             "duration": 1400, "streamable": False},
            {"id": 13, "title": "III. Scherzo", "version": "Live", "track_number": 3,
             "media_number": 1, "duration": 600},
        ]},
    }


class AnnotateDrTest(unittest.TestCase):
    """Every album's DR is one badge: Qobuz and local, heard or reported."""
    ESTIMATE = {"dr": 9, "kind": "estimate", "basis": "listened", "heard": 2,
                "complete": 1, "track_count": 10}

    def annotate(self, cards, lookup):
        local = lambda c: "local:" + c["id"] if c.get("source") == "local" else "qobuz:" + c["id"]
        with patch.object(qobuz_web, "_dr_lookup", lookup), \
             patch.object(qobuz_web, "dr_key", local):
            return qobuz_web.annotate_dr(cards)

    def test_a_partial_hearing_stays_an_estimate(self):
        [card] = self.annotate([{"id": "q"}], lambda keys: {"qobuz:q": self.ESTIMATE})
        self.assertEqual(card["dr_log"], self.ESTIMATE)

    def test_the_log_value_stands_while_a_disputed_report_is_measured_again(self):
        held = {**self.ESTIMATE, "dr": 10, "kind": "exact", "basis": "report"}
        with patch.object(qobuz_web, "_dr_refresh", lambda folders: None):
            [card] = self.annotate([{"id": "l", "source": "local", "dr": 12}],
                                   lambda keys: {"local:l": held})
        self.assertEqual((card["dr_log"]["dr"], card["dr_log"]["basis"]), (10, "report"))

    def test_a_local_report_is_badged_before_the_log_imports_it(self):
        def down(keys):
            raise RuntimeError("store unavailable")
        cards = self.annotate([{"id": "l", "source": "local", "dr": 11}, {"id": "q"}], down)
        self.assertEqual(cards[0]["dr_log"]["dr"], 11)
        self.assertNotIn("dr_log", cards[1])

    def test_a_report_the_log_has_not_read_is_read_into_it_first(self):
        log = {"local:l": self.ESTIMATE}
        asked = []

        def refresh(folders):
            asked.extend(folders)
            log["local:l"] = {**self.ESTIMATE, "dr": 12, "kind": "exact", "basis": "report"}
        card = {"id": "l", "source": "local", "dr": 12, "tracks": [{"file": "Rock/A/1.flac"}]}
        with patch.object(qobuz_web, "_dr_refresh", refresh):
            [card] = self.annotate([card], lambda keys: {k: log[k] for k in keys if k in log})
        self.assertEqual(asked, ["Rock/A"])
        self.assertEqual((card["dr_log"]["dr"], card["dr_log"]["basis"]), (12, "report"))

    def test_an_album_without_a_figure_gets_no_badge(self):
        none = {"dr": None, "kind": None, "basis": "", "heard": 1}
        [card] = self.annotate([{"id": "q"}], lambda keys: {"qobuz:q": none})
        self.assertNotIn("dr_log", card)


class ScanReportsTest(unittest.TestCase):
    """The DR log follows the scan's list of folders with a report as it grows."""

    def test_new_lines_once_whole_lines_only_and_a_new_scan_starts_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "local-scan.reports")
            reports = APP._ScanReports(path)
            self.assertEqual(reports.new(), [])                 # no scan yet
            with open(path, "w") as f:
                f.write("Copied In\nNew/Alb")
            self.assertEqual(reports.new(), ["Copied In"])      # a line still being written waits
            with open(path, "a") as f:
                f.write("um\n")
            self.assertEqual(reports.new(), ["New/Album"])
            self.assertEqual(reports.new(), [])
            with open(path, "w") as f:                          # the next scan
                f.write("X\n")
            self.assertEqual(reports.new(), ["X"])


class RecheckTest(unittest.TestCase):
    """A dr14.txt that disagrees with the log is queued for the scan once per
    version of the file, and a scan is started for it."""

    def test_found_and_measured_lines_and_one_recheck_per_file_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, state = os.path.join(tmp, "music"), os.path.join(tmp, "state")
            os.makedirs(os.path.join(root, "Disputed"))
            os.makedirs(state)
            with open(os.path.join(root, "Disputed", "dr14.txt"), "w") as f:
                f.write("Official DR value: DR9\n")
            calls = []

            def import_folders(r, folders, describe=None, measured=False):
                calls.append((list(folders), measured))
                return {"read": 0, "recheck": [] if measured else ["Disputed"]}
            started = []
            store = unittest.mock.Mock(import_folders=import_folders)
            with patch.object(APP, "_DR_STORE", store), patch.object(APP, "_STATE_DIR", state), \
                 patch.object(APP, "_resolve_mpd_music_directory", return_value=root), \
                 patch.object(APP, "_DR_RECHECKED", {}), \
                 patch.object(qobuz_web, "start_scan", lambda: started.append(1) or (True, "")), \
                 patch.object(APP.threading, "Thread",
                              lambda target, **kw: unittest.mock.Mock(start=target)):
                APP._dr_take_reports(["found\tDisputed", "measured\tNew/Album", "Old Style"])
                APP._dr_take_reports(["found\tDisputed"])        # the same file again
            self.assertEqual(calls, [(["Disputed", "Old Style"], False), (["New/Album"], True),
                                     (["Disputed"], False)])
            with open(os.path.join(state, "local-scan.recheck")) as f:
                self.assertEqual(f.read(), "Disputed\n")
            self.assertEqual(started, [1])


class PlayedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "sub" / "played.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_counts_and_persists(self):
        store = qs.PlayedAlbums(self.path)
        self.assertTrue(store.record(raw_album(), [{"name": "Jakub Hrusa", "roles": []}]))
        store.record(raw_album(), [])
        again = qs.PlayedAlbums(self.path)
        self.assertEqual(again.counts(), {"a1": 2})
        self.assertNotIn("tracks", json.loads(Path(self.path).read_text())["albums"][0]["item"])

    def test_newest_first_and_limited(self):
        store = qs.PlayedAlbums(self.path, limit=2)
        for i in range(3):
            store.record(raw_album(f"a{i}"), [])
        self.assertEqual([c["id"] for c in store.recent()], ["a2", "a1"])

    def test_matching_needs_every_word_performers_included(self):
        store = qs.PlayedAlbums(self.path)
        store.record(raw_album(), [{"name": "Jakub Hrůša", "roles": []}])
        self.assertEqual(len(store.matching("bruckner hrůša")), 1)
        self.assertEqual(store.matching("bruckner mahler"), [])
        self.assertEqual(len(store.matching("")), 1)

    def test_a_local_album_goes_into_recent_but_is_no_qobuz_candidate(self):
        store = qs.PlayedAlbums(self.path)
        store.record(raw_album(), [])
        local = {"id": "local:abc", "title": "Tago Mago", "artist": "Can", "year": "1971",
                 "image": "/qobuz/local/art?file=x", "tracks": [{"file": "Can/01.flac", "title": "Paperhouse", "duration": 450}],
                 "dr": 12}
        self.assertTrue(store.record_local(local))
        self.assertTrue(store.record_local(local))
        self.assertFalse(store.record_local({**local, "id": "a1"}))        # not a local id
        self.assertFalse(store.record_local({**local, "tracks": []}))
        recent = qs.PlayedAlbums(self.path).recent()
        self.assertEqual([c["id"] for c in recent], ["local:abc", "a1"])
        card = recent[0]
        self.assertEqual((card["source"], card["title"], card["artist"], card["played"], card["track_count"]),
                         ("local", "Tago Mago", "Can", 2, 1))
        self.assertEqual(card["image_large"], "/qobuz/local/art?file=x")
        self.assertNotIn("dr", card)                    # read afresh by /qobuz/played
        self.assertEqual([c["id"] for c in store.recent(text="tago")], ["local:abc"])
        self.assertEqual([i["id"] for i in store.matching("")], ["a1"])
        self.assertTrue(store.hide("local:abc"))
        self.assertEqual([c["id"] for c in store.recent()], ["a1"])

    def test_an_unwritable_file_is_not_an_error(self):
        store = qs.PlayedAlbums("/nonexistent-dir/x/played.json")
        with patch("os.makedirs", side_effect=OSError("read-only")):
            self.assertFalse(store.record(raw_album(), []))

    def test_a_played_album_is_found_however_deep_qobuz_ranks_it(self):
        store = qs.PlayedAlbums(self.path)
        store.record(raw_album("deep"), [])
        others = [{**raw_album(f"o{i}", label="Other"), "tracks": None} for i in range(60)]

        def fetch(endpoint, params):
            if endpoint == "catalog/search":
                page = others[params["offset"]:params["offset"] + params["limit"]]
                return {"albums": {"items": page, "total": len(others)}}
            raise AssertionError(endpoint)

        cat = qs.QobuzCatalog(qs.Settings(scan=50, auto_scan=50, max_enrich=0),
                              fetch=fetch, played=store)
        answer = cat.search("symphony", labels=["Pentatone"])
        self.assertEqual([(c["id"], c.get("played")) for c in answer["results"]],
                         [("deep", 1)])


class PlayRouteTest(OpenHomeCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.client = APP.app.test_client()
        albums = {"a1": raw_album()}

        def fetch(endpoint, params):
            if endpoint == "album/get":
                return albums[params["album_id"]]
            if endpoint == "track/get":
                return {"id": 11, "title": "I. Allegro moderato", "work": "Symphony No. 7",
                        "performer": {"name": "Jakub Hrusa"}, "album": raw_album()}
            raise AssertionError(endpoint)

        self.catalog = qs.QobuzCatalog(qs.Settings(), fetch=fetch,
                                       played=qs.PlayedAlbums(self.tmp.name + "/p.json"))
        self.words = qs.SearchWords(self.tmp.name + "/w.json")
        target = openhome.Renderer("http://192.0.2.7:49152/d.xml", "box", self.url)
        self.patches = [
            patch.object(qobuz_web, "_queue_tail", None),
            patch.object(qobuz_web, "catalog", return_value=self.catalog),
            patch.object(qobuz_web, "renderer", return_value=target),
            patch.object(qobuz_web, "_renderer_running", lambda: True),
            patch.object(qobuz_web, "_upmpdcli_options", lambda: {}),
            patch.object(qobuz_web, "learned", return_value=self.words),
            # never the real state directory's ring
            patch.object(qobuz_web, "artist_labels",
                         return_value=qs.ArtistLabels(self.tmp.name + "/a.json")),
        ]
        for p in self.patches:
            p.start()
        qobuz_web._renderer = (0.0, False)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()
        super().tearDown()

    def play(self, **body):
        return self.client.post("/qobuz/play", json=body)

    def test_a_local_album_played_is_remembered_in_recent(self):
        store = qs.PlayedAlbums(self.tmp.name + "/played.json")
        tracks = [{"file": "Can/Tago Mago/01.flac", "title": "Paperhouse", "duration": 450}]
        album = {"id": "local:abc", "title": "Tago Mago", "artist": "Can", "year": "1971",
                 "image": "/qobuz/local/art?file=Can%2F01.flac&_retry=123", "evil": "x"}
        with patch.object(qobuz_web, "played", return_value=store), \
             patch.object(qobuz_web.mpd_library, "queue", return_value=1) as queue:
            data = self.client.post("/qobuz/local/play", json={
                "album_id": "local:abc", "mode": "replace", "tracks": tracks, "album": album}).get_json()
            self.assertTrue(data["ok"], data)
            self.assertTrue(data["remembered"])
            queue.assert_called_once()
            old = self.client.post("/qobuz/local/play", json={
                "album_id": "local:abc", "mode": "append", "tracks": tracks}).get_json()
            self.assertFalse(old["remembered"])      # an older page sends no card: played all the same
        item = json.loads(Path(store.path).read_text())["albums"][0]["item"]
        self.assertEqual(item, {"id": "local:abc", "title": "Tago Mago", "artist": "Can", "year": "1971",
                                "image": "/qobuz/local/art?file=Can%2F01.flac", "tracks": tracks,
                                "source": "local"})

    def test_replace_queues_streamable_tracks_and_plays_the_first(self):
        self.fake.tracks = [(99, "http://old", "m")]
        self.fake.next_id = 100
        data = self.play(album_id="a1", mode="replace").get_json()
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["queued"], 2)
        self.assertEqual([t[1] for t in self.fake.tracks], [
            "http://192.0.2.7:49149/qobuz/track/version/1/trackId/11",
            "http://192.0.2.7:49149/qobuz/track/version/1/trackId/13"])
        self.assertEqual(self.fake.sought, self.fake.tracks[0][0])
        first, second = self.fake.tracks[0][2], self.fake.tracks[1][2]
        self.assertIn("<upnp:artist>Jakub Hrusa</upnp:artist>", first)
        self.assertIn("<upnp:artist>Bamberger Symphoniker</upnp:artist>", second)
        self.assertIn("<dc:title>III. Scherzo (Live)</dc:title>", second)
        self.assertIn("<dc:publisher>PENTATONE</dc:publisher>", first)
        self.assertIn("<dc:date>2025-01-10</dc:date>", first)
        self.assertIn("<upnp:albumArtURI>l.jpg</upnp:albumArtURI>", first)
        self.assertTrue(data["remembered"])
        self.assertEqual(self.catalog.played.counts(), {"a1": 1})

    def test_replace_can_start_at_a_given_track(self):
        self.play(album_id="a1", mode="replace", start="13")
        self.assertEqual(self.fake.sought, self.fake.tracks[1][0])

    def test_append_uses_live_tail_when_openhome_ids_are_stale(self):
        self.fake.tracks = [(10, "old/1", ""), (11, "old/2", "")]
        self.fake.next_id = 12
        with patch.object(qobuz_web, "_queue_tail", return_value=(11, 2)), \
                patch.object(openhome.Playlist, "ids", return_value=[]):
            data = self.play(album_id="a1", mode="append").get_json()
        self.assertTrue(data["ok"], data)
        self.assertEqual([t[1] for t in self.fake.tracks[:2]], ["old/1", "old/2"])
        self.assertIn("trackId/11", self.fake.tracks[2][1])

    def test_append_after_mpd_id_zero_moves_first_track_to_end(self):
        self.fake.tracks = [(0, "old/1", "")]
        def move(track_id, position):
            track = next(t for t in self.fake.tracks if t[0] == track_id)
            self.fake.tracks.remove(track)
            self.fake.tracks.insert(position, track)
        with patch.object(qobuz_web, "_queue_tail", return_value=(0, 1)), \
                patch.object(qobuz_web, "_move_to_end", side_effect=move):
            data = self.play(album_id="a1", mode="append").get_json()
        self.assertTrue(data["ok"], data)
        self.assertEqual(self.fake.tracks[0][1], "old/1")
        self.assertIn("trackId/11", self.fake.tracks[1][1])
        self.assertIn("trackId/13", self.fake.tracks[2][1])

    def test_append_adds_at_the_end_and_leaves_playback_alone(self):
        self.fake.tracks = [(7, "http://old", "m")]
        self.fake.next_id = 8
        data = self.play(album_id="a1", mode="append").get_json()
        self.assertTrue(data["ok"], data)
        self.assertEqual([t[0] for t in self.fake.tracks], [7, 8, 9])
        self.assertIsNone(self.fake.sought)

    def test_the_plugin_port_and_host_come_from_upmpdcli_conf(self):
        with patch.object(qobuz_web, "_upmpdcli_options",
                          lambda: {"plgmicrohttpport": "50000", "plgmicrohttphost": "box.lan"}):
            self.play(album_id="a1", mode="replace")
        self.assertTrue(self.fake.tracks[0][1].startswith("http://box.lan:50000/qobuz/"))

    def test_a_failure_midway_says_how_far_it_got(self):
        original = self.fake.handle
        inserts = []

        def handle(action, args):
            if action == "Insert":
                inserts.append(1)
                if len(inserts) > 1:
                    return None
            return original(action, args)

        with patch.object(self.fake, "handle", side_effect=handle):
            data = self.play(album_id="a1", mode="replace").get_json()
        self.assertFalse(data["ok"])
        self.assertIn("queued 1 of 2 tracks", data["error"])
        self.assertEqual(self.catalog.played.counts(), {})

    def test_bad_mode(self):
        self.assertEqual(self.play(album_id="a1", mode="shuffle").status_code, 400)

    def test_no_play_without_upmpdcli(self):
        with patch.object(qobuz_web, "_renderer_running", lambda: False):
            response = self.play(album_id="a1")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.fake.calls, [])

    def test_played_list(self):
        self.play(album_id="a1", mode="replace")
        with patch.object(qobuz_web, "played", return_value=self.catalog.played):
            data = self.client.get("/qobuz/played").get_json()
        self.assertEqual([(a["id"], a["played"]) for a in data["albums"]], [("a1", 1)])

    def test_played_list_carries_the_dr_log_badge(self):
        self.play(album_id="a1", mode="replace")
        summary = {"dr": 9, "kind": "estimate", "basis": "listened", "heard": 2,
                   "complete": 1, "track_count": 4}
        with patch.object(qobuz_web, "played", return_value=self.catalog.played), \
             patch.object(qobuz_web, "_dr_lookup", lambda keys: {"qobuz:a1": summary}):
            data = self.client.get("/qobuz/played").get_json()
        self.assertEqual(data["albums"][0]["dr_log"], summary)

    def test_a_play_from_a_search_teaches_the_search_field(self):
        """Played after searching "bruckner 7": the text, the album's artist
        and its composer become completions, newest first."""
        data = self.play(album_id="a1", mode="replace", query="bruckner 7").get_json()
        self.assertTrue(data["learned"])
        self.assertEqual([w["text"] for w in self.words.recent()],
                         ["bruckner 7", "Bamberger Symphoniker", "Anton Bruckner"])

    def test_a_play_without_a_search_teaches_nothing(self):
        data = self.play(album_id="a1", mode="append").get_json()
        self.assertNotIn("learned", data)
        self.assertEqual(self.words.recent(), [])

    def test_words_route_sends_the_list_and_what_was_learned(self):
        self.words.record(["Pink Floyd"])
        with tempfile.NamedTemporaryFile("w", suffix=".txt") as f:
            f.write("# comment\nBeethoven\nsymphony\n")
            f.flush()
            with patch.object(qobuz_web, "WORDS_FILE", f.name):
                data = self.client.get("/qobuz/words").get_json()
        self.assertEqual(data["words"], ["Beethoven", "symphony"])
        self.assertEqual(data["learned"], [{"text": "Pink Floyd", "count": 1}])

    def test_words_route_sends_the_artists_and_their_labels(self):
        ring = qs.ArtistLabels(self.tmp.name + "/pairs.json")
        ring.record("Tiny Band", "Indie One")
        with tempfile.NamedTemporaryFile("w", suffix=".txt") as f:
            f.write("Miles Davis: Columbia, Blue Note\n")
            f.flush()
            with patch.object(qobuz_web, "ARTISTS_FILE", f.name), \
                    patch.object(qobuz_web, "_artists", (None, [])), \
                    patch.object(qobuz_web, "artist_labels", return_value=ring):
                data = self.client.get("/qobuz/words").get_json()
        self.assertEqual(data["artists"], [["Miles Davis", ["Columbia", "Blue Note"]]])
        self.assertEqual(data["artist_pairs"], [["Tiny Band", "Indie One"]])

    def test_a_play_learns_a_rock_pair_but_not_a_classical_one(self):
        ring = qs.ArtistLabels(self.tmp.name + "/pairs.json")
        real = self.catalog.album

        def as_rock(album_id):
            card = real(album_id)
            return {**card, "artist": "Tiny Band", "label": "Indie One", "genre": "Rock", "groups": []}

        with patch.object(qobuz_web, "artist_labels", return_value=ring):
            self.play(album_id="a1", mode="append", query="tiny")           # PENTATONE: a label group
            self.assertEqual(ring.pairs(), [])
            with patch.object(self.catalog, "album", side_effect=as_rock):
                data = self.play(album_id="a1", mode="append", query="tiny").get_json()
        self.assertTrue(data["label_learned"])
        self.assertEqual(ring.pairs(), [["Tiny Band", "Indie One"]])

    def test_track_route_gives_the_players_cover(self):
        data = self.client.get("/qobuz/track/11").get_json()
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["track"]["album"]["image_large"], "l.jpg")
        self.assertEqual(data["track"]["work"], "Symphony No. 7")
        self.assertEqual(self.client.get("/qobuz/track/12ab").status_code, 502)


class SearchWordsTest(unittest.TestCase):
    """The completions learned from plays (qobuz-words.json)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "sub" / "words.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_newest_first_counted_and_persisted(self):
        store = qs.SearchWords(self.path)
        store.record(["pink floyd", "Pink Floyd"])       # one entry, under the last spelling seen
        store.record(["Bruckner"])
        store.record(["PINK FLOYD"])
        again = qs.SearchWords(self.path)
        self.assertEqual(again.recent(), [{"text": "PINK FLOYD", "count": 3},
                                          {"text": "Bruckner", "count": 1}])

    def test_empty_and_single_letters_are_not_learned(self):
        store = qs.SearchWords(self.path)
        self.assertFalse(store.record(["", "  ", "x"]))
        self.assertEqual(store.recent(), [])

    def test_limited(self):
        store = qs.SearchWords(self.path, limit=2)
        store.record(["aa", "bb", "cc"])
        self.assertEqual([w["text"] for w in store.recent()], ["aa", "bb"])

    def test_an_unwritable_file_is_not_an_error(self):
        store = qs.SearchWords("/nonexistent-dir/x/words.json")
        with patch("os.makedirs", side_effect=OSError("read-only")):
            self.assertFalse(store.record(["Pink Floyd"]))


class ArtistLabelsTest(unittest.TestCase):
    """Shipped artist -> label pairs, and the ring learned from plays."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "pairs.json")
        self.shipped = [("Miles Davis", ["Columbia", "Blue Note"])]

    def tearDown(self):
        self.tmp.cleanup()

    def ring(self, limit=3):
        return qs.ArtistLabels(self.path, limit, shipped=lambda: self.shipped)

    def test_the_shipped_file_parses(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt") as f:
            f.write("# c\nMiles Davis: Columbia, Blue Note  # x\n\nmiles davis: Other\nNo labels:\nAC/DC: Atlantic\n")
            f.flush()
            self.assertEqual(qs.read_artist_labels(f.name),
                             [("Miles Davis", ["Columbia", "Blue Note"]), ("AC/DC", ["Atlantic"])])

    def test_the_shipped_list_is_real_and_has_labels_for_everyone(self):
        pairs = qs.read_artist_labels(str(SRC / "qobuz_artists.txt"))
        self.assertGreater(len(pairs), 300)
        self.assertLess(len(pairs), 900)             # a short list of what matters
        names = dict(pairs)
        self.assertIn("Blue Note", names["Herbie Hancock"])
        self.assertIn("Sub Pop", names["Nirvana"])

    def test_the_oldest_pair_falls_out_of_the_ring(self):
        ring = self.ring(3)
        for artist in ("A Band", "B Band", "C Band", "D Band"):
            self.assertTrue(ring.record(artist, "Indie"))
        self.assertEqual([p[0] for p in qs.ArtistLabels(self.path, 3).pairs()],
                         ["D Band", "C Band", "B Band"])

    def test_a_pair_played_again_moves_up_and_is_not_duplicated(self):
        ring = self.ring(3)
        ring.record("A Band", "Indie"); ring.record("B Band", "Indie"); ring.record("a band", "INDIE")
        self.assertEqual(ring.pairs(), [["a band", "INDIE"], ["B Band", "Indie"]])

    def test_shipped_pairs_and_nothing_are_not_kept(self):
        ring = self.ring()
        self.assertFalse(ring.record("miles davis", "blue note"))     # the shipped list has it
        self.assertTrue(ring.record("Miles Davis", "Tiny Label"))     # a new label of a known artist
        self.assertFalse(ring.record("", "Indie"))
        self.assertFalse(ring.record("Various Artists", "Indie"))
        self.assertFalse(self.ring(0).record("A Band", "Indie"))

    def test_a_smaller_ring_forgets_at_once(self):
        ring = self.ring(3)
        for artist in ("A Band", "B Band", "C Band"):
            ring.record(artist, "Indie")
        ring.limit = 1
        self.assertEqual(ring.pairs(), [["C Band", "Indie"]])


class WordListTest(unittest.TestCase):
    def test_comments_blank_lines_and_repeats_are_dropped(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt") as f:
            f.write("# composers\nDvořák   # the real spelling\n\n  Bach \ndvořák\nbach\n")
            f.flush()
            self.assertEqual(qs.read_word_list(f.name), ["Dvořák", "Bach"])

    def test_a_missing_file_is_an_empty_list(self):
        self.assertEqual(qs.read_word_list("/nonexistent/words.txt"), [])

    def test_the_shipped_list_is_a_real_classical_vocabulary(self):
        words = qs.read_word_list(str(SRC / "qobuz_words.txt"))
        self.assertGreater(len(words), 1500)
        for expected in ("Beethoven", "Dvořák", "symphony", "violin concerto", "cello",
                         "Goldberg Variations", "Berliner Philharmoniker", "Les Arts Florissants"):
            self.assertIn(expected, words)


if __name__ == "__main__":
    unittest.main()
