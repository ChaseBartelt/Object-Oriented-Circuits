"""Damaged install descriptors and unexpected update replies are errors, not tracebacks."""
# The editor shows the updater's one JSON line; an uncaught exception would put a Python
# traceback in front of the user instead. Nothing here contacts the network or runs Setup.
import contextlib
from http.client import IncompleteRead
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError

from circuitlab.tooling import distribution, updates


class UpdateMetadataTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.record = dict(schema=1, product=distribution.PRODUCT, version="1.1.0",
                           python="versions/1.1.0/python.exe", library="versions/1.1.0/chips",
                           extension="versions/1.1.0/ooc.vsix", runtime_bundle="versions/1.1.0/runtime.json")
        for field in ("python", "library", "extension", "runtime_bundle"):
            path = self.root / self.record[field]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")
        self.save(self.record)
        self.tag = "ooc-v1.2.0"
        self.manifest = updates.BASE + self.tag + "/ooc-release.json"

    def save(self, record):
        (self.root / "install.json").write_text(json.dumps(record), encoding="utf-8")

    def fetcher(self, feed, manifest=None):
        return lambda url, limit: json.dumps(feed if url == updates.API else manifest).encode()

    def run_main(self, *arguments):
        output = io.StringIO()
        with patch.object(sys, "argv", ["updates", *arguments, "--root", str(self.root)]), \
             contextlib.redirect_stdout(output):
            status = updates.main()
        return status, json.loads(output.getvalue())

    def test_install_descriptor_of_the_wrong_shape_asks_for_repair(self):
        missing = {key: value for key, value in self.record.items() if key != "python"}
        for record in ([], "text", None, missing, {**self.record, "python": 5}, {**self.record, "library": None}):
            with self.subTest(record=record):
                self.save(record)
                with self.assertRaises(ValueError):
                    distribution.read_install(self.root)
                status, reply = self.run_main("check")
                self.assertEqual(status, 1)
                self.assertTrue(reply["error"])
        self.save(missing)
        with self.assertRaisesRegex(ValueError, "Installed python is missing"):
            distribution.read_install(self.root)

    def test_release_feed_of_the_wrong_shape_is_rejected(self):
        listed = [dict(name="ooc-release.json", browser_download_url=self.manifest)]
        for feed in ([], "text", None, dict(tag_name=self.tag, assets=None),
                     dict(tag_name=self.tag, assets=["ooc-release.json"])):
            with self.subTest(feed=feed), self.assertRaises(ValueError):
                updates.check(self.root, self.fetcher(feed))
        for tag in (None, 5):
            with self.subTest(tag=tag):
                result = updates.check(self.root, self.fetcher(dict(tag_name=tag, assets=listed)))
                self.assertFalse(result["available"])
                self.assertIn("No packaged OOC release", result["message"])
        release = dict(schema=1, product=distribution.PRODUCT, version="1.2.0")
        for manifest in ([], None, release, {**release, "windows_x64": "installer.exe"},
                         {**release, "windows_x64": None}):
            with self.subTest(manifest=manifest), self.assertRaises(ValueError):
                updates.check(self.root, self.fetcher(dict(tag_name=self.tag, assets=listed), manifest))

    def test_offline_or_dropped_connection_is_one_json_error(self):
        for failure in (URLError("getaddrinfo failed"), TimeoutError("timed out"), IncompleteRead(b"partial")):
            with self.subTest(failure=failure), patch.object(updates, "urlopen", side_effect=failure):
                status, reply = self.run_main("check")
                self.assertEqual(status, 1)
                self.assertTrue(reply["error"])


if __name__ == "__main__":
    unittest.main()
