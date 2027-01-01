#!/usr/bin/env python3
"""
Confluence スペース内の全現行ページを REST API v2 (body-format=atlas_doc_format) で
読み取り専用・軽量 1 パス走査（ローカルキャッシュ対応）し、残存している Notion URL
（notion.so / notion.site / notion.com）を抽出・分類する診断スクリプト。

主な用途:
- 移行済みページ（特に別スペース）へのリンクが「移行対象外ページ」マーク無しの
  Notion URL のまま残っている箇所を全スペース横断で洗い出す。
- `adf_node_type`（inlineCard / blockCard / text_link）の内訳から、原因が
  bookmark / link_preview 由来か、本文リンク (`elif href:`) / URL プロパティ由来か、
  あるいは未解決マーカー残留 (`MIGRATED_WITH_MARKER`) かを切り分ける。

使用例:
  # プロジェクト全スペースをスキャン（キャッシュ自動利用・作成）
  .venv/bin/python scripts/list_notion_links.py my_proj --env prod --csv reports/notion_links.csv

  # 特定スペースのみ強制再スキャン
  .venv/bin/python scripts/list_notion_links.py my_proj --env prod --space-key SP1 --refresh-cache
"""

from __future__ import annotations

import argparse
import csv
import datetime
import json
import os
import re
import sys
import urllib.parse
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.list_undefined_links import (
    _get_space_id,
    _http_request_with_retry,
    _is_aggregated_entry,
    _normalize_space_keys,
    _resolve_next_url,
)
from src.converter import extract_uuids
from src.project_manager import get_project_space_keys, resolve_project_dir
from src.registry import normalize_notion_id

CACHE_VERSION = 1
_NOTION_HOSTS = ("notion.so", "notion.site", "notion.com")
_MARKER_KEYWORD = "移行対象外ページ"


def is_notion_web_url(url: str) -> bool:
    """http/https の URL が Notion ドメイン (notion.so / notion.site / notion.com) か判定する。"""
    if not url:
        return False
    s = str(url).strip()
    if not s.lower().startswith(("http://", "https://")):
        return False
    try:
        host = (urllib.parse.urlparse(s).hostname or "").strip().lower()
    except ValueError:
        return False
    if not host:
        return False
    # api.notion.com は対象外
    if host == "api.notion.com":
        return False
    return any(host == d or host.endswith(f".{d}") for d in _NOTION_HOSTS)


def extract_notion_page_uuid_from_url(url: str) -> str:
    """
    Notion URL からリンク先ページ/DB の 32桁正規化 UUID を抽出する。
    `?p=<uuid>`（peek 表示）があれば最優先、なければパス末尾の UUID、最後に全体から抽出する。
    """
    if not url:
        return ""
    base_url = str(url).split("#", 1)[0]
    parsed = urllib.parse.urlparse(base_url)
    qs = urllib.parse.parse_qs(parsed.query)
    p_vals = qs.get("p") or []
    if p_vals:
        uuids = extract_uuids(p_vals[0])
        if uuids:
            return normalize_notion_id(uuids[0])
    path_uuids = extract_uuids(parsed.path)
    if path_uuids:
        return normalize_notion_id(path_uuids[-1])
    # パスに UUID が無く ?v=... だけの場合は DB ビュー URL の可能性があるため除外せず参考抽出しない
    return ""


def _node_plain_text(node: Any) -> str:
    if isinstance(node, dict):
        if node.get("type") == "text":
            return str(node.get("text") or "")
        return "".join(_node_plain_text(ch) for ch in (node.get("content") or []))
    if isinstance(node, list):
        return "".join(_node_plain_text(it) for it in node)
    return ""


