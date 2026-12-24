#!/usr/bin/env python3
"""Merge module indexes with deterministic conflict handling."""
import argparse
import base64
import errno
import hashlib
import json
import os
import re
import shutil
import sys
import time
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timezone
from http.client import HTTPException, IncompleteRead
from pathlib import Path
from tempfile import gettempdir, mkdtemp
from urllib.error import HTTPError
from urllib.request import Request, urlopen

SOURCES = [
    ("guoapp-official", [
        "https://raw.githubusercontent.com/guoapp-modules/index/main/index.json",
        "https://cdn.jsdelivr.net/gh/guoapp-modules/index@main/index.json",
        "https://api.github.com/repos/guoapp-modules/index/contents/index.json?ref=main",
    ]),
    ("jqk4388-private", [
        "https://raw.githubusercontent.com/jqk4388/guoapp-modules-private/main/index.json",
        "https://cdn.jsdelivr.net/gh/jqk4388/guoapp-modules-private@main/index.json",
        "https://api.github.com/repos/jqk4388/guoapp-modules-private/contents/index.json?ref=main",
    ]),
    ("zhao-zg", [
        "https://raw.githubusercontent.com/zhao-zg/index/main/index.json",
        "https://cdn.jsdelivr.net/gh/zhao-zg/index@main/index.json",
        "https://api.github.com/repos/zhao-zg/index/contents/index.json?ref=main",
    ]),
]
FETCH_TIMEOUT_SECONDS = 30
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_FETCH_ATTEMPTS = 3
MAX_REMOVAL_PERCENT = 20
HEX64 = re.compile(r"^[0-9a-f]{64}$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+/-]*$")
VERSION = re.compile(r"v?[0-9]+(?:\.[0-9]+)*")
CANDIDATE_FIELDS = ("version", "api", "repo", "tag", "path", "sha256")
HISTORY_DAYS = 30
MANIFEST_NAME = "publication.json"
REPORT_NAMES = ("sources.json", "conflicts.json", "invalid.json", "removed.json", MANIFEST_NAME)
RECOVERY_PREFIX = ".sync-recovery-"
STAGING_PREFIX = ".sync-stage-"
LOCK_CONTENTION_ERRNOS = {errno.EACCES, errno.EAGAIN, errno.EDEADLK}


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def strict_json(raw):
    return json.loads(raw.decode("utf-8-sig"), parse_constant=reject_constant, object_pairs_hook=unique_fields)


def parse_index(raw):
    document = strict_json(raw)
    if not isinstance(document, dict) or type(document.get("format")) is not int or document["format"] != 1:
        raise ValueError("expected index format 1")
    if not isinstance(document.get("modules"), list) or not document["modules"]:
        raise ValueError("expected a non-empty modules array")
    return document["modules"]


def reject_constant(value):
    raise ValueError(f"invalid JSON number {value}")


def selected_sources(modules, conflicts):
    if not isinstance(conflicts, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in conflicts
    ):
        raise ValueError("invalid conflict report")
    reports = {row["id"]: row for row in conflicts}
    winners = {}
    known = {name for name, _ in SOURCES}
    for item in modules:
        names = item.get("sources")
        if not isinstance(names, list) or not names or not all(isinstance(name, str) and name in known for name in names):
            raise ValueError("invalid source list in index")
        key = item["id"]
        report = reports.get(key)
        if not report and len(names) == 1:
            winners[key] = names[0]
            continue
        if not report or report.get("selected") not in names:
            raise ValueError(f"missing winner for {key} in conflict report")
        winner = report["selected"]
        candidates = report.get("candidates")
        if candidates is None:
            # Pre-migration reports stored a versions map on each pairwise comparison.
            versions = report.get("versions")
            consistent = isinstance(versions, dict) and versions.get(winner) == item["version"]
        elif isinstance(candidates, list) and all(isinstance(c, dict) for c in candidates):
            selected = [c for c in candidates if c.get("selected") is True]
            consistent = selected == [candidate_details(winner, item, True)]
        else:
            consistent = False
        if not consistent:
            raise ValueError(f"inconsistent winner for {key} in conflict report")
        winners[key] = winner
    return winners


def utc_today():
    return datetime.now(timezone.utc).date()


