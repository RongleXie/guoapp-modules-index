import base64
import errno
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
from http.client import HTTPResponse
from pathlib import Path
from unittest.mock import Mock, patch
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

    def test_duplicate_keys_rejected_at_every_depth(self):
        for key in (b'"format"', b'"modules"', b'"adult"', b'"version"', b'"main.js"'):
            raw = index(entry()).replace(key + b':', key + b':null,' + key + b':', 1)
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "duplicate JSON key"):
                sync.parse_index(raw)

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

    def verify_snapshots(self, root):
        reports = root / "sync-report"
        metadata = sync.strict_json((reports / "sources.json").read_bytes())
        self.assertEqual([source["name"] for source in metadata], [name for name, _ in sync.SOURCES])
        docs = []
        expected_metadata = []
        for source, (name, urls) in zip(metadata, sync.SOURCES):
            self.assertIn(source["url"], urls)
            raw = (reports / (name + ".index.json")).read_bytes()
            expected_metadata.append({"name": name, "url": source["url"], "sha256": hashlib.sha256(raw).hexdigest()})
            docs.append({**source, "modules": sync.parse_index(raw)})
        modules, conflicts, invalid = sync.merge(docs)
        published = (root / "index.json").read_bytes()
        for item in sync.parse_index(published):
            valid, reason = sync.valid_entry(item)
            self.assertTrue(valid, reason)
        # Plain Python equality would accept True, 1 and 1.0 interchangeably.
        self.assertEqual(published, index(*modules))
        sync.read_history((reports / "removed.json").read_bytes(), {row["id"] for row in modules}, sync.utc_today())
        for name, expected in (("sources.json", expected_metadata), ("conflicts.json", conflicts),
                               ("invalid.json", invalid)):
            self.assertEqual((reports / name).read_bytes(), sync.json_bytes(expected), name)
        manifest_files = {
            path.name: path.read_bytes()
            for path in reports.glob("*.json") if path.name != sync.MANIFEST_NAME
        }
        self.assertEqual(
            (reports / sync.MANIFEST_NAME).read_bytes(),
            sync.publication_manifest_bytes(published, manifest_files),
        )

    def test_checked_in_snapshots_reproduce_published_index(self):
        self.verify_snapshots(ROOT)

    def test_snapshot_verification_rejects_type_coercion_and_report_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reports = root / "sync-report"
            shutil.copytree(ROOT / "sync-report", reports)
            output = root / "index.json"
            original = (ROOT / "index.json").read_bytes()
            for key, value in (("api", True), ("api", 1.0), ("adult", 0)):
                document = json.loads(original)
                document["modules"][0][key] = value
                output.write_bytes(sync.json_bytes(document))
                with self.subTest(field=key, value=value), self.assertRaisesRegex(AssertionError, "invalid " + key):
                    self.verify_snapshots(root)
            output.write_bytes(original)
            for name in sync.REPORT_NAMES:
                path = reports / name
                data = path.read_bytes()
                path.write_bytes(data + b" ")
                with self.subTest(report=name), self.assertRaises((AssertionError, ValueError)):
                    self.verify_snapshots(root)
                path.write_bytes(data)