def extract_adf_notion_links(adf_doc: Any) -> List[Dict[str, Any]]:
    """ADF JSON ツリーから Notion ドメインを指すリンク・カードをすべて抽出する。"""
    found: List[Dict[str, Any]] = []

    def _walk_list(items: List[Any]) -> None:
        for idx, node in enumerate(items):
            if not isinstance(node, dict):
                continue
            ntype = str(node.get("type") or "")

            # 次の隣接ノード等に「移行対象外ページ」注記があるか確認
            trailing_txt = ""
            if idx + 1 < len(items):
                trailing_txt = _node_plain_text(items[idx + 1])[:60]
                if not trailing_txt and idx + 2 < len(items):
                    trailing_txt = _node_plain_text(items[idx + 2])[:60]
            has_marker_next = _MARKER_KEYWORD in trailing_txt

            if ntype in ("inlineCard", "blockCard"):
                u = str((node.get("attrs") or {}).get("url") or "").strip()
                if is_notion_web_url(u):
                    found.append({
                        "kind": ntype,
                        "url": u,
                        "label": "",
                        "notion_id": extract_notion_page_uuid_from_url(u),
                        "has_marker": has_marker_next,
                    })
                continue

            marks = node.get("marks") or []
            if isinstance(marks, list):
                text_val = str(node.get("text") or "").strip()
                has_marker_self = _MARKER_KEYWORD in text_val
                for m in marks:
                    if isinstance(m, dict) and m.get("type") == "link":
                        href = str((m.get("attrs") or {}).get("href") or "").strip()
                        if is_notion_web_url(href):
                            found.append({
                                "kind": "text_link",
                                "url": href,
                                "label": text_val,
                                "notion_id": extract_notion_page_uuid_from_url(href),
                                "has_marker": bool(has_marker_self or has_marker_next),
                            })

            content = node.get("content")
            if isinstance(content, list):
                _walk_list(content)

    if isinstance(adf_doc, dict) and isinstance(adf_doc.get("content"), list):
        _walk_list(adf_doc["content"])
    elif isinstance(adf_doc, list):
        _walk_list(adf_doc)
    return found


def load_registry_by_nid(paths: List[str], default_space_key: str = "") -> Dict[str, Dict[str, Any]]:
    by_nid: Dict[str, Dict[str, Any]] = {}
    for path in paths:
        if not path or not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            continue
        top_sk = str(data.get("space_key") or default_space_key or "").strip()
        raw_nodes = data.get("nodes")
        if not isinstance(raw_nodes, dict):
            raw_nodes = data.get("mapping") if isinstance(data.get("mapping"), dict) else data
        if not isinstance(raw_nodes, dict):
            continue
        for key, info in raw_nodes.items():
            if not isinstance(info, dict):
                continue
            cid = str(info.get("confluence_id") or "").strip()
            url = str(info.get("url") or info.get("web_url") or "").strip()
            if not cid and not url:
                continue
            raw_nid = str(info.get("notion_id") or key)
            nid = normalize_notion_id(raw_nid)
            if not nid or len(nid) != 32:
                continue
            entry = {
                "notion_id": nid,
                "confluence_id": cid,
                "title": str(info.get("title") or "").strip(),
                "space_key": str(info.get("space_key") or top_sk or "").strip(),
                "node_type": str(info.get("node_type") or "page").strip(),
                "url": url,
                "is_agg": _is_aggregated_entry(info),
                "wrapper_page_id": str(info.get("wrapper_page_id") or "").strip(),
            }
            prev = by_nid.get(nid)
            if prev is None or (not prev.get("confluence_id") and cid):
                by_nid[nid] = entry
    return by_nid


def save_cache(path: str, snapshot: Dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp_path, path)


def load_cache(path: str, expected_space_key: str = "") -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
        return None
    if expected_space_key and str(data.get("space_key") or "").casefold() != expected_space_key.casefold():
        return None
    return data


