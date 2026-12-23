import base64
import hashlib
import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from scripts import merge_indexes as sync

ROOT = Path(__file__).resolve().parents[1]


def entry(key="a", **fields):
    return {
        "id": key, "name": key, "version": "1.0.0", "repo": "org/demo", "tag": "v1",
        "api": 1, "adult": False, "sha256": {"manifest.json": "a" * 64, "main.js": "b" * 64},
        **fields,
    }


def index(*items):
    return sync.json_bytes({"format": 1, "modules": list(items)})


class ValidationTests(unittest.TestCase):
    def test_entry_types(self):
        for field, values in {
            "id": [42, ""], "name": [["test"], " "], "adult": ["false", 0, None],
            "api": [True, "2", 1.9, -1, -0.5], "version": [1, "n/a", "1.0-rc.1", "1.0z"],
            "repo": ["../demo", 4], "tag": [123], "path": [None, 1, "a/../b"],
            "sha256": [None, {}, {"main.js": 1, "manifest.json": "a" * 64}],
            "requirements": [[1], "login"], "description": [True],
        }.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    self.assertFalse(sync.valid_entry(entry(**{field: value}))[0])
        for optional in ({}, {"path": ""}, {"path": "modules/pkg"}):
            self.assertTrue(sync.valid_entry(entry(**optional))[0])

    def test_strict_index(self):
        for version in [None, True, "1", 1.0, 999]:
            with self.subTest(version=version), self.assertRaises(ValueError):
                sync.parse_index(sync.json_bytes({"format": version, "modules": [entry()]}))
        for data in [b'{}', b'[]', index(), b'{"format":1,"modules":[NaN]}']:
            with self.assertRaises(ValueError):
                sync.parse_index(data)

    def test_numeric_versions(self):
        self.assertGreater(sync.version_key("v1.2.10"), sync.version_key("1.2.9"))
        self.assertEqual(sync.version_key("1.0.0"), sync.version_key("v1"))
        with self.assertRaises(ValueError):
            sync.version_key("1.2.10-beta")

    def test_conflicts_keep_duplicate_sources_and_one_winner(self):
        modules, conflicts, invalid = sync.merge([
            {"name": "first", "modules": [entry(version="1.0.2"), entry(id=42)]},
            {"name": "second", "modules": [entry(version="1.0.3"), entry(version="1.0.11")]},
            {"name": "third", "modules": [entry()]},
        ])
        self.assertEqual([i["version"] for i in modules], ["1.0.11"])
        self.assertEqual([i["reason"] for i in invalid], ["invalid id"])
        self.assertEqual(len(conflicts), 1)
        row = conflicts[0]
        self.assertEqual((row["selected"], row["reason"]), ("second", "higher_version"))
        self.assertEqual([i["version"] for i in row["candidates"]], ["1.0.11", "1.0.3", "1.0.2", "1.0.0"])
        self.assertEqual(sum(item["selected"] for item in row["candidates"]), 1)

    def test_tie_breakers_and_different_digests(self):
        for api, winner, reason in [(1, "first", "source_priority"), (2, "second", "higher_api")]:
            docs = [{"name": "first", "modules": [entry()]},
                    {"name": "second", "modules": [entry(api=api, sha256=dict.fromkeys(["manifest.json", "main.js"], "c" * 64))]}]
            _, rows, _ = sync.merge(docs)
            self.assertEqual((rows[0]["selected"], rows[0]["reason"]), (winner, reason))
            self.assertTrue(rows[0]["same_version_different_hash"])

    def test_same_source_equal_rank_keeps_first(self):
        docs = [{"name": "first", "modules": [entry(tag="one"), entry(tag="two")]}]
        modules, conflicts, _ = sync.merge(docs)
        self.assertEqual(modules[0]["tag"], "one")
        self.assertEqual(conflicts[0]["reason"], "first_in_source")

    def test_same_version_hash_difference_among_losing_candidates(self):
        rows = [entry(version="2"), entry(version="v1"), entry(version="1.0")]
        rows[-1]["sha256"]["main.js"] = "c" * 64
        _, conflicts, _ = sync.merge([{"name": "demo", "modules": rows}])
        self.assertTrue(conflicts[0]["same_version_different_hash"])

    def test_historical_winner_required_for_multiple_sources(self):
        names = [name for name, _ in sync.SOURCES]
        modules = [entry(sources=names)]
        with self.assertRaisesRegex(ValueError, "missing winner"):
            sync.selected_sources(modules, [])
        # Legacy reports recorded one row per comparison. The last row is decisive.
        rows = [{"id": "a", "selected": name, "versions": {name: "1.0.0"}} for name in names]
        self.assertEqual(sync.selected_sources(modules, rows), {"a": names[-1]})

    def test_checked_in_snapshots_reproduce_published_index(self):
        reports = ROOT / "sync-report"
        docs = []
        for source in json.loads((reports / "sources.json").read_bytes()):
            raw = (reports / (source["name"] + ".index.json")).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), source["sha256"])
            docs.append({**source, "modules": sync.parse_index(raw)})
        self.assertEqual([doc["name"] for doc in docs], [name for name, _ in sync.SOURCES])
        modules, conflicts, invalid = sync.merge(docs)
        self.assertEqual(modules, sync.parse_index((ROOT / "index.json").read_bytes()))
        self.assertEqual(conflicts, json.loads((reports / "conflicts.json").read_bytes()))
        self.assertEqual(invalid, json.loads((reports / "invalid.json").read_bytes()))