def history_bytes(history):
    return json_bytes([history[key] for key in sorted(history)])


def read_history(raw, active, today):
    rows = strict_json(raw)
    if not isinstance(rows, list):
        raise ValueError("invalid removal history")
    known = {name for name, _ in SOURCES}
    history = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"removed_on", "source", "module"}:
            raise ValueError("invalid removal record")
        item = row["module"]
        if not valid_entry(item)[0] or not isinstance(row["removed_on"], str):
            raise ValueError("invalid removed module or date")
        key = item["id"]
        names = item.get("sources")
        removed_on = date.fromisoformat(row["removed_on"])
        if (key in active or key in history or removed_on > today or removed_on.isoformat() != row["removed_on"]
                or not isinstance(names, list) or row["source"] not in names
                or any(not isinstance(name, str) or name not in known for name in names)):
            raise ValueError(f"inconsistent removal history for {key}")
        history[key] = row
    if raw != history_bytes(history):
        raise ValueError("noncanonical removal history")
    return history


def review_changes(old, old_winners, new, new_winners, invalid, history):
    findings = []
    # Compare sets, not totals. New additions must not hide mass removals.
    for source in [None, *(name for name, _ in SOURCES)]:
        before = {key for key, item in old.items() if source is None or source in item["sources"]}
        after = {key for key, item in new.items() if source is None or source in item["sources"]}
        removed = sorted(before - after)
        invalid_source = any(item["source"] == source for item in invalid)
        if removed and (invalid_source or len(removed) * 100 >= len(before) * MAX_REMOVAL_PERCENT):
            findings.append(f"{source or 'index'} removed {len(removed)}/{len(before)} IDs: {', '.join(removed)}")
    # Historical IDs are compared on return only. Never count them as fresh removals.
    for key in sorted(new.keys() & (old.keys() | history.keys())):
        if key in history:
            record = history[key]
            before, origin = record["module"], record["source"]
            label = f"{key} (returning after {record['removed_on']})"
        else:
            before, origin = old[key], old_winners[key]
            label = key
        after, winner = new[key], new_winners[key]
        if (origin, before["repo"]) != (winner, after["repo"]):
            findings.append(f"{label} source changed: {origin}/{before['repo']} -> {winner}/{after['repo']}")
        old_version, new_version = version_key(before["version"]), version_key(after["version"])
        if new_version < old_version:
            findings.append(f"{label} downgrade: {before['version']} -> {after['version']}")
        elif new_version == old_version:
            for filename in ("manifest.json", "main.js"):
                old_hash, new_hash = before["sha256"][filename], after["sha256"][filename]
                if old_hash != new_hash:
                    findings.append(f"{label} {after['version']} {filename} digest changed: {old_hash} -> {new_hash}")
    return findings


def review_details(old, old_winners, new, new_winners, history):
    details = []
    for key in sorted(new.keys() & (old.keys() | history.keys())):
        if key in history:
            record = history[key]
            before, origin = record["module"], record["source"]
        else:
            before, origin = old[key], old_winners[key]
        after, winner = new[key], new_winners[key]
        source_changed = (origin, before["repo"]) != (winner, after["repo"])
        downgraded = version_key(after["version"]) < version_key(before["version"])
        same_version_changed = version_key(after["version"]) == version_key(before["version"]) and any(
            before["sha256"][filename] != after["sha256"][filename]
            for filename in ("manifest.json", "main.js")
        )
        if source_changed or downgraded or same_version_changed:
            details.extend([
                f"{key} before source={origin} version={before['version']} repo={before['repo']} "
                f"tag={before['tag']} path={before.get('path', '') or '<root>'} "
                f"manifest={before['sha256']['manifest.json']} main={before['sha256']['main.js']}",
                f"{key} after source={winner} version={after['version']} repo={after['repo']} "
                f"tag={after['tag']} path={after.get('path', '') or '<root>'} "
                f"manifest={after['sha256']['manifest.json']} main={after['sha256']['main.js']}",
            ])
    return details


