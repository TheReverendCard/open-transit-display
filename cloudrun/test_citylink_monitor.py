"""Offline unit tests; never contact Ride Guide or publish any feed records."""
import importlib.util
import io
import json
from zipfile import ZipFile
from pathlib import Path
from contextlib import redirect_stdout
from unittest import TestCase
from unittest.mock import patch
import unittest

SCRIPT = Path(__file__).parent / "citylink_monitor.py"
spec = importlib.util.spec_from_file_location("citylink_monitor", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
SHA = "a" * 40


class MonitorTest(TestCase):
    def test_outside_service_never_connects(self):
        with patch.object(mod, "static_files", return_value=(SHA, Path("unused.zip"), Path("unused.json"))), \
             patch.object(mod, "windows", return_value={
                "covered_from": 0, "covered_until": 9999999999, "intervals": []}), \
             patch.object(mod, "collect") as collect, redirect_stdout(io.StringIO()) as output:
            result = mod.probe()
        self.assertEqual(result["status"], "skipped_outside_service")
        collect.assert_not_called()
        self.assertIn("CITYLINK_MONITOR=", output.getvalue())

    def test_failure_excludes_exception_details(self):
        with patch.object(mod, "static_files", side_effect=RuntimeError("secret GPS data")), \
             redirect_stdout(io.StringIO()) as output:
            result = mod.probe()
        self.assertEqual(result["status"], "error")
        self.assertNotIn("secret GPS data", output.getvalue())
        self.assertIn('"error_type":"RuntimeError"', output.getvalue())

    def test_active_records_only_aggregate_data(self):
        async def fake_collect(*args, **kwargs):
            return None

        summary = {"generated_at_utc": "2026-10-25T01:00:00+00:00", "feeds": {
            kind: {"entities": n, "source_age_seconds_at_generation": 4,
                   "oldest_entity_age_seconds_at_generation": 9}
            for kind, n in (("tripupdates", 4), ("vehiclepositions", 2), ("alerts", 0))
        }}
        class FakeBridge:
            def __init__(self, index):
                self.index = index
            def status(self):
                return {"counters": {"packets_seen": 3, "decode_errors": 0}}

        with patch.object(mod, "static_files", return_value=(SHA, Path("unused.zip"), Path("unused.json"))), \
             patch.object(mod, "windows", return_value={
                "covered_from": 0, "covered_until": 9999999999,
                "intervals": [[0, 9999999999]]}), \
             patch.object(mod, "StaticIndex", return_value=object()), \
             patch.object(mod, "Bridge", FakeBridge), \
             patch.object(mod, "collect", fake_collect), \
             patch.object(mod, "metadata", return_value=summary), \
             redirect_stdout(io.StringIO()) as output:
            result = mod.probe()
        self.assertEqual(result["status"], "sampled")
        self.assertIn('"tripupdates":4', output.getvalue())
        self.assertNotIn("vehicle_id", output.getvalue())
        self.assertNotIn("latitude", output.getvalue())


class TimetableCacheTest(TestCase):
    def setUp(self):
        super().setUp()
        self.assertIsNone(mod.STATIC_CACHE)
        self.addCleanup(self.clear_cache)
        memory = io.BytesIO()
        with ZipFile(memory, "w") as archive:
            for name in ("agency", "trips", "stop_times", "routes", "stops", "calendar_dates"):
                archive.writestr(name + ".txt", "test")
        self.archive = memory.getvalue()
        self.version = SHA
        self.bad_map = False
        self.calls = []
        patcher = patch.object(mod, "download", side_effect=self.download)
        patcher.start()
        self.addCleanup(patcher.stop)

    def clear_cache(self):
        if mod.STATIC_CACHE is not None:
            mod.STATIC_CACHE[1].cleanup()
            mod.STATIC_CACHE = None

    def download(self, url, **kwargs):
        self.calls.append(url)
        if url == mod.API_REF:
            return json.dumps({"commit": {"sha": self.version}}).encode()
        self.assertTrue(url.startswith(f"{mod.RAW_BASE}/{self.version}/citylink/"))
        if url.endswith("/gtfs.zip"):
            return self.archive
        return b"invalid" if self.bad_map else b'{"derived":true,"trips":[]}'

    def check_counts(self, refs, payloads):
        self.assertEqual(self.calls.count(mod.API_REF), refs)
        self.assertEqual(len(self.calls) - refs, payloads)

    def test_warm_unchanged_probe_downloads_only_the_ref(self):
        with patch.object(mod, "windows", return_value={
                "covered_from": 0, "covered_until": 9999999999, "intervals": []
        }), patch.object(mod, "collect") as collect, redirect_stdout(io.StringIO()) as output:
            for _ in range(2):
                self.assertEqual(mod.probe()["status"], "skipped_outside_service")
        collect.assert_not_called()
        records = [json.loads(line.split("=", 1)[1]) for line in output.getvalue().splitlines()]
        self.assertEqual([record["static_cache_hit"] for record in records], [False, True])
        self.check_counts(refs=2, payloads=2)

    def test_change_downloads_both_and_evicts_old_pair(self):
        _, old_zip, old_map = mod.static_files()
        self.version = "b" * 40
        commit, new_zip, new_map = mod.static_files()
        self.assertEqual(commit, self.version)
        self.assertTrue(new_zip.exists() and new_map.exists())
        self.assertFalse(old_zip.exists() or old_map.exists())
        self.assertEqual(mod.static_files(), (commit, new_zip, new_map))
        self.check_counts(refs=3, payloads=4)

    def test_bad_refresh_reports_error_without_using_old_version(self):
        _, first_zip, _ = mod.static_files()
        self.version = "b" * 40
        self.bad_map = True
        with patch.object(mod, "windows") as windows, redirect_stdout(io.StringIO()):
            self.assertEqual(mod.probe()["status"], "error")
        windows.assert_not_called()
        self.assertTrue(first_zip.exists())
        self.assertEqual(mod.STATIC_CACHE[0], SHA)
        self.bad_map = False
        self.assertEqual(mod.static_files()[0], self.version)
        self.assertFalse(first_zip.exists())
        self.check_counts(refs=3, payloads=6)


if __name__ == "__main__":
    unittest.main()