class FetchTests(unittest.TestCase):
    def test_transport_error_is_logged_before_fallback(self):
        stderr = io.StringIO()
        with patch.object(sync, "fetch", side_effect=[TimeoutError("timeout"), index(entry())]), \
                redirect_stderr(stderr), redirect_stdout(io.StringIO()):
            doc, _ = sync.load_source("demo", ["primary", "mirror"])
        self.assertIn("primary: timeout", stderr.getvalue())
        self.assertEqual(doc["url"], "mirror")

    def test_bad_content_never_uses_mirror(self):
        for raw in [b"bad json", b"{}", index()]:
            with patch.object(sync, "fetch", side_effect=[raw, index(entry())]) as fetch:
                with self.assertRaises(ValueError):
                    sync.load_source("demo", ["primary", "mirror"])
                fetch.assert_called_once_with("primary")

    def test_bad_fetch_response_includes_source_and_url(self):
        with patch.object(sync, "fetch", side_effect=ValueError("size limit")) as fetch:
            with self.assertRaisesRegex(ValueError, "demo primary: size limit"):
                sync.load_source("demo", ["primary", "mirror"])
            fetch.assert_called_once_with("primary")

    def test_retry_limit(self):
        with patch.object(sync, "urlopen", side_effect=TimeoutError()) as request, patch.object(sync.time, "sleep"):
            with self.assertRaises(TimeoutError):
                sync.fetch(sync.SOURCES[0][1][0])
            self.assertEqual(request.call_count, sync.MAX_FETCH_ATTEMPTS)

    def test_permanent_http_failure_stops(self):
        error = HTTPError("https://example.org/", 404, "not found", {}, None)
        with patch.object(sync, "urlopen", side_effect=error) as request, self.assertRaises(ValueError):
            sync.load_source(*sync.SOURCES[0])
        self.assertEqual(request.call_count, 1)

    def test_response_limit_and_api_decoding(self):
        raw = index(entry())
        encoded = base64.encodebytes(raw).decode()
        with patch.object(sync, "urlopen", return_value=io.BytesIO(sync.json_bytes({"content": encoded}))):
            self.assertEqual(sync.fetch(sync.SOURCES[0][1][-1]), raw)
        with patch.object(sync, "urlopen", return_value=io.BytesIO(b"abcd")), patch.object(sync, "MAX_RESPONSE_BYTES", 3):
            with self.assertRaisesRegex(ValueError, "size limit"):
                sync.fetch(sync.SOURCES[0][1][0])


class PublicationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.args = ["--output", str(self.root / "index.json"), "--report-dir", str(self.root / "reports")]
        self.original = [entry(f"m{i}") for i in range(10)]
        self.inputs = [index(entry("official")), index(entry("second")), index(*self.original)]
        self.run_sync(0)
        self.before = self.files()

    def files(self):
        return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def run_sync(self, expected, approve=""):
        logs = io.StringIO()
        with patch.object(sync, "fetch", side_effect=self.inputs), redirect_stdout(logs), redirect_stderr(logs), \
                patch.dict(os.environ, GITHUB_ACTIONS="false"):
            result = sync.main([*self.args, "--approve", approve])
        self.assertEqual(result, expected, logs.getvalue())
        if expected:
            self.assertEqual(self.files(), self.before)
        return logs.getvalue()

    def test_unchanged_run_is_reproducible(self):
        self.run_sync(0)
        self.assertEqual(self.before, self.files())

    def test_invalid_source_does_not_replace_any_files(self):
        self.inputs[0] = index(entry("official", version="1.1"))
        for broken in [index(), index({}), b'{"format":999,"modules":[{}]}', b"invalid"]:
            self.inputs[2] = broken
            self.assertNotIn("manual approval", self.run_sync(2, "f" * 64))
        self.inputs = [index()] * 3
        self.run_sync(2)

    def test_unavailable_source_preserves_snapshots(self):
        self.inputs[0] = index(entry("official", version="1.2"))
        self.inputs[2:] = [TimeoutError()] * len(sync.SOURCES[2][1])
        self.assertIn("unavailable", self.run_sync(2))

    def test_mass_removal_requires_exact_approval_even_with_additions(self):
        self.inputs[2] = index(*self.original[2:], entry("new1"), entry("new2"))
        logs = self.run_sync(2)
        self.assertIn("removed 2/10", logs)
        code = re.search(r"manual approval: ([0-9a-f]{64})", logs)[1]
        original = self.inputs[2]
        self.inputs[2] = index(*self.original[3:])
        self.run_sync(2, code)
        self.inputs[2] = original
        self.run_sync(0, code)
        self.assertNotEqual(self.files(), self.before)

    def test_small_removal_and_upgrade_publish(self):
        self.inputs[2] = index(*self.original[1:])
        self.inputs[1] = index(entry("second", version="1.0.1", sha256=dict.fromkeys(["manifest.json", "main.js"], "e" * 64)))
        self.assertIn("removed=1", self.run_sync(0))

    def test_stale_approval_rejected_when_changes_disappear(self):
        self.assertIn("no longer matches", self.run_sync(2, "e" * 64))

    def test_fewer_than_twenty_percent_net_removals_still_checks_each_source(self):
        self.inputs[1] = index(entry("replacement"))
        logs = self.run_sync(2)
        self.assertIn("removed 1/1", logs)
        self.assertIn("added=1 removed=1", logs)

    def test_blocking_threshold_counts_lost_ids_across_the_index(self):
        self.inputs[2] = index(*self.original[3:])
        self.assertIn("index removed 3/12", self.run_sync(2))

    def test_invalid_entry_cannot_silently_remove_an_id(self):
        self.inputs[2] = index(*self.original[1:], entry("m0", api=True))
        self.assertIn("removed 1/10", self.run_sync(2))

    def test_repo_change_downgrade_and_same_version_digest(self):
        for changes, message in [({"repo": "org/other"}, "source changed"),
                                 ({"version": "0.9"}, "downgrade"),
                                 ({"version": "v1", "sha256": dict.fromkeys(["manifest.json", "main.js"], "c" * 64)}, "digest changed")]:
            self.inputs[1] = index(entry("second", **changes))
            self.assertIn(message, self.run_sync(2))

    def test_winner_source_change_same_repo(self):
        self.inputs[2] = index(*self.original, entry("official", version="2"))
        self.assertIn("official source changed", self.run_sync(2))

    def test_partial_baseline_cannot_bootstrap(self):
        (self.root / "index.json").unlink()
        self.before = self.files()
        self.assertIn("missing published baseline", self.run_sync(2))

    def test_failed_replace_restores_reports_and_retry_checks_winner(self):
        self.inputs[2] = index(*self.original, entry("official", version="0.9"))
        self.run_sync(0)
        self.before = self.files()
        self.inputs[2] = index(*self.original, entry("official", version="2"))
        code = re.search(r"manual approval: ([0-9a-f]{64})", self.run_sync(2))[1]
        replace = Path.replace
        for target in (self.root / "reports" / "invalid.json", self.root / "index.json"):
            def fail_at_target(path, dest):
                if dest == target:
                    raise PermissionError("simulated lock")
                return replace(path, dest)

            with patch.object(Path, "replace", fail_at_target):
                self.assertIn("simulated lock", self.run_sync(2, code))
        self.inputs[2] = index(*self.original, entry("official", version="3"))
        self.assertIn("official source changed", self.run_sync(2))

    def test_mismatched_historical_conflict_rejected(self):
        self.inputs[2] = index(*self.original, entry("official", version="0.9"))
        self.run_sync(0)
        path = self.root / "reports" / "conflicts.json"
        conflicts = json.loads(path.read_bytes())
        conflicts[0]["candidates"][0]["version"] = "2"
        path.write_bytes(sync.json_bytes(conflicts))
        self.before = self.files()
        self.assertIn("inconsistent winner", self.run_sync(2))


if __name__ == "__main__":
    unittest.main()