def _fetch_space_notion_links_streaming(
    session: requests.Session,
    base_url: str,
    auth: Tuple[str, str],
    space_id: str,
    *,
    space_key: str,
    max_pages: Optional[int] = None,
    page_size: int = 250,
    progress_label: str = "",
) -> Dict[str, Any]:
    next_url: Optional[str] = f"{base_url}/api/v2/pages"
    params: Optional[Dict[str, Any]] = {
        "space-id": space_id,
        "status": "current",
        "body-format": "atlas_doc_format",
        "limit": min(max(1, int(page_size)), 250),
    }
    page_count = 0
    pages_with_links: List[Dict[str, Any]] = []
    label = progress_label or space_key or space_id

    while next_url:
        res = _http_request_with_retry(session, "get", next_url, auth=auth, params=params, timeout=90)
        if res.status_code != 200:
            raise RuntimeError(f"ページ一覧取得失敗: HTTP {res.status_code} - {res.text[:200]}")
        data = res.json() or {}
        batch = data.get("results") or []
        if not batch:
            break
        for p in batch:
            page_count += 1
            raw_adf = ((p.get("body") or {}).get("atlas_doc_format") or {}).get("value")
            if raw_adf:
                s_adf = raw_adf if isinstance(raw_adf, str) else ""
                if (not s_adf) or any(h in s_adf.lower() for h in _NOTION_HOSTS):
                    try:
                        adf_doc = json.loads(raw_adf) if isinstance(raw_adf, str) else raw_adf
                        refs = extract_adf_notion_links(adf_doc)
                    except Exception:
                        refs = []
                    if refs:
                        pages_with_links.append({
                            "id": str(p.get("id") or ""),
                            "title": str(p.get("title") or ""),
                            "webui": str((p.get("_links") or {}).get("webui") or ""),
                            "refs": refs,
                        })
            if max_pages and page_count >= max_pages:
                next_url = None
                break
        print(
            f"\r[SCAN {label}] {page_count} ページ走査済み (Notionリンク含む={len(pages_with_links)}枚)...",
            end="",
            file=sys.stderr,
            flush=True,
        )
        if max_pages and page_count >= max_pages:
            break
        raw_next = (data.get("_links") or {}).get("next")
        next_url = _resolve_next_url(base_url, raw_next) if raw_next else None
        params = None
    print("", file=sys.stderr)

    return {
        "version": CACHE_VERSION,
        "space_key": space_key,
        "space_id": space_id,
        "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "page_count": page_count,
        "pages_with_notion_links": pages_with_links,
    }


