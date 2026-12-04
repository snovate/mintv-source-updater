import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "update_sources.py"
SPEC = importlib.util.spec_from_file_location("update_sources", MODULE_PATH)
UPDATER = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = UPDATER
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

    def test_fair_channel_order_interleaves_alternate_routes(self):
        rows = [
            (channel, "央视", f'#EXTINF:-1 tvg-id="{channel}",{channel}',
             [f"https://{host}.example/{channel}.m3u8"])
            for channel, host in (
                ("cctv1", "a"), ("cctv1", "b"), ("cctv1", "c"),
                ("cctv2", "d"), ("cctv2", "e"), ("cctv3", "f"),
            )
        ]
        ordered = UPDATER.fair_channel_order(rows)
        self.assertEqual(
            ["cctv1", "cctv2", "cctv3", "cctv1", "cctv2", "cctv1"],
            [UPDATER.channel_key(row) for row in ordered],
        )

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

    def test_recent_success_cache_expires_and_ignores_failed_routes(self):
        checked = UPDATER.dt.datetime(2026, 12, 4, 0, 0, tzinfo=UPDATER.dt.timezone.utc)
        now = checked + UPDATER.dt.timedelta(hours=6)
        identity = "https://media.example/cctv1.m3u8"
        health = {"routes": {
            UPDATER.health_identity("television", identity): {
                "status": "available",
                "lastCheckedAt": checked.isoformat(),
                "lastLatencyMs": 321,
            }
        }}
        self.assertTrue(UPDATER.recent_success("television", identity, health, now, 12))
        self.assertFalse(UPDATER.recent_success(
            "television", identity, health,
            checked + UPDATER.dt.timedelta(hours=13), 12
        ))
        health["routes"][UPDATER.health_identity("television", identity)]["status"] = "quarantined"
        self.assertFalse(UPDATER.recent_success("television", identity, health, now, 12))

    def test_failed_route_retry_uses_bounded_backoff(self):
        checked = UPDATER.dt.datetime(2026, 12, 4, 0, 0, tzinfo=UPDATER.dt.timezone.utc)
        identity = "https://media.example/cctv1.m3u8"
        key = UPDATER.health_identity("television", identity)
        health = {"routes": {key: {
            "status": "quarantined", "lastCheckedAt": checked.isoformat(),
            "consecutiveFailures": 2,
        }}}
        self.assertTrue(UPDATER.retry_deferred(
            "television", identity, health, checked + UPDATER.dt.timedelta(hours=1)
        ))
        self.assertFalse(UPDATER.retry_deferred(
            "television", identity, health, checked + UPDATER.dt.timedelta(hours=2)
        ))
        health["routes"][key]["status"] = "retired"
        self.assertTrue(UPDATER.retry_deferred(
            "television", identity, health, checked + UPDATER.dt.timedelta(hours=23)
        ))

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

    def test_television_probe_requires_ffmpeg_video_frame_decode(self):
        row = ("CCTV6", "央视", '#EXTINF:-1 tvg-id="cctv6",CCTV6',
               ["https://media.example/audio/cctv6_2.m3u8"])
        with mock.patch.object(UPDATER.shutil, "which", return_value="ffmpeg"), \
                mock.patch.object(UPDATER.subprocess, "run",
                                  return_value=mock.Mock(
                                      returncode=0, stdout="frame=1\nout_time_us=8000000\nprogress=end\n"
                                  )) as run:
            valid, _ = UPDATER.probe_television_video(
                row[3][-1], {"User-Agent": "MinTV/1"}
            )
        self.assertTrue(valid)
        args = run.call_args.args[0]
        self.assertIn("0:v:0", args)
        self.assertIn(str(UPDATER.TELEVISION_DECODE_SAMPLE_SECONDS), args)
        self.assertIn("https://media.example/audio/cctv6_2.m3u8", args)

    def test_television_probe_fails_closed_without_decoder_or_on_decode_error(self):
        url = "https://media.example/live.m3u8"
        with mock.patch.object(UPDATER.shutil, "which", return_value=None):
            self.assertFalse(UPDATER.probe_television_video(url)[0])
        with mock.patch.object(UPDATER.shutil, "which", return_value="ffmpeg"), \
                mock.patch.object(UPDATER.subprocess, "run",
                                  return_value=mock.Mock(
                                      returncode=1, stdout="frame=0\nout_time_us=0\n"
                                  )):
            self.assertFalse(UPDATER.probe_television_video(url)[0])
        with mock.patch.object(UPDATER.shutil, "which", return_value="ffmpeg"), \
                mock.patch.object(UPDATER.subprocess, "run",
                                  return_value=mock.Mock(
                                      returncode=0, stdout="frame=0\nout_time_us=0\n"
                                  )):
            self.assertFalse(UPDATER.probe_television_video(url)[0])

    def test_probe_routes_uses_video_decode_only_for_television(self):
        row = ("CCTV6", "央视", '#EXTINF:-1 tvg-id="cctv6",CCTV6',
               ["https://media.example/cctv6.m3u8"])
        with mock.patch.object(UPDATER, "probe_television_route",
                               return_value=(True, 123, {})) as video_probe, \
                mock.patch.object(UPDATER, "probe_stream",
                                  return_value=(True, 45)) as generic_probe:
            result, _ = UPDATER.probe_routes([row], "test", "television")
            self.assertEqual((True, 123), result[row[3][-1]])
            video_probe.assert_called_once()
            generic_probe.assert_not_called()
            result, _ = UPDATER.probe_routes([row], "test", "live")
            self.assertEqual((True, 45), result[row[3][-1]])
            generic_probe.assert_called_once()

    def test_single_television_route_probe_contract_returns_playability(self):
        api = object()
        with mock.patch.object(
                UPDATER.television_quality, "_inspect",
                return_value=(True, 120, {"decoded": True})) as inspect:
            result = UPDATER.television_quality.TelevisionRouteProbe(api).probe(
                "https://media.example/cctv1.m3u8", {}
            )
        self.assertTrue(result.available)
        self.assertEqual(120, result.elapsed_ms)
        self.assertTrue(result.details["decoded"])
        inspect.assert_called_once()

    def test_television_baseline_unions_main_and_previous_and_classifies_known_legacy(self):
        main = '#EXTM3U\n#EXTINF:-1,CCTV-1 综合\nhttps://a.example/cctv1.m3u8\n'
        backup = (
            '#EXTM3U\n#EXTINF:-1 group-title="卫视",湖南卫视\nhttps://b.example/hunan.m3u8\n'
            '#EXTINF:-1 group-title="成人频道",成人频道\nhttps://adult.example/live.m3u8\n'
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / "television.m3u").write_text(main, encoding="utf-8")
            (output / "television.m3u.previous").write_text(backup, encoding="utf-8")
            token = UPDATER.ACTIVE_RATING.set("noadult")
            try:
                with mock.patch.object(UPDATER, "OUTPUT", output), \
                        mock.patch.object(UPDATER.catalog_crypto, "decode",
                                          side_effect=lambda body, name: body):
                    rows = UPDATER.television_baseline("television.m3u")
            finally:
                UPDATER.ACTIVE_RATING.reset(token)
        self.assertEqual(
            {"https://a.example/cctv1.m3u8", "https://b.example/hunan.m3u8"},
            {UPDATER.stream_url(row) for row in rows},
        )
        self.assertEqual(2, len(rows))

    def test_television_quality_samples_low_mid_high_and_keeps_master_route(self):
        class Api:
            def fetch_probe(self, url, max_bytes=256 * 1024, headers=None):
                if url.endswith("master.m3u8"):
                    return (b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=200000\nlow.m3u8\n"
                            b"#EXT-X-STREAM-INF:BANDWIDTH=900000\nmid.m3u8\n"
                            b"#EXT-X-STREAM-INF:BANDWIDTH=2400000\nhigh.m3u8\n",
                            "application/vnd.apple.mpegurl")
                return b"#EXTM3U\n", "application/vnd.apple.mpegurl"

            def probe_television_video(self, url, headers):
                self.decoded = url
                return True, 8000

            def media_segment_valid(self, body, kind):
                return True

        api = Api()
        sampled = []

        def sample(_api, url, _headers, bandwidth):
            sampled.append((bandwidth, url))
            return {"headroom": 2.0, "bitrate": bandwidth, "progression": "advanced"}

        with mock.patch.object(UPDATER.television_quality, "sample_playlist", side_effect=sample):
            valid, _, metrics = UPDATER.television_quality.inspect(
                api, "https://cdn.example/master.m3u8", {}
            )
        self.assertTrue(valid)
        self.assertEqual([200000, 900000, 2400000], [item[0] for item in sampled])
        self.assertEqual("https://cdn.example/low.m3u8", api.decoded)
        self.assertEqual(3, metrics["sampledVariants"])
        self.assertEqual("https://cdn.example/low.m3u8", metrics["lowRateFallbackUrl"])

    def test_television_master_is_rejected_when_a_sampled_rendition_fails(self):
        api = type("Api", (), {
            "fetch_probe": lambda self, url, **kwargs: (
                b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=200000\nlow.m3u8\n"
                b"#EXT-X-STREAM-INF:BANDWIDTH=900000\nhigh.m3u8\n",
                "application/vnd.apple.mpegurl",
            ),
            "probe_television_video": mock.Mock(return_value=(True, 1000)),
        })()
        samples = iter(({"bitrate": 200000}, None))
        with mock.patch.object(
                UPDATER.television_quality, "sample_playlist",
                side_effect=lambda *_args: next(samples)):
            valid, _, _ = UPDATER.television_quality.inspect(
                api, "https://cdn.example/master.m3u8", {}
            )
        self.assertFalse(valid)
        api.probe_television_video.assert_not_called()

    def test_television_rank_caps_five_and_prefers_response_speed_and_independent_host(self):
        rows = [
            ("CCTV-1 综合", "央视", f'#EXTINF:-1 tvg-id="cctv1",{i}', [f"https://{host}/{i}.m3u8"])
            for i, host in enumerate(("a.example", "a.example", "b.example", "c.example", "d.example", "e.example"))
        ]
        results = {UPDATER.stream_url(row): (True, index + 10) for index, row in enumerate(rows)}
        metrics = {
            UPDATER.stream_url(row): {
                "bitrate": (900000 if index == 1 else 400000 + index * 100000),
                "headroom": 2.0, "adaptive": index == 0,
            }
            for index, row in enumerate(rows)
        }
        api = type("Api", (), {
            "stream_url": staticmethod(UPDATER.stream_url),
            "channel_key": staticmethod(UPDATER.channel_key),
            "health_identity": staticmethod(lambda kind, url: url),
            "read_health_state": staticmethod(lambda: {"routes": {}}),
            "CONFIG": Path("missing-sources.json"),
            "json": __import__("json"),
            "television_coverage_key": staticmethod(UPDATER.television_coverage_key),
        })()
        selected = UPDATER.television_quality.rank(api, rows, results, 100, 5, metrics)
        self.assertEqual(5, len(selected))
        self.assertEqual(5, len({UPDATER.stream_url(row) for row in selected}))
        self.assertEqual(UPDATER.stream_url(rows[0]), UPDATER.stream_url(selected[0]))
        self.assertGreaterEqual(len({UPDATER.urllib.parse.urlsplit(UPDATER.stream_url(row)).hostname
                                     for row in selected}), 4)

    def test_television_collection_never_calls_long_decode(self):
        row = ("CCTV-1 综合", "央视", '#EXTINF:-1 tvg-id="cctv1",CCTV-1 综合',
               ["https://media.example/cctv1.m3u8"])
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch.object(UPDATER, "OUTPUT", Path(temporary)), \
                mock.patch.object(UPDATER, "CONFIG", Path(temporary) / "sources.json"), \
                mock.patch.object(UPDATER, "load_playlist_feed", return_value=([row], 1, 0)), \
                mock.patch.object(UPDATER, "probe_routes",
                                  return_value=({row[3][0]: (True, 50)},
                                                [(row[3][0], True, 50)])), \
                mock.patch.object(UPDATER, "probe_sustained_television_routes",
                                  side_effect=AssertionError("long decode must not run"),
                                  create=True), \
                mock.patch.object(UPDATER, "update_health_state"):
            lines, status = UPDATER.collect_playlists(
                ["https://feed.example/list.m3u"], 1024, 5,
                "television.m3u", max_routes=5, min_routes=1,
                max_per_channel=5, max_probe_routes=10, kind="television",
            )
        self.assertIn("https://media.example/cctv1.m3u8", lines)
        self.assertEqual("sampled-only", status["qualityLimits"]["continuousDecode"])

    def test_television_probe_rejects_non_media_payload(self):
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
        self.assertIn('xmintv-probe-state="sampled-readable"', marked[2])
        self.assertIn('xmintv-probe-scope="transport-sample"', marked[2])
        self.assertIn('xmintv-identity-state="pending"', marked[2])
        self.assertNotIn('xmintv-identity-state="confirmed"', marked[2])

    def test_television_coverage_normalizes_cctv_aliases(self):
        self.assertEqual(
            "cctv6",
            UPDATER.television_coverage_key(
                ("CCTV-6 电影", "央视", '#EXTINF:-1 tvg-id="CCTV6",CCTV-6 电影', [])
            ),
        )
        self.assertEqual(
            "cctv13",
            UPDATER.television_coverage_key(
                ("CCTV13 新闻", "央视", '#EXTINF:-1,CCTV13 新闻', [])
            ),
        )

    def test_television_probe_marker_distinguishes_decode_from_identity(self):
        row = ("CCTV6", "央视", '#EXTINF:-1 tvg-id="cctv6",CCTV6', [])
        marked = UPDATER.mark_probe_state(
            row, "television", "video-decoded", "video-decode-8s"
        )
        self.assertIn('xmintv-probe-state="video-decoded"', marked[2])
        self.assertIn('xmintv-probe-scope="video-decode-8s"', marked[2])
        self.assertIn('xmintv-identity-state="pending"', marked[2])
        live = UPDATER.mark_probe_state(row, "live")
        self.assertIn('xmintv-probe-state="sampled-readable"', live[2])
        self.assertNotIn("xmintv-identity-state", live[2])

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
            config = output / "sources.json"
            config.write_text(
                '{"requiredTelevisionChannels":["cctv1","cctv2"]}', encoding="utf-8"
            )
            (output / "television.m3u").write_text(
                "#EXTM3U\n" + old_row[2] + "\n" + old_row[3][0] + "\n",
                encoding="utf-8",
            )
            calls = []

            def fake_probe_routes(rows, label, kind=""):
                calls.append((label, [UPDATER.stream_url(row) for row in rows]))
                if label == "last-good":
                    return {UPDATER.stream_url(old_row): (False, 4000)}, [
                        (UPDATER.stream_url(old_row), False, 4000)
                    ]
                return {UPDATER.stream_url(new_row): (True, 210)}, [
                    (UPDATER.stream_url(new_row), True, 210)
                ]

            with mock.patch.object(UPDATER, "OUTPUT", output), \
                    mock.patch.object(UPDATER, "CONFIG", config), \
                    mock.patch.object(
                        UPDATER, "load_playlist_feed", return_value=([new_row], 1, 0)
                    ), \
                    mock.patch.object(UPDATER, "probe_routes", side_effect=fake_probe_routes), \
                    mock.patch.object(UPDATER, "update_health_state"):
                lines, status = UPDATER.collect_playlists(
                    ["https://feed.example/list.m3u"], 1024, 5,
                    "television.m3u", max_routes=5, min_routes=1,
                    max_per_channel=5, max_probe_routes=10, kind="television",
                )

        self.assertEqual(["last-good", "new-candidates"], [call[0] for call in calls])
        self.assertEqual("https://new.example/live.m3u8", lines[2])
        self.assertNotIn("https://old.example/live.m3u8", lines)
        self.assertIn('xmintv-probe-ms="210"', lines[1])
        self.assertIn('xmintv-version="', lines[0])
        self.assertIn('xmintv-content-sha256="', lines[0])
        self.assertNotIn('xmintv-probe-state="pending"', "\n".join(lines))
        self.assertEqual(1, status["previousRoutes"])
        self.assertEqual(0, status["previousAvailableRoutes"])
        self.assertEqual(1, status["freshAvailableRoutes"])
        self.assertEqual(["cctv2"], status["requiredChannelCoverage"]["missing"])
        self.assertEqual("partial", status["coverageState"])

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

            def fake_probe_routes(rows, label, kind=""):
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

    def test_television_update_ignores_legacy_sustained_probe_and_publishes_short_decode(self):
        row = (
            "CCTV-6 电影", "央视", '#EXTINF:-1 tvg-id="cctv6",CCTV-6 电影',
            ["https://media.example/cctv6.m3u8"],
        )
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.object(UPDATER, "OUTPUT", Path(temporary)), \
                    mock.patch.object(UPDATER, "load_playlist_feed", return_value=([row], 1, 0)), \
                    mock.patch.object(
                        UPDATER, "probe_routes",
                        return_value=({row[3][0]: (True, 50)}, [(row[3][0], True, 50)]),
                    ), \
                    mock.patch.object(
                        UPDATER, "probe_sustained_television_routes",
                        side_effect=AssertionError("long decode must not run"), create=True,
                    ), \
                    mock.patch.object(UPDATER, "update_health_state"):
                lines, status = UPDATER.collect_playlists(
                        ["https://feed.example/list.m3u"], 1024, 5,
                        "television.m3u", max_routes=5, min_routes=1,
                        max_per_channel=5, max_probe_routes=10, kind="television",
                    )
                self.assertEqual(1, status["availableCount"])
                self.assertIn("https://media.example/cctv6.m3u8", lines)
            self.assertIn('xmintv-probe-scope="short-video-quality"', "\n".join(lines))

    def test_main_publishes_failure_status_when_last_good_snapshots_exist(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            output.mkdir()
            config = root / "sources.json"
            config.write_text('{"limits":{}}', encoding="utf-8")
            (output / "vod.json").write_text(
                '{"sites":[{"key":"old","name":"Old","type":1,"api":"https://cms.example/api"}]}',
                encoding="utf-8")
            for name in ("television.m3u", "live.m3u"):
                (output / name).write_text(
                    "#EXTM3U\n#EXTINF:-1,CCTV1\nhttps://media.example/live.m3u8\n",
                    encoding="utf-8")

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
