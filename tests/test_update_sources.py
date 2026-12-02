import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "update_sources.py"
SPEC = importlib.util.spec_from_file_location("update_sources", MODULE_PATH)
UPDATER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(UPDATER)


class SourceUpdaterTests(unittest.TestCase):
    def test_rejects_private_and_local_urls(self):
        self.assertFalse(UPDATER.public_http_url("http://127.0.0.1/live.m3u"))
        self.assertFalse(UPDATER.public_http_url("http://192.168.1.5/live.m3u"))
        self.assertFalse(UPDATER.public_http_url("http://localhost/live.m3u"))
        self.assertTrue(UPDATER.public_http_url("https://example.com/live.m3u"))

    def test_vod_accepts_only_public_data_cms_sources(self):
        base = {"key": "demo", "name": "Demo", "type": 1, "api": "https://api.example/vod"}
        self.assertTrue(UPDATER.eligible_site(base))
        self.assertFalse(UPDATER.eligible_site({**base, "type": 3}))
        self.assertFalse(UPDATER.eligible_site({**base, "api": "http://127.0.0.1/vod"}))
        self.assertFalse(UPDATER.eligible_site({**base, "name": "成人资源"}))
        self.assertFalse(UPDATER.eligible_site({**base, "jar": "https://example.com/spider.jar"}))

    def test_parses_m3u_and_filters_adult_streams(self):
        body = (
            "#EXTM3U\n"
            '#EXTINF:-1 tvg-id="cctv1" group-title="央视",CCTV-1 综合\n'
            "https://media.example/cctv1.m3u8\n"
            '#EXTINF:-1 group-title="成人频道",成人频道\n'
            "https://media.example/adult.m3u8\n"
        )
        rows = UPDATER.parse_playlist(body, "https://example.com/list.m3u")
        self.assertEqual(1, len(rows))
        self.assertEqual("央视", rows[0][1])
        self.assertEqual("https://media.example/cctv1.m3u8", rows[0][3][-1])

    def test_routes_are_filtered_by_business_kind_before_probe(self):
        cctv = (
            "CCTV-1 综合", "央视",
            '#EXTINF:-1 tvg-id="cctv1",CCTV-1 综合',
            ["https://media.example/cctv1.m3u8"],
        )
        local_tv = (
            "武汉新闻综合", "地方台",
            '#EXTINF:-1 group-title="地方台",武汉新闻综合',
            ["https://media.example/wuhan.m3u8"],
        )
        recorded_music = (
            "摩登兄弟探清水河", "歌星金曲",
            '#EXTINF:-1 group-title="歌星金曲",摩登兄弟探清水河',
            ["https://media.example/song.mp4"],
        )
        game_live = (
            "游戏直播间", "斗鱼",
            '#EXTINF:-1 group-title="斗鱼",游戏直播间',
            ["https://media.example/room.m3u8"],
        )
        self.assertTrue(UPDATER.route_allowed(cctv, "television"))
        self.assertTrue(UPDATER.route_allowed(local_tv, "television"))
        self.assertTrue(UPDATER.route_allowed(
            ("Local channel", "General",
             '#EXTINF:-1 group-title="General",Local channel',
             ["https://media.example/local.m3u8"]),
            "television",
        ))
        self.assertFalse(UPDATER.route_allowed(recorded_music, "television"))
        self.assertFalse(UPDATER.route_allowed(cctv, "live"))
        self.assertFalse(UPDATER.route_allowed(recorded_music, "live"))
        self.assertTrue(UPDATER.route_allowed(game_live, "live"))

    def test_tvbox_relative_live_profiles_resolve_and_filter(self):
        config = {
            "lives": [
                {"name": "Huya", "url": "./lib/huyayqk.m3u"},
                {"name": "Douyu", "url": "./lib/douyuyqk.m3u"},
                {"name": "IPTV", "url": "./lib/iptv.m3u"},
                {"name": "Local", "url": "http://127.0.0.1:9978/list.m3u"},
            ]
        }
        rows = UPDATER.playlist_urls(
            config,
            10,
            "https://cdn.example/repo/config.json",
            "(?:huyayqk|douyuyqk|douyu|huya)",
        )
        self.assertEqual(
            [
                ("https://cdn.example/repo/lib/huyayqk.m3u", ""),
                ("https://cdn.example/repo/lib/douyuyqk.m3u", ""),
            ],
            rows,
        )

    def test_vod_probe_requires_a_recognizable_nonempty_cms_response(self):
        self.assertTrue(UPDATER.valid_cms_response(
            b'{"code":1,"list":[{"vod_id":"1","vod_name":"Demo"}]}'
        ))
        self.assertFalse(UPDATER.valid_cms_response(b'{"error":"not a CMS response"}'))
        self.assertFalse(UPDATER.valid_cms_response(b"<html>upstream error</html>"))

    def test_playlist_selection_applies_route_and_per_channel_caps(self):
        rows = [
            ("CCTV-1 综合", "央视", '#EXTINF:-1 tvg-id="cctv1",CCTV-1 综合', [f"https://a.example/{n}.m3u8"])
            for n in range(6)
        ]
        rows += [
            ("CCTV-2 财经", "央视", '#EXTINF:-1 tvg-id="cctv2",CCTV-2 财经', ["https://b.example/cctv2.m3u8"])
        ]
        results = {
            row[3][-1]: (True, index)
            for index, row in enumerate(rows)
        }
        selected = UPDATER.select_playlist_routes(rows, results, max_routes=4, max_per_channel=3)
        self.assertEqual(4, len(selected))
        self.assertEqual(3, sum(1 for row in selected if UPDATER.channel_key(row) == "cctv1"))
        self.assertEqual(1, sum(1 for row in selected if UPDATER.channel_key(row) == "cctv2"))

    def test_playlist_selection_excludes_unverified_routes(self):
        row = ("CCTV-1 综合", "央视", '#EXTINF:-1 tvg-id="cctv1",CCTV-1 综合',
               ["https://a.example/cctv1.m3u8"])
        selected = UPDATER.select_playlist_routes(
            [row], {row[3][-1]: (False, 4000)}, max_routes=10, max_per_channel=5
        )
        self.assertEqual([], selected)

    def test_probe_latency_marker_replaces_stale_measurement(self):
        row = (
            "CCTV-1 综合",
            "央视",
            '#EXTINF:-1 group-title="央视" xmintv-probe-ms="9000",CCTV-1 综合',
            ["https://media.example/cctv1.m3u8"],
        )
        updated = UPDATER.mark_probe_latency(row, 125)
        self.assertIn('xmintv-probe-ms="125"', updated[2])
        self.assertNotIn('xmintv-probe-ms="9000"', updated[2])

    def test_probe_headers_reads_tvbox_and_extvlcopt_metadata(self):
        row = (
            "CCTV-1 综合",
            "央视",
            '#EXTINF:-1 tvg-id="cctv1" http-user-agent="EXT/3",CCTV-1 综合',
            [
                '#EXTHTTP:{"User-Agent":"Box/1","Referer":"https://guide.example/"}',
                "#EXTVLCOPT:http-cookie=session=abc",
                "https://media.example/live.m3u8|User-Agent=Override/2&Referer=https%3A%2F%2Fother.example%2F",
            ],
        )
        self.assertEqual(
            {
                "User-Agent": "Override/2",
                "Referer": "https://other.example/",
                "Cookie": "session=abc",
            },
            UPDATER.probe_headers(row),
        )

    def test_probe_stream_requires_a_readable_media_segment(self):
        manifest = (
            b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:6\n"
            b"#EXTINF:6,\nsegment.ts\n#EXTINF:6,\nsegment2.ts\n#EXT-X-ENDLIST\n"
        )
        transport_stream = bytes([0x47]) + bytes(187) + bytes([0x47]) + bytes(188)
        seen_headers = []

        def fake_fetch(url, max_bytes=256 * 1024, headers=None):
            seen_headers.append(headers or {})
            if url.endswith(".m3u8"):
                return manifest, "application/vnd.apple.mpegurl"
            return transport_stream, "application/octet-stream"

        with mock.patch.object(UPDATER, "public_http_url", return_value=True), \
                mock.patch.object(UPDATER, "validate_public_resolution"), \
                mock.patch.object(UPDATER, "fetch_probe", side_effect=fake_fetch):
            valid, _ = UPDATER.probe_stream(
                "https://media.example/live.m3u8", {"User-Agent": "TVBox/1"}
            )
        self.assertTrue(valid)
        self.assertEqual([{"User-Agent": "TVBox/1"}] * 3, seen_headers)

        with mock.patch.object(UPDATER, "public_http_url", return_value=True), \
                mock.patch.object(UPDATER, "validate_public_resolution"), \
                mock.patch.object(
                    UPDATER, "fetch_probe",
                    return_value=(b"<html>upstream error</html>", "application/octet-stream"),
                ):
            valid, _ = UPDATER.probe_stream("https://media.example/segment.ts")
        self.assertFalse(valid)

    def test_m3u_routes_keep_safe_origin_and_publish_probe_claim_separately(self):
        rows = UPDATER.parse_playlist(
            '#EXTM3U\n#EXTINF:-1 tvg-id="cctv1" '
            'xmintv-origin="spoofed/source" xmintv-identity-state="confirmed",CCTV-1\n'
            'https://media.example/cctv1.m3u8\n',
            "https://raw.githubusercontent.com/example/repo/main/list.m3u?token=secret",
        )
        self.assertIn('xmintv-origin="raw.githubusercontent.com/example/repo"', rows[0][2])
        self.assertNotIn("spoofed", rows[0][2])
        self.assertNotIn("token", rows[0][2])
        marked = UPDATER.mark_probe_state(rows[0], "television")
        self.assertIn('xmintv-probe-state="media-readable"', marked[2])
        self.assertIn('xmintv-identity-state="pending"', marked[2])
        self.assertNotIn('xmintv-identity-state="confirmed"', marked[2])

    def test_probe_stream_rejects_recorded_mp4_as_a_live_route(self):
        with mock.patch.object(UPDATER, "fetch_probe",
                               return_value=(b"\x00\x00\x00\x18ftypisom", "video/mp4")) as fetch_probe:
            valid, _ = UPDATER.probe_stream("https://media.example/recording.mp4")
            self.assertFalse(valid)
            fetch_probe.assert_not_called()
            valid, _ = UPDATER.probe_stream("https://media.example/live.m3u8")
        self.assertFalse(valid)

    def test_playlist_refresh_rechecks_old_routes_before_new_candidates(self):
        old_row = (
            "CCTV-1 综合", "央视", '#EXTINF:-1 tvg-id="cctv1",CCTV-1 综合',
            ["https://old.example/live.m3u8"],
        )
        new_row = (
            "CCTV-1 综合", "央视", '#EXTINF:-1 tvg-id="cctv1",CCTV-1 综合',
            ["https://new.example/live.m3u8"],
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / "television.m3u").write_text(
                "#EXTM3U\n" + old_row[2] + "\n" + old_row[3][0] + "\n",
                encoding="utf-8",
            )
            calls = []

            def fake_probe_routes(rows, label):
                calls.append((label, [UPDATER.stream_url(row) for row in rows]))
                if label == "last-good":
                    return {UPDATER.stream_url(old_row): (False, 4000)}, [
                        (UPDATER.stream_url(old_row), False, 4000)
                    ]
                return {UPDATER.stream_url(new_row): (True, 210)}, [
                    (UPDATER.stream_url(new_row), True, 210)
                ]

            with mock.patch.object(UPDATER, "OUTPUT", output), \
                    mock.patch.object(
                        UPDATER, "load_playlist_feed", return_value=([new_row], 1, 0)
                    ), \
                    mock.patch.object(UPDATER, "probe_routes", side_effect=fake_probe_routes), \
                    mock.patch.object(UPDATER, "update_health_state"):
                lines, status = UPDATER.collect_playlists(
                    ["https://feed.example/list.m3u"], 1024, 5,
                    "television.m3u", max_routes=5, min_routes=1,
                    max_per_channel=5, max_probe_routes=10,
                )

        self.assertEqual(["last-good", "new-candidates"], [call[0] for call in calls])
        self.assertEqual("https://new.example/live.m3u8", lines[-1])
        self.assertIn('xmintv-probe-ms="210"', lines[1])
        self.assertEqual(1, status["previousRoutes"])
        self.assertEqual(0, status["previousAvailableRoutes"])
        self.assertEqual(1, status["freshAvailableRoutes"])

    def test_playlist_refresh_failure_reports_counts_and_keeps_snapshot(self):
        old_row = (
            "CCTV-1 综合", "央视", '#EXTINF:-1 tvg-id="cctv1",CCTV-1 综合',
            ["https://old.example/live.m3u8"],
        )
        new_row = (
            "CCTV-1 综合", "央视", '#EXTINF:-1 tvg-id="cctv1",CCTV-1 综合',
            ["https://new.example/live.m3u8"],
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            original = "#EXTM3U\n" + old_row[2] + "\n" + old_row[3][0] + "\n"
            (output / "television.m3u").write_text(original, encoding="utf-8")

            def fake_probe_routes(rows, label):
                if label == "last-good":
                    return {UPDATER.stream_url(old_row): (False, 4000)}, [
                        (UPDATER.stream_url(old_row), False, 4000)
                    ]
                return {UPDATER.stream_url(new_row): (False, 4000)}, [
                    (UPDATER.stream_url(new_row), False, 4000)
                ]

            with mock.patch.object(UPDATER, "OUTPUT", output), \
                    mock.patch.object(
                        UPDATER, "load_playlist_feed", return_value=([new_row], 1, 0)
                    ), \
                    mock.patch.object(UPDATER, "probe_routes", side_effect=fake_probe_routes), \
                    mock.patch.object(UPDATER, "update_health_state"):
                with self.assertRaisesRegex(
                    RuntimeError, r"previousAvailableRoutes=0.*freshAvailableRoutes=0"
                ):
                    UPDATER.collect_playlists(
                        ["https://feed.example/list.m3u"], 1024, 5,
                        "television.m3u", max_routes=5, min_routes=1,
                        max_per_channel=5, max_probe_routes=10,
                    )

            self.assertEqual(original, (output / "television.m3u").read_text(encoding="utf-8"))

    def test_main_publishes_failure_status_when_last_good_snapshots_exist(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            output.mkdir()
            config = root / "sources.json"
            config.write_text('{"limits":{}}', encoding="utf-8")
            (output / "vod.json").write_text('{"sites":[]}', encoding="utf-8")
            for name in ("television.m3u", "live.m3u"):
                (output / name).write_text("#EXTM3U\n", encoding="utf-8")

            with mock.patch.object(UPDATER, "CONFIG", config), \
                    mock.patch.object(UPDATER, "OUTPUT", output), \
                    mock.patch.object(UPDATER, "collect_vod", side_effect=RuntimeError("below floor")), \
                    mock.patch.object(
                        UPDATER, "collect_playlists", side_effect=RuntimeError("below floor")
                    ):
                self.assertEqual(0, UPDATER.main())

            report = UPDATER.read_json((output / "status.json").read_bytes())
            self.assertEqual({}, report["results"])
            self.assertEqual({"vod", "television", "live"}, set(report["errors"]))

    def test_last_good_snapshot_migration_enforces_per_channel_cap(self):
        text = "#EXTM3U\n" + "".join(
            f'#EXTINF:-1 tvg-id="cctv1",CCTV-1 综合\nhttps://a.example/{index}.m3u8\n'
            for index in range(7)
        )
        migrated = UPDATER.cap_playlist_snapshot(text, max_routes=3000, max_per_channel=5)
        self.assertEqual(5, sum(1 for line in migrated if line.startswith("#EXTINF:")))


if __name__ == "__main__":
    unittest.main()