def classify_snapshot_notion_links(
    snapshot: Dict[str, Any],
    *,
    space_key: str,
    web_base_url: str,
    registry_by_nid: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """軽量スナップショット内の Notion URL リンクを registry.json と突き合わせて分類する。"""
    findings: List[Dict[str, Any]] = []
    for p in snapshot.get("pages_with_notion_links") or []:
        src_id = str(p.get("id") or "")
        src_title = str(p.get("title") or "")
        webui = str(p.get("webui") or "")
        src_url = f"{web_base_url}{webui}" if (web_base_url and webui) else (
            f"{web_base_url}/spaces/{space_key}/pages/{src_id}" if (web_base_url and src_id) else ""
        )
        grouped: Dict[Tuple[str, str, bool, str], Dict[str, Any]] = {}
        for ref in p.get("refs") or []:
            nid = str(ref.get("notion_id") or "")
            url = str(ref.get("url") or "")
            has_marker = bool(ref.get("has_marker"))
            kind = str(ref.get("kind") or "")
            gk = (nid, url, has_marker, kind)
            slot = grouped.setdefault(gk, {"count": 0, "label": str(ref.get("label") or "")})
            slot["count"] += 1
            if not slot["label"] and ref.get("label"):
                slot["label"] = str(ref["label"])

        for (nid, url, has_marker, kind), meta in grouped.items():
            entry = registry_by_nid.get(nid) if nid else None
            tgt_sk = ""
            tgt_cid = ""
            tgt_title = ""
            tgt_url = ""
            if entry is not None:
                tgt_sk = entry.get("space_key") or space_key
                tgt_cid = entry.get("confluence_id") or ""
                tgt_title = entry.get("title") or ""
                tgt_url = entry.get("url") or ""
                if has_marker:
                    cls_name = "MIGRATED_WITH_MARKER"
                elif entry.get("is_agg"):
                    cls_name = "MIGRATED_AGG_ROW"
                elif entry.get("node_type") == "database":
                    cls_name = "MIGRATED_DATABASE"
                elif tgt_sk.casefold() != space_key.casefold():
                    cls_name = "MIGRATED_CROSS_SPACE"
                else:
                    cls_name = "MIGRATED_SAME_SPACE"
            elif nid:
                cls_name = "UNMIGRATED_WITH_MARKER" if has_marker else "UNMIGRATED_NO_MARKER"
            else:
                cls_name = "NOTION_URL_NO_UUID"

            findings.append({
                "source_space_key": space_key,
                "classification": cls_name,
                "adf_node_type": kind,
                "has_marker": "yes" if has_marker else "no",
                "source_id": src_id,
                "source_title": src_title,
                "source_url": src_url,
                "target_notion_id": nid,
                "target_space_key": tgt_sk,
                "target_confluence_id": tgt_cid,
                "target_title": tgt_title,
                "target_url": tgt_url,
                "link_label": meta["label"],
                "notion_url": url,
                "count": meta["count"],
            })

    cls_order = {
        "MIGRATED_CROSS_SPACE": 0,
        "MIGRATED_SAME_SPACE": 1,
        "MIGRATED_AGG_ROW": 2,
        "MIGRATED_DATABASE": 3,
        "MIGRATED_WITH_MARKER": 4,
        "UNMIGRATED_NO_MARKER": 5,
        "NOTION_URL_NO_UUID": 6,
        "UNMIGRATED_WITH_MARKER": 7,
    }
    findings.sort(
        key=lambda r: (
            cls_order.get(r["classification"], 9),
            r["source_space_key"],
            r["source_title"].casefold(),
            r["target_title"].casefold(),
        )
    )
    return findings


def main(argv: Optional[List[str]] = None) -> int:
    from dotenv import load_dotenv

    load_dotenv(".env")
    parser = argparse.ArgumentParser(
        description="Confluence スペース内に残存している Notion URL リンクを検出し、registry.json と突き合わせて分類します（読み取り専用）。"
    )
    parser.add_argument("project_id", nargs="?", default="", help="プロジェクト ID またはディレクトリパス（--registry のみ指定時は省略可）")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ（既定: projects）")
    parser.add_argument("--env", choices=("test", "prod"), default="prod", help="対象環境（既定: prod）")
    parser.add_argument("--space-key", action="append", default=[], help="対象スペースキー（複数指定またはカンマ区切り可。省略時はプロジェクト内の全スペース）")
    parser.add_argument("--registry", action="append", default=[], help="registry.json パス（複数指定可）")
    parser.add_argument("--cache", default="", help="単一スペース時のキャッシュ JSON パス")
    parser.add_argument("--refresh-cache", action="store_true", help="既存キャッシュを無視して Confluence API から再取得する")
    parser.add_argument("--no-cache", action="store_true", help="キャッシュの読み書きを行わない")
    parser.add_argument("--show-all", action="store_true", help="UNMIGRATED_WITH_MARKER も明細表示する")
    parser.add_argument("--limit", type=int, default=100, help="明細表示の上限件数（0=全件、既定: 100）")
    parser.add_argument("--csv", default="", help="結果 CSV 出力パス")
    args = parser.parse_args(argv)

    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir) if args.project_id else ""
    reg_paths: List[str] = list(args.registry)
    if proj_dir:
        p = os.path.join(proj_dir, args.env, "registry.json")
        if p not in reg_paths:
            reg_paths.append(p)
    if not reg_paths:
        parser.error("project_id または --registry が必要です。")

    space_keys = _normalize_space_keys(args.space_key)
    if not space_keys and proj_dir:
        space_keys = get_project_space_keys(proj_dir, env=args.env)
    if not space_keys:
        space_keys = _normalize_space_keys([], os.environ.get("CONFLUENCE_SPACE_KEY", ""))
    if not space_keys:
        parser.error("--space-key を指定するか、プロジェクト設定（project.json / groups.csv）または .env の CONFLUENCE_SPACE_KEY を設定してください。")

    base_url = (os.environ.get("CONFLUENCE_API_URL") or os.environ.get("CONFLUENCE_URL") or "").strip().rstrip("/")
    web_base_url = (os.environ.get("CONFLUENCE_URL") or base_url).strip().rstrip("/")
    if base_url and not base_url.endswith("/wiki"):
        base_url = f"{base_url}/wiki"
    if web_base_url and not web_base_url.endswith("/wiki"):
        web_base_url = f"{web_base_url}/wiki"
    username = (os.environ.get("CONFLUENCE_USERNAME") or os.environ.get("CONFLUENCE_SCOPED_USERNAME") or "").strip()
    token = (os.environ.get("CONFLUENCE_API_TOKEN") or os.environ.get("CONFLUENCE_SCOPED_API_TOKEN") or "").strip()
    if not (base_url and username and token):
        raise RuntimeError("Confluence 認証情報が .env に見つかりません。")

    auth = (username, token)
    session = requests.Session()
    registry_by_nid = load_registry_by_nid(reg_paths, default_space_key=space_keys[0])
    print(f"[INFO] レジストリ読み込み: {len(registry_by_nid)} notion_id ({', '.join(reg_paths)})", file=sys.stderr)
    print(f"[INFO] 対象スペース ({len(space_keys)} 件): {', '.join(space_keys)}", file=sys.stderr)

    all_findings: List[Dict[str, Any]] = []
    multi_space = len(space_keys) > 1
    for sk in space_keys:
        cache_path = ""
        if not args.no_cache:
            if args.cache and not multi_space:
                cache_path = args.cache
            elif proj_dir:
                safe_sk = re.sub(r"[^A-Za-z0-9_.-]+", "_", sk)
                cache_path = os.path.join(proj_dir, args.env, "runs", f"notion_links_cache_{safe_sk}.json")
            else:
                safe_sk = re.sub(r"[^A-Za-z0-9_.-]+", "_", sk)
                cache_path = os.path.join("reports", f"notion_links_cache_{safe_sk}.json")

        snapshot: Optional[Dict[str, Any]] = None
        if cache_path and not args.refresh_cache:
            snapshot = load_cache(cache_path, expected_space_key=sk)
            if snapshot is not None:
                print(
                    f"[CACHE] {sk}: キャッシュ読み込み ({snapshot.get('page_count')} ページ, Notionリンク含む={len(snapshot.get('pages_with_notion_links') or [])})",
                    file=sys.stderr,
                )
        if snapshot is None:
            space_id = _get_space_id(session, base_url, auth, sk)
            if not space_id:
                print(f"[ERROR] スペース {sk!r} が見つかりませんでした。", file=sys.stderr)
                return 2
            snapshot = _fetch_space_notion_links_streaming(
                session, base_url, auth, space_id, space_key=sk, progress_label=sk
            )
            if cache_path:
                save_cache(cache_path, snapshot)
                print(f"[CACHE] {sk}: キャッシュ保存 {cache_path}", file=sys.stderr)

        all_findings.extend(
            classify_snapshot_notion_links(
                snapshot,
                space_key=sk,
                web_base_url=web_base_url,
                registry_by_nid=registry_by_nid,
            )
        )

    by_cls: Dict[str, int] = defaultdict(int)
    migrated_by_kind: Dict[Tuple[str, str], int] = defaultdict(int)
    for r in all_findings:
        by_cls[r["classification"]] += 1
        if r["classification"].startswith("MIGRATED_"):
            migrated_by_kind[(r["classification"], r["adf_node_type"])] += 1

    print(f"\n=== 残存 Notion URL リンク分類サマリー ({len(all_findings)} 件) ===")
    for cls_name in (
        "MIGRATED_CROSS_SPACE",
        "MIGRATED_SAME_SPACE",
        "MIGRATED_AGG_ROW",
        "MIGRATED_DATABASE",
        "MIGRATED_WITH_MARKER",
        "UNMIGRATED_NO_MARKER",
        "NOTION_URL_NO_UUID",
        "UNMIGRATED_WITH_MARKER",
    ):
        print(f"  - {cls_name:24s}: {by_cls.get(cls_name, 0)} 件")

    if migrated_by_kind:
        print("\n=== MIGRATED_* の ADF ノード種別内訳（原因切り分け用） ===")
        for (cls_name, kind), cnt in sorted(migrated_by_kind.items(), key=lambda x: (-x[1], x[0])):
            print(f"  - {cls_name:24s} / {kind:10s}: {cnt} 件")

    shown = 0
    for r in all_findings:
        if not args.show_all and r["classification"] == "UNMIGRATED_WITH_MARKER":
            continue
        shown += 1
        if args.limit and shown > args.limit:
            print(f"... (limit={args.limit} 件で打ち切り。全件は --csv で出力してください)")
            break
        tgt_info = (
            f" -> {r['target_space_key']}:{r['target_confluence_id']} ({r['target_title']!r})"
            if r["target_confluence_id"]
            else ""
        )
        print(
            f"[{r['classification']}/{r['adf_node_type']}] {r['source_space_key']} "
            f"[{r['source_title']}] (ID:{r['source_id']}) nid={r['target_notion_id'] or '-'}"
            f"{tgt_info} label={r['link_label']!r} (x{r['count']})"
        )

    if args.csv:
        out_dir = os.path.dirname(os.path.abspath(args.csv))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(args.csv, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=[
                    "source_space_key",
                    "classification",
                    "adf_node_type",
                    "has_marker",
                    "source_id",
                    "source_title",
                    "source_url",
                    "target_notion_id",
                    "target_space_key",
                    "target_confluence_id",
                    "target_title",
                    "target_url",
                    "link_label",
                    "notion_url",
                    "count",
                ],
            )
            writer.writeheader()
            writer.writerows(all_findings)
        print(f"CSV を出力しました: {args.csv}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
