#!/usr/bin/env python3
"""
ZeeMusic Cloud Sources Auto-Restock & Health Probe Script.

Runs automatically via GitHub Actions (twice daily) to:
1. Pull live 6-platform LX Music source health matrix from upstream monitors
   (raclen/cf-anheplayer public/sources-status.json + anhe-player mirrors).
2. Auto-discover fresh community LX `.js` sources from tfappstore/lx-music-source
   when extra backup sources are needed.
3. Validate every candidate `.js` script (UTF-8, non-HTML, valid LX v2 runtime
   markers, reasonable size, deduplicated by normalized name & SHA-256).
4. Greedily select the top working scripts to maximize full-platform coverage
   across QQ (tx), NetEase (wy), Kuwo (kw), Kugou (kg), Migu (mg), Qishui (qs)
   with lowest latency & highest historical uptime.
5. Mirror verified `.js` files directly into `sources/` with clean ASCII names
   and emit `sources.json` pointing to fastly.jsdelivr.net domestic CDN URLs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_OWNER = "tzo132"
REPO_NAME = "zeemusic-sources"
REPO_BRANCH = "main"

ROOT = Path(__file__).resolve().parent.parent
SOURCES_DIR = ROOT / "sources"
MANIFEST_PATH = ROOT / "sources.json"

MAX_SOURCES = 6
MIN_JS_BYTES = 400
MAX_JS_BYTES = 1_800_000
TARGET_PLATFORMS = ["tx", "wy", "kw", "kg", "mg", "qs"]

STATUS_MATRIX_URLS = [
    "https://raw.githubusercontent.com/raclen/cf-anheplayer/main/public/sources-status.json",
    "https://anhe-player.loc.cc/sources-status.json",
    "https://anhe-player.cc.cd/sources-status.json",
]

ANHE_RAW_SOURCES_BASE = "https://raw.githubusercontent.com/raclen/cf-anheplayer/main/sources/"
TFAPPSTORE_TREE_API = "https://api.github.com/repos/tfappstore/lx-music-source/git/trees/main?recursive=1"
TFAPPSTORE_RAW_BASE = "https://raw.githubusercontent.com/tfappstore/lx-music-source/main/"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE


def http_get_text(url: str, timeout: float = 12.0) -> tuple[str, int]:
    t0 = time.perf_counter()
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        raw = resp.read(MAX_JS_BYTES + 1024)
    ms = int((time.perf_counter() - t0) * 1000)
    return raw.decode("utf-8", errors="ignore"), ms


def fetch_status_matrix() -> dict[str, Any] | None:
    for url in STATUS_MATRIX_URLS:
        try:
            text, ms = http_get_text(url, timeout=15.0)
            data = json.loads(text)
            if isinstance(data, dict) and isinstance(data.get("sources"), list):
                print(f"[MATRIX] OK ({ms}ms, {len(data['sources'])} entries) <- {url}")
                return data
        except Exception as exc:
            print(f"[MATRIX] FAIL {url}: {exc}")
    return None


def is_valid_lx_script(text: str) -> bool:
    if not text:
        return False
    size = len(text.encode("utf-8", errors="ignore"))
    if size < MIN_JS_BYTES or size > MAX_JS_BYTES:
        return False
    head = text.lstrip()[:120].lower()
    if head.startswith("<!doctype") or head.startswith("<html") or head.startswith("<?xml"):
        return False
    markers = ("EVENT_NAMES", "globalThis.lx", "window.lx", "musicUrl", "inited")
    hits = sum(1 for m in markers if m in text)
    return hits >= 2


def extract_meta(script: str, tag: str, default: str = "") -> str:
    m = re.search(rf"@{tag}\s+([^\r\n*]+)", script)
    return m.group(1).strip() if m else default


def normalize_name(name: str) -> str:
    s = re.sub(r"v?\d+(?:\.\d+)*", "", name.lower())
    s = re.sub(r"[^a-z0-9\u4e00-\u9fa5]+", "", s)
    return s[:24]


def safe_slug(raw_id: str, title: str, idx: int) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw_id).strip("_").lower()
    if not cleaned or len(cleaned) < 3:
        digest = hashlib.md5(title.encode("utf-8")).hexdigest()[:8]
        cleaned = f"src_{digest}"
    return f"{idx:02d}_{cleaned[:24]}"


def compute_history_uptime(history: list[dict[str, Any]] | None) -> float:
    if not history:
        return 0.5
    recent = history[-12:]
    good = 0
    for row in recent:
        st = row.get("status", "")
        ok_cnt = int(row.get("ok", 0) or 0)
        if st == "available" or (st == "partial" and ok_cnt >= 2):
            good += 1
    return good / max(1, len(recent))


def resolve_anhe_download_urls(item: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    src_url = str(item.get("sourceUrl") or "").strip()
    if src_url.startswith("http://") or src_url.startswith("https://"):
        urls.append(src_url)
    origin_url = str(item.get("originUrl") or "").strip()
    if origin_url.startswith("http://") or origin_url.startswith("https://") and origin_url not in urls:
        urls.append(origin_url)
    rel_file = str(item.get("file") or "").strip()
    if rel_file:
        if rel_file.startswith("http://") or rel_file.startswith("https://"):
            if rel_file not in urls:
                urls.append(rel_file)
        else:
            encoded = urllib.parse.quote(rel_file.lstrip("/"), safe="/")
            raw_gh = ANHE_RAW_SOURCES_BASE + encoded
            if raw_gh not in urls:
                urls.append(raw_gh)
    return urls


def collect_from_matrix(matrix: dict[str, Any]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for item in matrix.get("sources") or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").strip().lower()
        if status not in ("available", "partial"):
            continue
        if item.get("initOk") is False:
            continue

        ok_plats: list[str] = []
        ms_vals: list[int] = []
        for p in item.get("platforms") or []:
            if not isinstance(p, dict) or not p.get("ok"):
                continue
            key = str(p.get("key") or "").strip().lower()
            if key and key not in ok_plats:
                ok_plats.append(key)
            ms = int(p.get("ms") or 0)
            if ms > 0:
                ms_vals.append(ms)

        if len(ok_plats) < 2 and status != "available":
            continue

        dl_urls = resolve_anhe_download_urls(item)
        if not dl_urls:
            continue

        avg_ms = int(sum(ms_vals) / len(ms_vals)) if ms_vals else int(item.get("durationMs") or 5000)
        uptime = compute_history_uptime(item.get("history"))
        title = str(item.get("title") or item.get("name") or "LX Source").strip()
        version = str(item.get("version") or "").strip()

        # Priority score: full availability > platform count > historical uptime > lower latency
        score = (
            (1000 if status == "available" else 0)
            + len(ok_plats) * 180
            + int(uptime * 200)
            - min(avg_ms, 20000) // 40
        )

        candidates.append(
            {
                "id": str(item.get("id") or hashlib.md5(title.encode("utf-8")).hexdigest()[:10]),
                "name": title,
                "version": version,
                "status": status,
                "platforms": ok_plats,
                "avgMs": avg_ms,
                "uptime": round(uptime, 2),
                "score": score,
                "downloadUrls": dl_urls,
                "upstream": "anhe-player",
            }
        )
    candidates.sort(key=lambda x: (-x["score"], x["avgMs"]))
    return candidates


def discover_tfappstore_backups(existing_norm_names: set[str]) -> list[dict[str, Any]]:
    backups: list[dict[str, Any]] = []
    try:
        text, ms = http_get_text(TFAPPSTORE_TREE_API, timeout=12.0)
        tree = json.loads(text).get("tree") or []
        latest_paths = [
            t["path"]
            for t in tree
            if isinstance(t, dict)
            and str(t.get("path", "")).endswith("/latest.js")
        ]
        print(f"[DISCOVER] OK ({ms}ms, {len(latest_paths)} latest.js) <- tfappstore/lx-music-source")
        for path in latest_paths:
            folder = path.split("/", 1)[0]
            if normalize_name(folder) in existing_norm_names:
                continue
            raw_url = TFAPPSTORE_RAW_BASE + urllib.parse.quote(path, safe="/")
            backups.append(
                {
                    "id": f"tf_{folder}",
                    "name": f"{folder} 音源",
                    "version": "",
                    "status": "backup",
                    "platforms": ["tx", "wy", "kw", "kg", "mg"],
                    "avgMs": 0,
                    "uptime": 0.5,
                    "score": 100,
                    "downloadUrls": [raw_url],
                    "upstream": "tfappstore",
                }
            )
    except Exception as exc:
        print(f"[DISCOVER] WARN tfappstore skipped: {exc}")
    return backups


def select_best_candidates(candidates: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """
    Greedy selection:
    1) Always include all full-availability sources first (sorted by score/latency).
    2) Then greedily pick partial sources that add uncovered platforms (tx/wy/kw/kg/mg/qs).
    3) Fill remaining slots up to `limit` with highest-scoring distinct sources.
    """
    selected: list[dict[str, Any]] = []
    covered: set[str] = set()
    used_ids: set[str] = set()

    # Pass 1: all full-available sources
    for c in candidates:
        if len(selected) >= limit:
            break
        if c["status"] == "available":
            selected.append(c)
            covered.update(c["platforms"])
            used_ids.add(c["id"])

    # Pass 2: greedily cover any remaining platforms
    while len(selected) < limit and len(covered) < len(TARGET_PLATFORMS):
        best_next = None
        best_gain = 0
        for c in candidates:
            if c["id"] in used_ids:
                continue
            gain = len(set(c["platforms"]) - covered)
            if gain > best_gain:
                best_gain = gain
                best_next = c
        if best_next is None or best_gain == 0:
            break
        selected.append(best_next)
        covered.update(best_next["platforms"])
        used_ids.add(best_next["id"])

    # Pass 3: fill up to `limit` by overall score
    for c in candidates:
        if len(selected) >= limit:
            break
        if c["id"] not in used_ids:
            selected.append(c)
            covered.update(c["platforms"])
            used_ids.add(c["id"])

    return selected


def download_candidate_js(cand: dict[str, Any]) -> tuple[str, str] | None:
    for url in cand["downloadUrls"]:
        try:
            text, ms = http_get_text(url, timeout=15.0)
            if is_valid_lx_script(text):
                print(f"  [DL OK] ({ms}ms, {len(text):6d} chars) {cand['name']} <- {url}")
                return text, url
            print(f"  [DL SKIP] invalid LX script: {cand['name']} <- {url}")
        except Exception as exc:
            print(f"  [DL FAIL] {cand['name']} <- {url}: {exc}")
    return None


def main() -> int:
    matrix = fetch_status_matrix()
    candidates = collect_from_matrix(matrix) if matrix else []

    existing_norm = {normalize_name(c["name"]) for c in candidates}
    if len(candidates) < MAX_SOURCES:
        candidates.extend(discover_tfappstore_backups(existing_norm))

    if not candidates:
        print("ERROR: No upstream music source candidates available; keeping existing sources.json.")
        return 1

    # Select an oversized pool of candidates so if 1-2 fail download we still hit MAX_SOURCES
    ordered = select_best_candidates(candidates, limit=MAX_SOURCES + 4)

    verified_entries: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    seen_norm_names: set[str] = set()

    for cand in ordered:
        if len(verified_entries) >= MAX_SOURCES:
            break
        norm_n = normalize_name(cand["name"])
        if norm_n in seen_norm_names:
            continue
        res = download_candidate_js(cand)
        if not res:
            continue
        js_text, fetched_from = res
        sha = hashlib.sha256(js_text.encode("utf-8")).hexdigest()
        if sha in seen_hashes:
            print(f"  [DEDUP] identical script hash skipped: {cand['name']}")
            continue

        # Refine metadata from JS header if missing
        meta_name = extract_meta(js_text, "name")
        meta_ver = extract_meta(js_text, "version")
        display_name = cand["name"]
        if cand["upstream"] == "tfappstore" and meta_name:
            display_name = meta_name
        version = cand["version"] or meta_ver

        seen_hashes.add(sha)
        seen_norm_names.add(norm_n)
        verified_entries.append(
            {
                "cand": cand,
                "displayName": display_name,
                "version": version,
                "js": js_text,
                "sha256": sha[:16],
                "fetchedFrom": fetched_from,
            }
        )

    if not verified_entries:
        print("ERROR: Failed to download any valid LX script; keeping existing files.")
        return 1

    # Write clean mirrored .js files into sources/ and prune old files
    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    written_files: set[str] = set()
    manifest_sources: list[dict[str, Any]] = []
    all_covered_platforms: list[str] = []

    for idx, entry in enumerate(verified_entries, start=1):
        cand = entry["cand"]
        slug = safe_slug(cand["id"], entry["displayName"], idx)
        fname = f"src_{slug}.js"
        fpath = SOURCES_DIR / fname
        fpath.write_text(entry["js"], encoding="utf-8", newline="\n")
        written_files.add(fname)

        rel_path = f"sources/{fname}"
        cdn_url = f"https://fastly.jsdelivr.net/gh/{REPO_OWNER}/{REPO_NAME}@{REPO_BRANCH}/{rel_path}"
        raw_url = f"https://raw.githubusercontent.com/{REPO_OWNER}/{REPO_NAME}/{REPO_BRANCH}/{rel_path}"

        for p in cand["platforms"]:
            if p not in all_covered_platforms:
                all_covered_platforms.append(p)

        manifest_sources.append(
            {
                "id": f"zm_{slug}",
                "name": entry["displayName"],
                "version": entry["version"],
                "status": cand["status"],
                "platforms": cand["platforms"],
                "avgMs": cand["avgMs"],
                "uptime": cand["uptime"],
                "file": rel_path,
                "url": cdn_url,
                "rawUrl": raw_url,
                "sha256": entry["sha256"],
            }
        )

    for old in SOURCES_DIR.glob("*.js"):
        if old.name not in written_files:
            old.unlink(missing_ok=True)

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = {
        "schemaVersion": 1,
        "updatedAt": now_iso,
        "repo": f"{REPO_OWNER}/{REPO_NAME}",
        "summary": {
            "count": len(manifest_sources),
            "platforms": all_covered_platforms,
        },
        "sources": manifest_sources,
    }

    MANIFEST_PATH.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(
        f"Updated sources.json: {len(manifest_sources)} mirrored LX sources, "
        f"platforms={'/'.join(all_covered_platforms)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
