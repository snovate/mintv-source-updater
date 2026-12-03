import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_update_sources import UPDATER


class IncrementalUpdateTests(unittest.TestCase):
    def test_first_initialization_publishes_successful_category_despite_other_failures(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "sources.json"
            config.write_text('{"limits":{}}', encoding="utf-8")
            output = root / "output"
            output.mkdir()
            catalog = {"sites": [{"key": "new", "name": "New", "type": 1,
                                  "api": "https://new.example/api"}]}
            with mock.patch.object(UPDATER, "CONFIG", config), \
                    mock.patch.object(UPDATER, "OUTPUT", output), \
                    mock.patch.object(UPDATER, "collect_vod", return_value=(
                        catalog, {"availableCount": 1, "outcome": "partial"})), \
                    mock.patch.object(UPDATER, "collect_playlists", side_effect=RuntimeError("offline")):
                self.assertEqual(0, UPDATER.main())
            self.assertEqual(catalog, json.loads((output / "vod.json").read_text(encoding="utf-8")))
            self.assertFalse((output / "television.m3u").exists())
            self.assertFalse((output / "live.m3u").exists())
            status = json.loads((output / "status.json").read_text(encoding="utf-8"))
            self.assertEqual({"television", "live"}, set(status["errors"]))

    def test_vod_partial_update_below_floor_retains_pending_and_isolates_exception(self):
        old = {"key": "old", "name": "Old", "type": 1, "api": "https://old.example/api"}
        new = {"key": "new", "name": "New", "type": 1, "api": "https://new.example/api"}
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            (output / "vod.json").write_text(json.dumps({"sites": [old]}), encoding="utf-8")

            def probe(item):
                if item["key"] == "old":
                    raise RuntimeError("one worker failed")
                return True, 20

            with mock.patch.object(UPDATER, "OUTPUT", output), \
                    mock.patch.object(UPDATER, "fetch", return_value=(
                        json.dumps({"sites": [new]}).encode(), 5)), \
                    mock.patch.object(UPDATER, "probe_site", side_effect=probe):
                result, status = UPDATER.collect_vod(
                    {"vodCatalogs": ["https://feed.example/list.json"]}, 10000, 1, 5,
                    {"vodMinSites": 100})
            self.assertEqual(["new", "old"], [site["key"] for site in result["sites"]])
            self.assertEqual("pending", result["sites"][1]["xmintvUpdaterState"])
            self.assertEqual(1, status["availableCount"])
            self.assertTrue(status["belowMinimum"])
            self.assertEqual("partial", status["outcome"])

    def test_route_partial_success_below_floor_does_not_abort_publication(self):
        row = ("CCTV1", "央视", '#EXTINF:-1 tvg-id="cctv1",CCTV1',
               ["https://media.example/live.m3u8"])
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(UPDATER, "OUTPUT", Path(temp)), \
                mock.patch.object(UPDATER, "load_playlist_feed", return_value=([row], 1, 0)), \
                mock.patch.object(UPDATER, "probe_routes", return_value=(
                    {row[3][0]: (True, 25)}, [(row[3][0], True, 25)])), \
                mock.patch.object(UPDATER, "probe_sustained_television_routes",
                                  return_value={row[3][0]: (True, 125000)}):
            lines, status = UPDATER.collect_playlists(
                ["https://feed.example/list"], 10000, 5, "television.m3u",
                min_routes=1000, kind="television")
            self.assertIn(row[3][0], lines)
            self.assertEqual(1, status["availableCount"])
            self.assertTrue(status["belowMinimum"])

    def test_zero_or_header_only_output_cannot_destroy_primary_or_backup(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "television.m3u"
            first = b"#EXTM3U\n#EXTINF:-1,CCTV1\nhttps://media.example/one.m3u8\n"
            second = first.replace(b"one", b"two")
            UPDATER.atomic_write(path, first)
            UPDATER.atomic_write(path, second)
            for bad in (b"", b"#EXTM3U\n"):
                with self.assertRaises(ValueError):
                    UPDATER.atomic_write(path, bad)
            self.assertEqual(second, path.read_bytes())
            self.assertEqual(first, path.with_name(path.name + ".previous").read_bytes())
            path.write_bytes(b"")
            with mock.patch.object(UPDATER, "OUTPUT", Path(temp)):
                UPDATER.recover_outputs()
            self.assertEqual(first, path.read_bytes())

    def test_uninitialized_empty_snapshot_is_quarantined_not_served(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "live.m3u"
            path.write_bytes(b"")
            with mock.patch.object(UPDATER, "OUTPUT", Path(temp)):
                UPDATER.recover_outputs()
            self.assertFalse(path.exists())
            self.assertTrue(path.with_name("live.m3u.invalid").exists())

    def test_retirement_requires_three_rounds_and_grace_and_success_restores(self):
        now = dt.datetime.now(dt.timezone.utc)
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(UPDATER, "OUTPUT", Path(temp)):
            for _ in range(3):
                UPDATER.update_health_state("live", [("url", False, 1000)])
            self.assertTrue(UPDATER.retained_candidate("live", "url"))
            health = UPDATER.read_health_state()
            key = UPDATER.health_identity("live", "url")
            health["routes"][key]["firstFailureAt"] = (now - dt.timedelta(days=2)).isoformat()
            UPDATER.publish("health-state.json", health)
            UPDATER.update_health_state("live", [("url", False, 1000)])
            self.assertFalse(UPDATER.retained_candidate("live", "url"))
            UPDATER.update_health_state("live", [("url", True, 30)])
            self.assertTrue(UPDATER.retained_candidate("live", "url"))

    def test_scheduled_and_low_count_triggers_have_cooldown(self):
        now = dt.datetime.now(dt.timezone.utc)
        previous = {"results": {"vod": {"availableCount": 150, "updatedAt": now.isoformat()}}}
        self.assertEqual("", UPDATER.refresh_reason(previous, "vod", 100, now, True))
        later = now + dt.timedelta(hours=25)
        self.assertEqual("scheduled", UPDATER.refresh_reason(previous, "vod", 100, later, True))
        self.assertEqual("below-minimum", UPDATER.refresh_reason(
            previous, "vod", 100, now + dt.timedelta(hours=2), True, catalog_present=False))
        previous["results"]["vod"]["availableCount"] = 90
        self.assertEqual("", UPDATER.refresh_reason(previous, "vod", 100, now, True))
        self.assertEqual("below-minimum", UPDATER.refresh_reason(
            previous, "vod", 100, now + dt.timedelta(hours=2), True))

    def test_same_round_samples_do_not_multiply_failure_streak(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(UPDATER, "OUTPUT", Path(temp)):
            UPDATER.update_health_state("television", [("url", True, 30), ("url", False, 100)])
            state = UPDATER.read_health_state()["routes"][UPDATER.health_identity("television", "url")]
            self.assertEqual(1, state["consecutiveFailures"])
