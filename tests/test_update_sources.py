import importlib.util
import unittest
from pathlib import Path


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


if __name__ == "__main__":
    unittest.main()
