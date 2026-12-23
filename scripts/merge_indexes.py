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
from pathlib import Path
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
HEX64 = re.compile(r"^[0-9a-f]{64}$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+/-]*$")

def fetch(url):
    error = None
    for attempt in range(MAX_FETCH_ATTEMPTS):
        try:
            headers = {"User-Agent": "guoapp-modules-merged/1.0"}
            token = os.environ.get("GH_TOKEN", "")
            if token and "api.github.com" in url:
                headers["Authorization"] = f"Bearer {token}"
            request = Request(url, headers=headers)
            with urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
                data = response.read(MAX_RESPONSE_BYTES)
                if not data:
                    raise ValueError("empty response")
                if "api.github.com/repos/" in url:
                    document = json.loads(data.decode("utf-8"))
                    return base64.b64decode(document["content"])
                return data
        except Exception as exc:
            error = exc
            if attempt < MAX_FETCH_ATTEMPTS - 1:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"fetch failed: {url}: {error}")

def version_key(value):
    match = re.match(r"^v?(\d+(?:\.\d+)*)", str(value).strip())
    if not match:
        return (0,)
    parts = [int(part) for part in match.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)

def valid_entry(entry):
    if not isinstance(entry, dict):
        return False, "entry is not an object"
    required = ("id", "name", "version", "repo", "tag", "sha256")
    if any(not entry.get(key) for key in required):
        return False, "missing required field"
    try:
        api = int(entry.get("api"))
    except (TypeError, ValueError):
        return False, "invalid api"
    if api < 0:
        return False, "invalid api"
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", str(entry["id"])):
        return False, "invalid id"
    if not REPO.fullmatch(str(entry["repo"])):
        return False, "invalid repo"
    path = entry.get("path")
    if not SAFE.fullmatch(str(entry["tag"])) or (path is not None and path != "" and not SAFE.fullmatch(str(path))):
        return False, "unsafe tag or path"
    hashes = entry["sha256"]
    if not isinstance(hashes, dict) or not HEX64.fullmatch(str(hashes.get("manifest.json", ""))) or not HEX64.fullmatch(str(hashes.get("main.js", ""))):
        return False, "missing or invalid sha256"
    return True, ""

def load_source(name, urls):
    failures = []
    for url in urls:
        try:
            raw = fetch(url)
            document = json.loads(raw.decode("utf-8-sig"))
            modules = document.get("modules") if isinstance(document, dict) else None
            if not isinstance(modules, list):
                raise ValueError("index.modules must be an array")
            return {"name": name, "url": url, "sha256": hashlib.sha256(raw).hexdigest(), "modules": modules}, raw
        except Exception as error:
            failures.append(f"{url}: {error}")
    raise RuntimeError("; ".join(failures))

def merge(source_docs):
    selected = {}
    conflicts = []
    invalid = []
    for priority, source in enumerate(source_docs):
        for entry in source["modules"]:
            valid, reason = valid_entry(entry)
            if not valid:
                invalid.append({"source": source["name"], "reason": reason, "entry": entry})
                continue
            item = dict(entry)
            item["sources"] = [source["name"]]
            current = selected.get(item["id"])
            if current is None:
                selected[item["id"]] = (priority, item, source["name"])
                continue
            old_priority, old_item, old_source = current
            sources = sorted(set(old_item.get("sources", [])) | {source["name"]})
            old_item["sources"] = sources
            candidate_key = (version_key(item["version"]), int(item["api"]), -priority)
            old_key = (version_key(old_item["version"]), int(old_item["api"]), -old_priority)
            winner = item if candidate_key > old_key else old_item
            winner["sources"] = sources
            winner_source = source["name"] if winner is item else old_source
            selected[item["id"]] = (priority if winner is item else old_priority, winner, winner_source)
            conflicts.append({"id": item["id"], "selected": winner_source, "sources": sources, "versions": {old_source: old_item["version"], source["name"]: item["version"]}})
    return [selected[key][1] for key in sorted(selected)], conflicts, invalid

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("index.json"))
    parser.add_argument("--report-dir", type=Path, default=Path("sync-report"))
    args = parser.parse_args()
    args.report_dir.mkdir(parents=True, exist_ok=True)
    documents = []
    failures = []
    for name, urls in SOURCES:
        try:
            document, raw = load_source(name, urls)
            documents.append(document)
            (args.report_dir / f"{name}.index.json").write_bytes(raw)
        except Exception as error:
            failures.append({"source": name, "urls": urls, "error": str(error)})
    if failures:
        print(json.dumps({"failures": failures}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    modules, conflicts, invalid = merge(documents)
    args.output.write_text(json.dumps({"format": 1, "modules": modules}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (args.report_dir / "sources.json").write_text(json.dumps([{k: v for k, v in doc.items() if k != "modules"} for doc in documents], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (args.report_dir / "conflicts.json").write_text(json.dumps(conflicts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (args.report_dir / "invalid.json").write_text(json.dumps(invalid, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"merged={len(modules)} conflicts={len(conflicts)} invalid={len(invalid)}")

if __name__ == "__main__":
    raise SystemExit(main())
