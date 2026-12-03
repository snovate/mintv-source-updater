import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import catalog_crypto
from content_policy import classify, feed_hint, allocate, counts
from test_update_sources import UPDATER

KEY = base64.b64encode(bytes(range(32))).decode()  # Public test fixture, never a deployment key.
ENV = {"MINTV_ENCRYPT_CATALOGS": "true", "MINTV_CATALOG_KEY": KEY,
       "MINTV_CATALOG_KEY_ID": "test-only"}


class RatingTests(unittest.TestCase):
    def test_labels_and_conflicts_fail_closed(self):
        self.assertEqual("noadult", classify({"contentRating": "noadult"}))
        self.assertEqual("adult", classify({"contentRating": "noadult"}, "成人资源"))
        self.assertEqual("adult", classify({"adult": True, "contentRating": "noadult"}))
        self.assertEqual("unknown", classify({"contentRating": "bad"}, hint="noadult"))
        self.assertEqual("unknown", classify({}))
        self.assertEqual("noadult", classify({"adult": False}))
        self.assertEqual("adult", classify({"contentRating": "noadult"}, "18+"))
        self.assertEqual("adult", classify({}, "https://missav.example.org/api"))
        self.assertEqual("adult", classify({"contentRating": "noadult", "adult": False}, hint="adult"))

    def test_explicit_feed_categories(self):
        self.assertEqual("adult", feed_hint("https://example.org/tvbox_adult.json"))
        self.assertEqual("noadult", feed_hint("https://example.org/tvbox_nonadult.json"))
        self.assertEqual("unknown", feed_hint("https://example.org/nonadult-other.json"))

    def test_shared_cap_independent_minima_and_restrictive_duplicates(self):
        rows = [dict(id=i, contentRating="noadult", ok=True) for i in range(4)]
        rows += [dict(id=i, contentRating="adult", ok=True) for i in range(3, 8)]
        selected = allocate(rows, classify, 6, 2, lambda row: row["id"])
        self.assertEqual(5, len(selected))
        self.assertEqual("adult", next(row for row in selected if row["id"] == 3)["contentRating"])
        report = counts(selected, classify, lambda row: row["ok"], 4, 2, 2)
        self.assertTrue(report["noadult"]["belowMinimum"])
        self.assertFalse(report["adult"]["belowMinimum"])
        self.assertEqual(2, report["adult"]["count"])

    def test_partial_rating_failure_does_not_block_other_rating(self):
        normal = {"key": "n", "name": "Normal", "type": 1,
                  "api": "https://example.org/n", "contentRating": "noadult",
                  "xmintvUpdaterState": "available"}
        adult = {**normal, "key": "a", "api": "https://example.org/a", "contentRating": "adult"}
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "vod.json").write_text(json.dumps({"sites": [adult]}))
            with mock.patch.object(UPDATER, "OUTPUT", Path(temp)), mock.patch.object(
                    UPDATER, "_collect_vod", side_effect=[
                        ({"sites": [normal]}, {"availableCount": 1}), RuntimeError("one category failed")]):
                value, status = UPDATER.collect_vod({"ratingPolicy": {"enabled": True}}, 10000, 1, 5)
        self.assertEqual(2, len(value["sites"]))
        self.assertEqual(1, status["ratingCounts"]["noadult"]["available"])
        self.assertEqual(0, status["ratingCounts"]["adult"]["available"])
        self.assertEqual("pending", value["sites"][1]["xmintvUpdaterState"])

    def test_adult_only_output_is_structurally_valid_but_plugins_are_not(self):
        site = {"key": "a", "name": "成人", "type": 1,
                "api": "https://example.org/api", "contentRating": "adult"}
        UPDATER.validate_output("vod.json", json.dumps({"sites": [site]}).encode())
        site["jar"] = "https://example.org/plugin.jar"
        with self.assertRaises(ValueError):
            UPDATER.validate_output("vod.json", json.dumps({"sites": [site]}).encode())

    def test_combined_rating_groups_still_share_five_routes_per_channel(self):
        def playlist(label):
            result = ["#EXTM3U"]
            for i in range(4):
                result += [f'#EXTINF:-1 tvg-id="cctv1" contentRating="{label}",CCTV1',
                           f"https://example.org/{label}/{i}.m3u8"]
            return result, {"availableCount": 4}
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(UPDATER, "OUTPUT", Path(temp)), \
                mock.patch.object(UPDATER, "RATING_POLICY", {"televisionAdultMinRoutes": 2}), \
                mock.patch.object(UPDATER, "_collect_playlists", side_effect=[
                    playlist("noadult"), playlist("adult")]):
            lines, report = UPDATER.collect_playlists([], 10000, 5, "television.m3u",
                min_routes=4, kind="television")
        self.assertEqual(5, len(UPDATER.parse_playlist("\n".join(lines), "output", True)))
        self.assertEqual(4, report["ratingCounts"]["noadult"]["available"])
        self.assertEqual(1, report["ratingCounts"]["adult"]["available"])
        self.assertTrue(report["ratingCounts"]["adult"]["belowMinimum"])

    def test_adult_shortage_triggers_refresh_without_normal_shortage(self):
        report = {"results": {"vod": {"updatedAt": "2020-01-01T00:00:00+00:00",
            "availableCount": 100, "ratingCounts": {
            "noadult": {"belowMinimum": False}, "adult": {"belowMinimum": True}}}}}
        import datetime as dt
        reason = UPDATER.refresh_reason(report, "vod", 100, dt.datetime.now(dt.timezone.utc), True)
        self.assertIn("minimum", reason)