class FetchTests(unittest.TestCase):
    @staticmethod
    def response(body, declared):
        sock = Mock()
        header = f"HTTP/1.1 200 OK\r\nContent-Length: {declared}\r\n\r\n".encode()
        sock.makefile.return_value = io.BytesIO(header + body)
        response = HTTPResponse(sock)
        response.begin()
        return response

    def test_short_response_retries_even_when_json_parses(self):
        raw = index(entry())
        for body in (raw[:10], raw.rstrip()):
            with self.subTest(length=len(body)), patch.object(sync.time, "sleep"), patch.object(
                sync, "urlopen", side_effect=[self.response(body, len(raw)), self.response(raw, len(raw))]
            ) as request:
                self.assertEqual(sync.fetch(sync.SOURCES[0][1][0]), raw)
                self.assertEqual(request.call_count, 2)

    def test_short_reads_exhaust_retries_before_fallback(self):
        name, urls = sync.SOURCES[0]
        raw = index(entry())
        responses = [self.response(raw[:10], len(raw)) for _ in range(sync.MAX_FETCH_ATTEMPTS)]
        responses.append(self.response(raw, len(raw)))
        errors = io.StringIO()
        with patch.object(sync, "urlopen", side_effect=responses) as request, patch.object(sync.time, "sleep"), \
                redirect_stdout(io.StringIO()), redirect_stderr(errors):
            doc, _ = sync.load_source(name, urls)
        self.assertEqual(request.call_count, sync.MAX_FETCH_ATTEMPTS + 1)
        self.assertEqual(doc["url"], urls[1])
        self.assertIn("IncompleteRead", errors.getvalue())

    def test_complete_invalid_response_does_not_retry(self):
        with patch.object(sync, "urlopen", return_value=self.response(b"bad", 3)) as request:
            with self.assertRaises(ValueError):
                sync.load_source(*sync.SOURCES[0])
            self.assertEqual(request.call_count, 1)

    def test_transport_error_is_logged_before_fallback(self):
        stderr = io.StringIO()
        with patch.object(sync, "fetch", side_effect=[TimeoutError("timeout"), index(entry())]), \
                redirect_stderr(stderr), redirect_stdout(io.StringIO()):
            doc, _ = sync.load_source("demo", ["primary", "mirror"])
        self.assertIn("primary: timeout", stderr.getvalue())
        self.assertEqual(doc["url"], "mirror")

    def test_bad_content_never_uses_mirror(self):
        duplicate = index(entry()).replace(b'"format":', b'"format":999,"format":')
        for raw in [b"bad json", b"{}", index(), duplicate]:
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

    def refresh_manifest(self):
        reports = self.root / "reports"
        files = {
            path.name: path.read_bytes()
            for path in reports.glob("*.json") if path.name != sync.MANIFEST_NAME
        }
        (reports / sync.MANIFEST_NAME).write_bytes(
            sync.publication_manifest_bytes((self.root / "index.json").read_bytes(), files)
        )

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
        duplicate = index(*self.original).replace(b'"adult":', b'"adult":0,"adult":', 1)
        for broken in [index(), index({}), b'{"format":999,"modules":[{}]}', b"invalid", duplicate]:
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

    def remove_one(self):
        self.inputs[2] = index(*self.original[1:])
        self.run_sync(0)
        self.before = self.files()
        path = self.root / "reports" / "removed.json"
        row, = sync.strict_json(path.read_bytes())
        self.assertEqual(row["module"]["id"], "m0")
        self.assertEqual(row["source"], "zhao-zg")
        self.assertEqual(row["removed_on"], sync.utc_today().isoformat())
        return path

    def test_returning_id_requires_review_for_source_repo_downgrade_or_digest(self):
        path = self.remove_one()
        self.run_sync(0)
        self.assertEqual(self.files(), self.before)
        self.inputs[1] = index(entry("second"), entry("m0"))
        self.assertIn("source changed", self.run_sync(2))
        self.inputs[1] = index(entry("second"))
        for changes, reason in (({"repo": "other/repo"}, "source changed"), ({"version": "0.9"}, "downgrade"),
                                ({"version": "v1", "sha256": {**self.original[0]["sha256"], "main.js": "d" * 64}},
                                 "digest changed")):
            self.inputs[2] = index(entry("m0", **changes), *self.original[1:])
            logs = self.run_sync(2)
            self.assertIn("Returning IDs: m0", logs)
            self.assertIn(reason, logs)
        code = re.findall(r"manual approval: ([0-9a-f]{64})", logs)[0]
        self.run_sync(0, code)
        self.assertEqual(path.read_bytes(), b"[]\n")

    def test_return_without_risk_clears_history(self):
        path = self.remove_one()
        self.inputs[2] = index(*self.original)
        self.assertIn("Returning IDs: m0", self.run_sync(0))
        self.assertEqual(path.read_bytes(), b"[]\n")

    def test_removal_history_expiry_boundary(self):
        start = date(2026, 1, 31)
        with patch.object(sync, "utc_today", return_value=start):
            path = self.remove_one()
        self.inputs[2] = index(entry("m0", version="0.9"), *self.original[1:])
        with patch.object(sync, "utc_today", return_value=start + timedelta(days=29)):
            self.assertIn("downgrade", self.run_sync(2))
        with patch.object(sync, "utc_today", return_value=start + timedelta(days=30)):
            self.assertNotIn("Returning IDs", self.run_sync(0))
            self.assertEqual(path.read_bytes(), b"[]\n")

    def test_invalid_history_stops_before_publication(self):
        path = self.remove_one()
        row, = sync.strict_json(path.read_bytes())
        for broken in ([row, row], [{**row, "source": "unknown"}], [{**row, "removed_on": "bad"}],
                       [{**row, "module": {**row["module"], "id": "m1"}}], {}, [None]):
            path.write_bytes(sync.json_bytes(broken))
            self.before = self.files()
            self.assertNotIn("manual approval", self.run_sync(2))
        path.unlink()
        self.before = self.files()
        self.assertIn("incomplete published baseline", self.run_sync(2))

    def test_approval_binds_removal_history(self):
        path = self.remove_one()
        self.inputs[2] = index(entry("m0", version="0.9"), *self.original[1:])
        code = re.findall(r"manual approval: ([0-9a-f]{64})", self.run_sync(2))[0]
        row, = sync.strict_json(path.read_bytes())
        row["module"]["name"] = "updated baseline"
        path.write_bytes(sync.json_bytes([row]))
        self.refresh_manifest()
        self.before = self.files()
        self.assertIn("publication blocked", self.run_sync(2, code))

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
        (self.root / "reports" / "sources.json").unlink()
        self.inputs[2] = index(self.original[0])
        self.before = self.files()
        self.assertIn("missing published baseline", self.run_sync(2))

    def assert_blocked_before_fetch(self, root, message, actions="false"):
        before = self.files()
        with patch.dict(os.environ, GITHUB_ACTIONS=actions), patch.object(sync, "fetch", side_effect=self.inputs) as fetch, \
                patch.object(sync, "publish") as publish, self.assertRaisesRegex(ValueError, message):
            sync.sync(root / "index.json", root / "reports", "")
        fetch.assert_not_called()
        publish.assert_not_called()
        self.assertEqual(self.files(), before)

    def test_unknown_files_and_subdirectories_prevent_bootstrap(self):
        for name in ("retired-source.index.json", "notes.txt", ".hidden", "old-reports"):
            with self.subTest(name=name):
                root = self.root / name
                reports = root / "reports"
                reports.mkdir(parents=True)
                leftover = reports / name
                if name == "old-reports":
                    leftover.mkdir()
                else:
                    leftover.write_bytes(b"previous data")
                self.assert_blocked_before_fetch(root, "missing published baseline")
                self.assertTrue(leftover.exists())

    def test_only_local_sync_can_initialize_an_absent_or_empty_directory(self):
        for state in ("absent", "empty"):
            with self.subTest(state=state):
                root = self.root / state
                reports = root / "reports"
                if state == "empty":
                    reports.mkdir(parents=True)
                self.assert_blocked_before_fetch(root, "missing published baseline", actions="true")
                self.assertEqual(reports.exists(), state == "empty")
                with patch.dict(os.environ, GITHUB_ACTIONS="false"), patch.object(sync, "fetch", side_effect=self.inputs), \
                        redirect_stdout(io.StringIO()):
                    sync.sync(root / "index.json", reports, "")
                for path, data in self.before.items():
                    self.assertEqual((root / path).read_bytes(), data)

    def test_missing_snapshot_cannot_be_silently_replaced(self):
        (self.root / "reports" / "zhao-zg.index.json").unlink()
        self.before = self.files()
        self.assert_blocked_before_fetch(self.root, "incomplete published baseline")

    def test_missing_publication_manifest_cannot_be_silently_replaced(self):
        (self.root / "reports" / sync.MANIFEST_NAME).unlink()
        self.before = self.files()
        self.assert_blocked_before_fetch(self.root, "incomplete published baseline")

    def test_mixed_index_and_snapshots_are_rejected_before_fetch(self):
        (self.root / "index.json").write_bytes(index(*self.original[1:]))
        self.refresh_manifest()
        self.before = self.files()
        self.assert_blocked_before_fetch(self.root, "published index does not match source snapshots")

    def test_malformed_source_metadata_is_rejected_cleanly(self):
        path = self.root / "reports" / "sources.json"
        path.write_bytes(sync.json_bytes([None]))
        self.refresh_manifest()
        self.before = self.files()
        logs = self.run_sync(2)
        self.assertIn("invalid source metadata", logs)

    def test_manifest_binds_removal_history(self):
        path = self.remove_one()
        path.write_bytes(sync.json_bytes([]))
        self.before = self.files()
        self.assert_blocked_before_fetch(self.root, "publication manifest mismatch")

    def test_output_path_cannot_overlap_report_directory(self):
        output = self.root / "reports" / "removed.json"
        with patch.object(sync, "fetch") as fetch, redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(sync.main(["--output", str(output), "--report-dir", str(self.root / "reports")]), 2)
        fetch.assert_not_called()
        self.assertIn("outside --report-dir", errors.getvalue())

    def test_concurrent_sync_is_rejected_before_fetch(self):
        output = self.root / "index.json"
        reports = self.root / "reports"
        for competing in ((output, self.root / "other-reports"), (self.root / "other-index.json", reports)):
            with self.subTest(competing=competing), sync.publication_lock(output, reports):
                with self.assertRaisesRegex(ValueError, "resource is already locked"):
                    with sync.publication_lock(*competing):
                        pass

    def test_lock_setup_error_keeps_original_os_error(self):
        with patch.object(sync, "acquire_file_lock", side_effect=OSError(errno.ENOSPC, "lock filesystem full")):
            with self.assertRaisesRegex(OSError, "lock filesystem full"):
                with sync.file_lock(sync.lock_path(self.root / "lock-error")):
                    pass

    def test_second_process_cannot_sync_while_publication_lock_is_held(self):
        child = (
            "from scripts import merge_indexes as sync; import sys; "
            "raise SystemExit(sync.main(sys.argv[1:]))"
        )
        with sync.publication_lock(self.root / "index.json", self.root / "reports"):
            result = subprocess.run(
                [sys.executable, "-B", "-c", child, *self.args],
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("resource is already locked", result.stderr)

    def test_removal_date_is_taken_after_fetch_completes(self):
        self.inputs[2] = index(*self.original[1:])
        days = iter((date(2026, 1, 1), date(2026, 1, 2)))
        with patch.object(sync, "utc_today", side_effect=lambda: next(days)):
            self.run_sync(0)
        row, = sync.strict_json((self.root / "reports" / "removed.json").read_bytes())
        self.assertEqual(row["removed_on"], "2026-01-02")

    def test_review_log_includes_before_and_after_details(self):
        self.inputs[2] = index(entry("m0", version="0.9"), *self.original[1:])
        logs = self.run_sync(2)
        self.assertIn("Review detail: m0 before", logs)
        self.assertIn("Review detail: m0 after", logs)

    def test_unreadable_report_directory_stops_before_fetch(self):
        for error in (PermissionError("denied"), FileNotFoundError("listing failed")):
            with self.subTest(error=error), patch.object(Path, "iterdir", side_effect=error), \
                    patch.object(sync, "fetch") as fetch, patch.object(sync, "publish") as publish, \
                    self.assertRaises(type(error)):
                sync.sync(self.root / "index.json", self.root / "reports", "")
            fetch.assert_not_called()
            publish.assert_not_called()
            self.assertEqual(self.files(), self.before)

    def test_baseline_stat_error_is_not_treated_as_absence(self):
        output, reports = self.root / "index.json", self.root / "reports"
        lstat = Path.lstat
        for target in (output, reports):
            def unavailable(path):
                if path == target:
                    raise OSError("device unavailable")
                return lstat(path)

            with self.subTest(path=target), patch.object(Path, "lstat", unavailable), \
                    patch.object(sync, "fetch") as fetch, self.assertRaisesRegex(OSError, "device unavailable"):
                sync.sync(output, reports, "")
            fetch.assert_not_called()
            self.assertEqual(self.files(), self.before)

    def test_initialization_rechecks_for_files_created_during_fetch(self):
        root = self.root / "fresh"
        reports = root / "reports"
        reports.mkdir(parents=True)
        leftover = reports / "retired.index.json"
        inputs = iter(self.inputs)

        def fetch(url):
            leftover.write_bytes(b"existing")
            return next(inputs)

        with patch.dict(os.environ, GITHUB_ACTIONS="false"), patch.object(sync, "fetch", fetch), \
                redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, "appeared during initialization"):
            sync.sync(root / "index.json", reports, "")
        self.assertEqual(self.files(), {**self.before, leftover.relative_to(self.root): b"existing"})

    def test_first_publication_failure_restores_empty_directory(self):
        root = self.root / "fresh"
        reports = root / "reports"
        output = root / "index.json"
        replace = Path.replace

        def fail_index(path, dest):
            if dest == output:
                raise PermissionError("index locked")
            return replace(path, dest)

        with patch.dict(os.environ, GITHUB_ACTIONS="false"), patch.object(Path, "replace", fail_index), \
                patch.object(sync, "fetch", side_effect=self.inputs), redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(PermissionError, "index locked"):
            sync.sync(output, reports, "")
        self.assertFalse(output.exists())
        self.assertEqual(list(reports.iterdir()), [])

    def test_missing_expected_backup_retains_recovery_and_reports_failure(self):
        reports = self.root / "reports"
        replace = Path.replace

        def lose_backup(path, dest):
            if dest == self.root / "index.json":
                recovery, = reports.glob(sync.RECOVERY_PREFIX + "*")
                (recovery / "removed.json").unlink()
                raise PermissionError("index locked")
            return replace(path, dest)

        with patch.object(Path, "replace", lose_backup):
            logs = self.run_sync(2)
        recovery, = reports.glob(sync.RECOVERY_PREFIX + "*")
        for message in ("index locked", "Rollback failed", "removed.json", str(recovery)):
            self.assertIn(message, logs)
        self.assert_blocked_before_fetch(self.root, "resolve incomplete publication")

    def test_failed_rollback_keeps_backup_and_restores_other_reports(self):
        self.inputs[2] = index(*self.original, entry("new"), {})
        reports = self.root / "reports"
        replace = Path.replace

        def fail_twice(path, dest):
            if dest == self.root / "index.json":
                raise PermissionError("index locked")
            if path.parent.name.startswith(sync.RECOVERY_PREFIX) and dest.name == "invalid.json":
                raise PermissionError("report locked")
            return replace(path, dest)

        with patch.object(Path, "replace", fail_twice), patch.object(sync, "fetch", side_effect=self.inputs), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(sync.main(self.args), 2)
        recovery, = reports.glob(f"{sync.RECOVERY_PREFIX}*")
        for message in ("index locked", "report locked", str(recovery)):
            self.assertIn(message, errors.getvalue())
        for path, expected in self.before.items():
            actual = recovery / path.name if path.name == "invalid.json" else self.root / path
            self.assertEqual(actual.read_bytes(), expected)
        self.before = self.files()
        self.assertIn("resolve incomplete publication", self.run_sync(2))

    def check_interrupted_publish(self, exception, during_rollback=False):
        self.inputs[0] = index(entry("official", version="2"))
        reports = self.root / "reports"
        replace = Path.replace

        def interrupt(path, dest):
            if dest == self.root / "index.json":
                if during_rollback:
                    raise PermissionError("index locked")
                raise exception
            if path.parent.name.startswith(sync.RECOVERY_PREFIX) and dest.name == "invalid.json":
                raise exception
            return replace(path, dest)

        with patch.object(Path, "replace", interrupt), self.assertRaises(type(exception)) as caught:
            self.run_sync(0)
        self.assertIs(caught.exception, exception)
        recovery, = reports.glob(f"{sync.RECOVERY_PREFIX}*")
        snapshot = "guoapp-official.index.json"
        self.assertEqual((reports / snapshot).read_bytes(), self.inputs[0])
        self.assertEqual((recovery / snapshot).read_bytes(), self.before[Path("reports") / snapshot])
        self.assertEqual((self.root / "index.json").read_bytes(), self.before[Path("index.json")])
        self.assert_blocked_before_fetch(self.root, "resolve incomplete publication")

    def test_keyboard_interrupt_keeps_backup_and_blocks_retry(self):
        self.check_interrupted_publish(KeyboardInterrupt())

    def test_unexpected_exception_keeps_backup_and_blocks_retry(self):
        self.check_interrupted_publish(RuntimeError("unexpected error"))

    def test_interruption_during_rollback_keeps_remaining_backups(self):
        self.check_interrupted_publish(KeyboardInterrupt(), during_rollback=True)

    @staticmethod
    def fail_cleanup(prefix):
        remove = shutil.rmtree

        def fail_selected(directory, *args, **kwargs):
            if Path(directory).name.startswith(prefix):
                raise PermissionError("directory locked")
            return remove(directory, *args, **kwargs)

        return patch.object(shutil, "rmtree", fail_selected)

    def test_cleanup_failure_warns_after_successful_publication(self):
        self.inputs[0] = index(entry("official", version="2"))
        with self.fail_cleanup(sync.RECOVERY_PREFIX):
            logs = self.run_sync(0)
        recovery, = (self.root / "reports").glob(f"{sync.RECOVERY_PREFIX}*")
        for message in ("Warning: publication complete", "directory locked", str(recovery)):
            self.assertIn(message, logs)
        self.assertNotIn("Sync failed", logs)
        self.assertNotEqual((self.root / "index.json").read_bytes(), self.before[Path("index.json")])
        self.assert_blocked_before_fetch(self.root, "resolve incomplete publication")

    def test_cleanup_failure_does_not_mask_original_write_error(self):
        self.inputs[0] = index(entry("official", version="2"))
        replace = Path.replace

        def fail_index(path, dest):
            if dest == self.root / "index.json":
                raise PermissionError("index locked")
            return replace(path, dest)

        with self.fail_cleanup(sync.RECOVERY_PREFIX), patch.object(Path, "replace", fail_index):
            logs = self.run_sync(2)
        self.assertIn("Warning: rollback complete", logs)
        self.assertIn("directory locked", logs)
        self.assertIn("Sync failed: index locked", logs)
        self.assert_blocked_before_fetch(self.root, "resolve incomplete publication")

    def test_staging_cleanup_failure_preserves_success(self):
        self.inputs[0] = index(entry("official", version="2"))
        with self.fail_cleanup(sync.STAGING_PREFIX):
            logs = self.run_sync(0)
        self.assertEqual(logs.count("Warning: staging cleanup failed"), 2)
        for parent in (self.root, self.root / "reports"):
            stage, = parent.glob(sync.STAGING_PREFIX + "*")
            self.assertIn(str(stage), logs)
        self.assertNotEqual((self.root / "index.json").read_bytes(), self.before[Path("index.json")])
        self.run_sync(0)

    def test_staging_cleanup_failure_preserves_rollback_error(self):
        self.inputs[0] = index(entry("official", version="2"))
        replace = Path.replace

        def fail_index(path, dest):
            if dest == self.root / "index.json":
                raise PermissionError("index locked")
            return replace(path, dest)

        errors = io.StringIO()
        with self.fail_cleanup(sync.STAGING_PREFIX), patch.object(Path, "replace", fail_index), \
                patch.object(sync, "fetch", side_effect=self.inputs), redirect_stdout(io.StringIO()), redirect_stderr(errors):
            self.assertEqual(sync.main(self.args), 2)
        self.assertEqual(errors.getvalue().count("Warning: staging cleanup failed"), 2)
        self.assertIn("Sync failed: index locked", errors.getvalue())
        for path, data in self.before.items():
            self.assertEqual((self.root / path).read_bytes(), data)

    def test_staging_cleanup_failure_preserves_interrupt_and_backups(self):
        with self.fail_cleanup(sync.STAGING_PREFIX):
            self.check_interrupted_publish(KeyboardInterrupt())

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
        self.refresh_manifest()
        self.before = self.files()
        logs = self.run_sync(2)
        self.assertTrue("inconsistent winner" in logs or "conflict report does not match" in logs)


if __name__ == "__main__":
    unittest.main()