def approval_code(previous, documents, modules, findings, history):
    # Bind the decision to both the input snapshots and the proposed output.
    payload = [previous, history, [(doc["name"], doc["sha256"]) for doc in documents], modules, findings]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def path_present(path):
    # exists() can hide I/O errors and treats broken symlinks as missing.
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def validate_paths(output, report_dir):
    output_path = output.resolve()
    report_path = report_dir.resolve()
    if output_path == report_path or report_path in output_path.parents or output_path in report_path.parents:
        raise ValueError("--output must be outside --report-dir")


def lock_path(resource):
    normalized = os.path.normcase(str(resource.resolve()))
    identity = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
    return Path(gettempdir()) / f"guoapp-modules-index-{identity}.lock"


def acquire_file_lock(stream):
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def release_file_lock(stream):
    if os.name == "nt":
        import msvcrt
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


@contextmanager
def file_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"\x00")
            stream.flush()
        stream.seek(0)
        try:
            acquire_file_lock(stream)
        except ImportError as error:
            raise OSError("file locking support is unavailable") from error
        except OSError as error:
            if error.errno in LOCK_CONTENTION_ERRNOS:
                raise ValueError("resource is already locked by another sync") from error
            raise
        try:
            yield
        finally:
            try:
                release_file_lock(stream)
            except OSError:
                pass


@contextmanager
def publication_lock(output, report_dir):
    resources = sorted({output.resolve(), report_dir.resolve()}, key=str)
    with ExitStack() as stack:
        for resource in resources:
            stack.enter_context(file_lock(lock_path(resource)))
        yield


def validate_published_baseline(output, report_dir, today):
    report_names = [*REPORT_NAMES, *(f"{name}.index.json" for name, _ in SOURCES)]
    if not path_present(output) or not all((report_dir / name).is_file() for name in report_names):
        raise ValueError("incomplete published baseline")
    index_raw = output.read_bytes()
    report_raw = {name: (report_dir / name).read_bytes() for name in report_names}
    strict_json(report_raw[MANIFEST_NAME])
    if report_raw[MANIFEST_NAME] != publication_manifest_bytes(index_raw, {
        name: data for name, data in report_raw.items() if name != MANIFEST_NAME
    }):
        raise ValueError("publication manifest mismatch")
    previous = parse_index(index_raw)
    if any(not valid_entry(row)[0] for row in previous):
        raise ValueError("invalid published baseline")
    metadata = strict_json(report_raw["sources.json"])
    if (not isinstance(metadata, list) or len(metadata) != len(SOURCES)
            or any(not isinstance(row, dict) for row in metadata)
            or [row.get("name") for row in metadata] != [name for name, _ in SOURCES]):
        raise ValueError("invalid source metadata")
    documents = []
    expected_metadata = []
    for source, (name, urls) in zip(metadata, SOURCES):
        if not isinstance(source, dict) or source.get("name") != name or source.get("url") not in urls:
            raise ValueError(f"invalid metadata for {name}")
        raw = report_raw[f"{name}.index.json"]
        digest = hashlib.sha256(raw).hexdigest()
        if source.get("sha256") != digest:
            raise ValueError(f"snapshot digest mismatch for {name}")
        modules = parse_index(raw)
        documents.append({**source, "modules": modules})
        expected_metadata.append({"name": name, "url": source["url"], "sha256": digest})
    if report_raw["sources.json"] != json_bytes(expected_metadata):
        raise ValueError("source metadata drift")
    conflicts = strict_json(report_raw["conflicts.json"])
    invalid = strict_json(report_raw["invalid.json"])
    computed, expected_conflicts, expected_invalid = merge(documents)
    if index_raw != json_bytes({"format": 1, "modules": computed}):
        raise ValueError("published index does not match source snapshots")
    if report_raw["conflicts.json"] != json_bytes(expected_conflicts):
        raise ValueError("conflict report does not match source snapshots")
    if report_raw["invalid.json"] != json_bytes(expected_invalid):
        raise ValueError("invalid report does not match source snapshots")
    selected_sources(previous, conflicts)
    history = read_history(report_raw["removed.json"], {item["id"] for item in previous}, today)
    return previous, conflicts, history