class CryptoTests(unittest.TestCase):
    def test_plaintext_default_and_disabled_needs_no_key(self):
        with mock.patch.dict(os.environ, {"MINTV_ENCRYPT_CATALOGS": "false"}, clear=True):
            self.assertEqual(b"{}", catalog_crypto.encode(b"{}", "vod.json"))

    def test_roundtrip_nonce_and_authenticated_identity(self):
        data = b"#EXTM3U\n"
        first = catalog_crypto.encrypt(data, "television.m3u", KEY, "test-only")
        second = catalog_crypto.encrypt(data, "television.m3u", KEY, "test-only")
        self.assertNotEqual(first, second)
        self.assertEqual(data, catalog_crypto.decrypt(first, "television.m3u", KEY, "test-only"))
        for name, key, key_id in (("live.m3u", KEY, "test-only"),
                                 ("television.m3u", base64.b64encode(bytes(32)).decode(), "test-only"),
                                 ("television.m3u", KEY, "wrong-id")):
            with self.assertRaises(Exception):
                catalog_crypto.decrypt(first, name, key, key_id)
        value = json.loads(first)
        cipher = bytearray(base64.b64decode(value["ciphertext"]))
        cipher[0] ^= 1
        value["ciphertext"] = base64.b64encode(cipher).decode()
        with self.assertRaises(Exception):
            catalog_crypto.decrypt(json.dumps(value).encode(), "television.m3u", KEY, "test-only")

    def test_android_cross_language_fixture(self):
        with mock.patch("catalog_crypto.os.urandom", return_value=bytes(range(12))):
            value = json.loads(catalog_crypto.encrypt(b"#EXTM3U\\n", "television.m3u", KEY, "test-only"))
        self.assertEqual("ZEeOT4jWl0fjx4heox/TFpAds5m6k19AuA==", value["ciphertext"])

    def test_encrypted_primary_backup_and_recovery_never_nest_or_publish_plain_backup(self):
        one = b"#EXTM3U\n#EXTINF:-1 contentRating=\"noadult\",CCTV1\nhttps://example.org/1.m3u8\n"
        two = one.replace(b"/1.", b"/2.")
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, ENV):
            root = Path(temp)
            path = root / "television.m3u"
            path.write_bytes(one)  # Migration from existing plaintext snapshot.
            UPDATER.atomic_write(path, two)
            backup = path.with_name(path.name + ".previous")
            self.assertEqual("mintv-catalog", json.loads(backup.read_bytes())["format"])
            self.assertEqual(one, catalog_crypto.decode(backup.read_bytes(), path.name))
            path.write_bytes(b"")
            with mock.patch.object(UPDATER, "OUTPUT", root):
                UPDATER.recover_outputs()
            self.assertEqual(one, catalog_crypto.decode(path.read_bytes(), path.name))

    def test_missing_key_never_replaces_valid_snapshot(self):
        data = b"#EXTM3U\n#EXTINF:-1,CCTV1\nhttps://example.org/a.m3u8\n"
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "television.m3u"
            path.write_bytes(data)
            with mock.patch.dict(os.environ, {"MINTV_ENCRYPT_CATALOGS": "true"}, clear=True):
                with self.assertRaises(Exception):
                    UPDATER.atomic_write(path, data)
            self.assertEqual(data, path.read_bytes())

    def test_wrong_key_recovery_does_not_quarantine_encrypted_primary(self):
        data = b"#EXTM3U\n#EXTINF:-1,CCTV1\nhttps://example.org/a.m3u8\n"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "television.m3u"
            encrypted = catalog_crypto.encrypt(data, path.name, KEY, "test-only")
            path.write_bytes(encrypted)
            with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(UPDATER, "OUTPUT", root):
                UPDATER.recover_outputs()
            self.assertEqual(encrypted, path.read_bytes())

    def test_enabling_encryption_migrates_existing_primary_and_backup_without_network(self):
        data = b"#EXTM3U\n#EXTINF:-1,CCTV1\nhttps://example.org/a.m3u8\n"
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, ENV):
            root = Path(temp)
            path = root / "television.m3u"
            path.write_bytes(data)
            path.with_name(path.name + ".previous").write_bytes(data)
            with mock.patch.object(UPDATER, "OUTPUT", root):
                UPDATER.recover_outputs()
            self.assertEqual("mintv-catalog", json.loads(path.read_bytes())["format"])
            self.assertEqual("mintv-catalog", json.loads(path.with_name(path.name + ".previous").read_bytes())["format"])
