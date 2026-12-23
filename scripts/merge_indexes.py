#!/usr/bin/env python3
"""Merge module indexes with deterministic conflict handling."""
import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
from collections import defaultdict
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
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


def parse_index(raw):
    document = json.loads(raw.decode("utf-8-sig"), parse_constant=reject_constant)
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


def review_changes(old, old_winners, new, new_winners, invalid):
    findings = []
    # Compare sets, not totals. New additions must not hide mass removals.
    for source in [None, *(name for name, _ in SOURCES)]:
        before = {key for key, item in old.items() if source is None or source in item["sources"]}
        after = {key for key, item in new.items() if source is None or source in item["sources"]}
        removed = sorted(before - after)
        invalid_source = any(item["source"] == source for item in invalid)
        if removed and (invalid_source or len(removed) * 100 >= len(before) * MAX_REMOVAL_PERCENT):
            findings.append(f"{source or 'index'} removed {len(removed)}/{len(before)} IDs: {', '.join(removed)}")
    for key in sorted(old.keys() & new.keys()):
        before, after = old[key], new[key]
        origin, winner = old_winners[key], new_winners[key]
        if (origin, before["repo"]) != (winner, after["repo"]):
            findings.append(f"{key} source changed: {origin}/{before['repo']} -> {winner}/{after['repo']}")
        old_version, new_version = version_key(before["version"]), version_key(after["version"])
        if new_version < old_version:
            findings.append(f"{key} downgrade: {before['version']} -> {after['version']}")
        elif new_version == old_version:
            for filename in ("manifest.json", "main.js"):
                old_hash, new_hash = before["sha256"][filename], after["sha256"][filename]
                if old_hash != new_hash:
                    findings.append(f"{key} {after['version']} {filename} digest changed: {old_hash} -> {new_hash}")
    return findings


def approval_code(previous, documents, modules, findings):
    # Bind the decision to both the input snapshots and the proposed output.
    payload = [previous, [(doc["name"], doc["sha256"]) for doc in documents], modules, findings]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def fetch(url):
    headers = {"User-Agent": "guoapp-modules-merged/1.0"}
    api = url.startswith("https://api.github.com/repos/")
    if api and os.environ.get("GH_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GH_TOKEN']}"
    request = Request(url, headers=headers)
    for attempt in range(MAX_FETCH_ATTEMPTS):
        try:
            with urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
                data = response.read(MAX_RESPONSE_BYTES + 1)
            break
        except (OSError, HTTPException) as exc:
            if isinstance(exc, HTTPError) and exc.code < 500 and exc.code not in (408, 429):
                raise ValueError(f"HTTP {exc.code} from {url}") from exc
            if attempt + 1 == MAX_FETCH_ATTEMPTS:
                raise
            time.sleep(2 ** attempt)
    if len(data) > MAX_RESPONSE_BYTES:
        raise ValueError("response exceeds size limit")
    if api:
        envelope = json.loads(data)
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


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def publish(output, report_dir, modules, conflicts, invalid, documents, snapshots):
    metadata = [{k: v for k, v in doc.items() if k != "modules"} for doc in documents]
    files = {
        **snapshots,
        "sources.json": json_bytes(metadata),
        "conflicts.json": json_bytes(conflicts),
        "invalid.json": json_bytes(invalid),
    }
    index = json_bytes({"format": 1, "modules": modules})
    report_dir.mkdir(parents=True, exist_ok=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    # Finish all validation and staging before replacing files. Publish the index last.
    with TemporaryDirectory(dir=report_dir) as reports, TemporaryDirectory(dir=output.parent) as target:
        pending = Path(target) / output.name
        pending.write_bytes(index)
        for name, data in files.items():
            (Path(reports) / name).write_bytes(data)
        # Keep the previous reports until the matching index has been installed.
        backups = Path(reports) / "previous"
        backups.mkdir()
        replaced = []
        try:
            for name in files:
                destination = report_dir / name
                if destination.exists():
                    (backups / name).write_bytes(destination.read_bytes())
                (Path(reports) / name).replace(destination)
                replaced.append(destination)
            pending.replace(output)
        except OSError:
            for destination in reversed(replaced):
                backup = backups / destination.name
                if backup.exists():
                    backup.replace(destination)
                else:
                    destination.unlink(missing_ok=True)
            raise


def sync(output, report_dir, approval):
    previous, previous_conflicts = [], []
    if output.exists():
        previous = parse_index(output.read_bytes())
        previous_conflicts = json.loads((report_dir / "conflicts.json").read_bytes())
        if any(not valid_entry(row)[0] for row in previous):
            raise ValueError("invalid published baseline")
    elif (report_dir / "sources.json").exists() or os.environ.get("GITHUB_ACTIONS") == "true":
        raise ValueError("missing published baseline")

    old = {item["id"]: item for item in previous}
    if len(old) != len(previous):
        raise ValueError("duplicate ID in published baseline")
    old_winners = selected_sources(previous, previous_conflicts)
    documents, snapshots = [], {}
    for name, urls in SOURCES:
        document, raw = load_source(name, urls)
        documents.append(document)
        snapshots[f"{name}.index.json"] = raw
    modules, conflicts, invalid = merge(documents)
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
    findings = review_changes(old, old_winners, new, new_winners, invalid)
    if findings:
        for finding in findings:
            print(f"Review: {finding}")
        code = approval_code(previous, documents, modules, findings)
        if approval != code:
            raise ValueError(f"publication blocked. Review changes before manual approval: {code}")
        print("Approved changes match the reviewed snapshots.")
    elif approval:
        raise ValueError("approval no longer matches a pending change")
    publish(output, report_dir, modules, conflicts, invalid, documents, snapshots)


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
