#!/usr/bin/env python3
"""
scripts/check_export_zip.py が出力した zip_check.json を読みやすく要約表示し、
必要に応じて --check-created-time で missing_in_zip_sample の作成日時を Notion API から取得して
「エクスポート後の通常追加」か「エクスポート時点でのZIP欠落」かを判定する補助スクリプト。

使い方例:
  python scripts/inspect_zip_check_report.py /tmp/zip_check.json
  python scripts/inspect_zip_check_report.py /tmp/zip_check.json --check-created-time --exported-at 2026-12-20T09:00:00+09:00
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.extractor import normalize_notion_id  # noqa: E402

NOTION_API_VERSION = "2022-06-28"
_UUID_32_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def _fmt_uuid(raw_id: str) -> Optional[str]:
    norm = normalize_notion_id(raw_id)
    if not norm or not _UUID_32_RE.match(norm):
        return None
    return f"{norm[:8]}-{norm[8:12]}-{norm[12:16]}-{norm[16:20]}-{norm[20:]}"


def _parse_iso_dt(raw: str) -> Optional[datetime]:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _guess_exported_at_from_report(report: Dict[str, Any]) -> Optional[datetime]:
    """--exported-at 未指定時は、レポート内の expanded_zip_paths の最古 mtime を参考値として返す。"""
    zps = (report.get("archive") or {}).get("expanded_zip_paths") or []
    mtimes: List[float] = []
    for p in zps:
        if p and os.path.exists(p):
            try:
                mtimes.append(os.path.getmtime(p))
            except OSError:
                continue
    if not mtimes:
        return None
    return datetime.fromtimestamp(min(mtimes), tz=timezone.utc)


def _fetch_page_created_time(session: requests.Session, headers: Dict[str, str], row_id: str) -> Dict[str, Any]:
    fmt_id = _fmt_uuid(row_id)
    if not fmt_id:
        return {"status": "invalid_id"}
    url = f"https://api.notion.com/v1/pages/{fmt_id}"
    try:
        resp = session.get(url, headers=headers, timeout=30)
    except requests.RequestException as exc:
        return {"status": "error", "error": str(exc)}
    if resp.status_code in (403, 404):
        return {"status": "skipped", "http_status": resp.status_code}
    if resp.status_code != 200:
        return {"status": "error", "http_status": resp.status_code}
    data = resp.json()
    return {
        "status": "ok",
        "created_time": data.get("created_time") or "",
        "archived": bool(data.get("archived")),
    }


def classify_created_time(created_time_iso: str, exported_at: Optional[datetime]) -> str:
    if not exported_at:
        return "UNKNOWN_EXPORT_TIME"
    c_dt = _parse_iso_dt(created_time_iso)
    if not c_dt:
        return "UNKNOWN_CREATED_TIME"
    return "NEW_AFTER_EXPORT" if c_dt > exported_at else "MISSING_BEFORE_EXPORT"


def main(argv: Optional[List[str]] = None) -> int:
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass

    parser = argparse.ArgumentParser(description="zip_check.json の要約表示・missing行 created_time 判定")
    parser.add_argument("json_path", help="check_export_zip.py --json-out で出力された JSON パス")
    parser.add_argument("--check-created-time", action="store_true", help="missing_in_zip_sample の created_time を Notion API で確認")
    parser.add_argument("--exported-at", default="", help="エクスポート日時 (ISO 8601 例: 2026-12-20T09:00:00+09:00。未指定時は ZIP の mtime を参考使用)")
    parser.add_argument("--notion-token", default="", help="Notion API トークン（未指定時は環境変数 NOTION_TOKEN）")
    parser.add_argument("--sample-size", type=int, default=5, help="DB ごとに確認する missing_in_zip_sample の上限件数（既定: 5）")
    args = parser.parse_args(argv)

    with open(args.json_path, "r", encoding="utf-8") as f:
        report = json.load(f)

    api = report.get("api_check") or {}
    print(f"verdict: {report.get('verdict')}")
    print(
        f"api_checked: {api.get('checked_dbs', 0)} | skipped: {api.get('skipped_dbs', 0)} | "
        f"error: {api.get('error_dbs', 0)}"
    )

    mismatches = api.get("row_count_mismatch_dbs") or []
    print(f"\n=== ZIP行不足 (row_count_mismatch_dbs): {len(mismatches)} 件 ===")
    for x in mismatches:
        print(
            f"  - {x.get('title')} | ZIP={x.get('zip_rows')} | API={x.get('api_rows')} | "
            f"不足={x.get('missing_in_zip_count')} | trunc={x.get('truncated')}"
        )

    confirmed = api.get("confirmed_missing_html_dbs") or []
    print(f"\n=== 詳細HTML欠損確定 (confirmed_missing_html_dbs): {len(confirmed)} 件 ===")
    for x in confirmed:
        print(
            f"  - {x.get('title')} | HTMLなし={x.get('without_html_rows')} | "
            f"サンプル={x.get('sampled')} | 本文あり={len(x.get('confirmed_rows') or [])}"
        )

    if not args.check_created_time:
        return 0

    token = (args.notion_token or os.getenv("NOTION_TOKEN") or "").strip()
    if not token:
        print("\n❌ --check-created-time には NOTION_TOKEN または --notion-token が必要です。", file=sys.stderr)
        return 2

    exported_at = _parse_iso_dt(args.exported_at) if args.exported_at else _guess_exported_at_from_report(report)
    if exported_at:
        src_note = "--exported-at" if args.exported_at else "ZIP mtime 参考値"
        print(f"\n=== created_time 判定 (基準: {exported_at.isoformat()} [{src_note}]) ===")
    else:
        print("\n=== created_time 確認 (基準時刻なし: --exported-at 未指定 & ZIP参照不可) ===")

    dbs = report.get("databases") or []
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": NOTION_API_VERSION,
    }
    session = requests.Session()
    sample_limit = max(1, int(args.sample_size))
    missing_before_total = 0

    for db in dbs:
        ac = db.get("api_check") or {}
        samples = (ac.get("missing_in_zip_sample") or [])[:sample_limit]
        if not samples:
            continue
        print(f"\n  [{db.get('title')}] (ZIP不足={ac.get('missing_in_zip_count')}, 確認={len(samples)}件)")
        for rid in samples:
            res = _fetch_page_created_time(session, headers, rid)
            if res["status"] != "ok":
                print(f"    - {rid}: {res['status']} (HTTP={res.get('http_status', '-')})")
                continue
            ct = res["created_time"]
            label = classify_created_time(ct, exported_at)
            if label == "MISSING_BEFORE_EXPORT":
                missing_before_total += 1
            print(f"    - {rid}: created={ct} | {label}{' [archived]' if res.get('archived') else ''}")

    if exported_at:
        print(f"\n集計: エクスポート前のZIP欠落候補 = {missing_before_total} 件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