def read_response(response):
    # A bounded HTTPResponse.read() can return early without raising IncompleteRead.
    length = getattr(response, "headers", {}).get("Content-Length")
    expected = None
    if length is not None and not getattr(response, "chunked", False):
        expected = int(length)
        if expected < 0:
            raise ValueError("invalid Content-Length")
        if expected > MAX_RESPONSE_BYTES:
            raise ValueError("response exceeds size limit")
    data = response.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise ValueError("response exceeds size limit")
    if expected is not None and len(data) < expected:
        raise IncompleteRead(data, expected - len(data))
    return data


def fetch(url):
    headers = {"User-Agent": "guoapp-modules-merged/1.0"}
    api = url.startswith("https://api.github.com/repos/")
    if api and os.environ.get("GH_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GH_TOKEN']}"
    request = Request(url, headers=headers)
    for attempt in range(MAX_FETCH_ATTEMPTS):
        try:
            with urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
                data = read_response(response)
            break
        except (OSError, HTTPException) as exc:
            if isinstance(exc, HTTPError) and exc.code < 500 and exc.code not in (408, 429):
                raise ValueError(f"HTTP {exc.code} from {url}") from exc
            if attempt + 1 == MAX_FETCH_ATTEMPTS:
                raise
            time.sleep(2 ** attempt)
    else:
        raise ValueError("no fetch attempts configured")
    if api:
        envelope = strict_json(data)
        if not isinstance(envelope, dict) or not isinstance(envelope.get("content"), str):
            raise ValueError("invalid GitHub contents response")
        data = base64.b64decode("".join(envelope["content"].split()), validate=True)
    return data


def version_key(value):
    if not isinstance(value, str) or len(value) > 128 or not VERSION.fullmatch(value):
        raise ValueError("invalid version")
    parts = [int(part) for part in value.removeprefix("v").split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def valid_path(value):
    return (isinstance(value, str) and SAFE.fullmatch(value) is not None
            and all(part not in ("", ".", "..") for part in value.split("/")))


def valid_entry(entry):
    if not isinstance(entry, dict):
        return False, "entry is not an object"
    for field in ("id", "name", "version", "repo", "tag"):
        if not isinstance(entry.get(field), str) or not entry[field].strip():
            return False, f"invalid {field}"
    for field in ("description", "kind", "category"):
        if field in entry and not isinstance(entry[field], str):
            return False, f"invalid {field}"
    requirements = entry.get("requirements", [])
    if not isinstance(requirements, list) or not all(isinstance(x, str) for x in requirements):
        return False, "invalid requirements"
    try:
        version_key(entry["version"])
    except ValueError:
        return False, "invalid version"
    if type(entry.get("api")) is not int or entry["api"] < 0:
        return False, "invalid api"
    if type(entry.get("adult")) is not bool:
        return False, "invalid adult"
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", entry["id"]):
        return False, "invalid id"
    if not REPO.fullmatch(entry["repo"]) or any(part in (".", "..") for part in entry["repo"].split("/")):
        return False, "invalid repo"
    path = entry.get("path", "")
    if not valid_path(entry["tag"]) or (path != "" and not valid_path(path)):
        return False, "unsafe tag or path"
    hashes = entry.get("sha256")
    for filename in ("manifest.json", "main.js"):
        digest = hashes.get(filename) if isinstance(hashes, dict) else None
        if not isinstance(digest, str) or not HEX64.fullmatch(digest):
            return False, f"invalid sha256 for {filename}"
    return True, ""


def load_source(name, urls):
    for index, url in enumerate(urls):
        try:
            raw = fetch(url)
            # Content errors from a reachable source must not fall through to a stale mirror.
            modules = parse_index(raw)
        except (OSError, HTTPException) as exc:
            print(f"{name} fetch failed: {url}: {exc}", file=sys.stderr)
            continue
        except ValueError as exc:
            raise ValueError(f"{name} {url}: {exc}") from exc
        print(f"{name} fetched {len(modules)} entries from {url} (fallbacks={index})")
        return {"name": name, "url": url, "sha256": hashlib.sha256(raw).hexdigest(), "modules": modules}, raw
    raise ValueError(f"{name} unavailable after trying all endpoints")


def candidate_details(name, row, selected):
    return {"source": name, "selected": selected, **{k: row[k] for k in CANDIDATE_FIELDS if k in row}}


def different_hashes(candidates):
    seen = {}
    for _, row in candidates:
        version = version_key(row["version"])
        hashes = (row["sha256"]["main.js"], row["sha256"]["manifest.json"])
        if seen.setdefault(version, hashes) != hashes:
            return True
    return False


def merge(source_docs):
    groups = defaultdict(list)
    invalid = []
    for source in source_docs:
        name = source["name"]
        count = 0
        for entry in source["modules"]:
            valid, reason = valid_entry(entry)
            if not valid:
                invalid.append({"source": name, "reason": reason, "entry": entry})
                continue
            count += 1
            groups[entry["id"]].append((name, entry))
        if not count:
            raise ValueError(f"{name} has no valid modules")

    modules, conflicts = [], []
    for key, candidates in sorted(groups.items()):
        # Stable sorting retains source priority, then original order within a source.
        candidates.sort(key=lambda pair: (version_key(pair[1]["version"]), pair[1]["api"]), reverse=True)
        winner, item = candidates[0]
        sources = sorted({name for name, _ in candidates})
        modules.append({**item, "sources": sources})
        if len(candidates) > 1:
            runner, other = candidates[1]
            if version_key(item["version"]) != version_key(other["version"]):
                reason = "higher_version"
            elif item["api"] != other["api"]:
                reason = "higher_api"
            else:
                reason = "source_priority" if winner != runner else "first_in_source"
            conflicts.append({
                "id": key, "selected": winner, "reason": reason, "sources": sources,
                "same_version_different_hash": different_hashes(candidates),
                "candidates": [
                    candidate_details(name, row, i == 0)
                    for i, (name, row) in enumerate(candidates)
                ],
            })
    return modules, conflicts, invalid


def publication_manifest_bytes(index, files):
    manifest = {
        "format": 1,
        "index_sha256": hashlib.sha256(index).hexdigest(),
        "files": {name: hashlib.sha256(files[name]).hexdigest() for name in sorted(files)},
    }
    return json_bytes(manifest)


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def cleanup_directory(directory, status):
    try:
        shutil.rmtree(directory)
    except OSError as error:
        print(f"Warning: {status}. Could not clean up {directory}: {error}. "
              "Verify the files before removing this directory.", file=sys.stderr)


@contextmanager
def staging_directory(parent):
    directory = Path(mkdtemp(prefix=STAGING_PREFIX, dir=parent))
    try:
        yield directory
    finally:
        # A cleanup error must never replace the publication result or an interruption.
        cleanup_directory(directory, "staging cleanup failed")


def path_present(path):
    # exists() can hide I/O errors and treats broken symlinks as missing.
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def publish(output, report_dir, modules, conflicts, invalid, documents, snapshots, history, *, initializing):
    metadata = [{k: v for k, v in doc.items() if k != "modules"} for doc in documents]
    files = {
        **snapshots,
        "sources.json": json_bytes(metadata),
        "conflicts.json": json_bytes(conflicts),
        "invalid.json": json_bytes(invalid),
        "removed.json": history_bytes(history),
    }
    index = json_bytes({"format": 1, "modules": modules})
    files[MANIFEST_NAME] = publication_manifest_bytes(index, files)
    report_dir.mkdir(parents=True, exist_ok=True)
    if initializing and (path_present(output) or any(report_dir.iterdir())):
        raise ValueError("output or reports appeared during initialization")
    output.parent.mkdir(parents=True, exist_ok=True)
    # Finish all validation and staging before replacing files. Publish the index last.
    with staging_directory(report_dir) as reports, staging_directory(output.parent) as target:
        pending = target / output.name
        pending.write_bytes(index)
        for name, data in files.items():
            (reports / name).write_bytes(data)
        # Keep the previous reports until the matching index has been installed.
        # Keep recovery files outside both automatically cleaned staging directories.
        backups = Path(mkdtemp(prefix=RECOVERY_PREFIX, dir=report_dir))
        replaced = []
        # Only a completed publication or rollback makes it safe to discard backups.
        try:
            for name in files:
                destination = report_dir / name
                if not initializing:
                    (backups / name).write_bytes(destination.read_bytes())
                (reports / name).replace(destination)
                replaced.append(destination)
            pending.replace(output)
        except OSError as cause:
            recovery_errors = []
            for destination in reversed(replaced):
                try:
                    if initializing:
                        destination.unlink(missing_ok=True)
                    else:
                        # A missing or inaccessible backup is a rollback failure.
                        (backups / destination.name).replace(destination)
                except OSError as error:
                    recovery_errors.append(f"{destination}: {error}")
            if recovery_errors:
                raise OSError(f"{cause}. Rollback failed for {', '.join(recovery_errors)}. "
                              f"Recovery directory retained: {backups}") from cause
            cleanup_directory(backups, "rollback complete")
            raise
        else:
            cleanup_directory(backups, "publication complete")


def _sync(output, report_dir, approval):
    previous, previous_conflicts = [], []
    # glob() can suppress errors when listing the directory. Fail closed instead.
    entries = list(report_dir.iterdir()) if path_present(report_dir) else []
    recovery = next((path for path in entries if path.name.startswith(RECOVERY_PREFIX)), None)
    if recovery is not None:
        raise ValueError(f"resolve incomplete publication or cleanup before syncing: {recovery}")
    initializing = not path_present(output)
    if initializing:
        if os.environ.get("GITHUB_ACTIONS") == "true" or entries:
            raise ValueError("missing published baseline")
    else:
        previous, previous_conflicts, history = validate_published_baseline(output, report_dir, utc_today())

    old = {item["id"]: item for item in previous}
    if len(old) != len(previous):
        raise ValueError("duplicate ID in published baseline")
    old_winners = selected_sources(previous, previous_conflicts)
    if not previous:
        history = {}
    documents, snapshots = [], {}
    for name, urls in SOURCES:
        document, raw = load_source(name, urls)
        documents.append(document)
        snapshots[f"{name}.index.json"] = raw
    modules, conflicts, invalid = merge(documents)
    today = utc_today()
    history = {key: row for key, row in history.items()
               if (today - date.fromisoformat(row["removed_on"])).days < HISTORY_DAYS}
    comparisons = sum(len(c["candidates"]) - 1 for c in conflicts)
    new = {item["id"]: item for item in modules}
    new_winners = selected_sources(modules, conflicts)
    removed = sorted(old.keys() - new.keys())
    print(f"merged={len(modules)} conflicts={len(conflicts)} comparisons={comparisons} "
          f"invalid={len(invalid)} added={len(new.keys() - old.keys())} removed={len(removed)}")
    if removed:
        print("Removed IDs: " + ", ".join(removed))
    differences = [c["id"] for c in conflicts if c["same_version_different_hash"]]
    if differences:
        print("Same version, different candidate hashes: " + ", ".join(differences))
    returning = sorted(new.keys() & history.keys())
    if returning:
        print("Returning IDs: " + ", ".join(returning))
    findings = review_changes(old, old_winners, new, new_winners, invalid, history)
    if findings:
        for finding in findings:
            print(f"Review: {finding}")
        for detail in review_details(old, old_winners, new, new_winners, history):
            print(f"Review detail: {detail}")
        code = approval_code(previous, documents, modules, findings, history)
        if approval != code:
            raise ValueError(f"publication blocked. Review changes before manual approval: {code}")
        print("Approved changes match the reviewed snapshots.")
    elif approval:
        raise ValueError("approval no longer matches a pending change")
    for key in returning:
        del history[key]
    for key in removed:
        history[key] = {"removed_on": today.isoformat(), "source": old_winners[key], "module": old[key]}
    print(f"Removal history: {len(history)} IDs retained ({HISTORY_DAYS} UTC days)")
    publish(output, report_dir, modules, conflicts, invalid, documents, snapshots, history, initializing=initializing)


def sync(output, report_dir, approval):
    validate_paths(output, report_dir)
    with publication_lock(output, report_dir):
        _sync(output, report_dir, approval)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("index.json"))
    parser.add_argument("--report-dir", type=Path, default=Path("sync-report"))
    parser.add_argument("--approve", default=os.environ.get("SYNC_APPROVAL", ""))
    args = parser.parse_args(argv)
    try:
        sync(args.output, args.report_dir, args.approve)
    except (ValueError, OSError) as exc:
        print(f"Sync failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
