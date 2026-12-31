#!/usr/bin/env python3
"""
Confluence スペース内の全現行ページを REST API v2 (body-format=atlas_doc_format) で
軽量 1 パス走査（ローカルキャッシュ対応）し、UNDEFINED リンク（createpage.action）を
検出・分類し、確定できるケースのみ安全に自動修正（既定は DRY-RUN、--apply で反映）するスクリプト。

キャッシュ（33,000+ ページでも数 MB / 1 秒未満で再解析可能）:
- `project_id` 指定時は既定で `<project>/<env>/runs/undefined_links_cache_<space_key>.json` を自動利用・作成。
- `--space-key` 省略時はプロジェクト設定（`project.json` / `groups.csv`）の全スペースを対象とする。
- `--cache <path>` で任意パスを指定可能（単一スペース時）。`--refresh-cache` で再取得、`--no-cache` でキャッシュ無効。
- 格納するのは全ページの `[id, title, webui]` と、`createpage.action` を含むページの抽出済みリンクのみ。

誤検知対策:
- 同一スペースの現行ページタイトル（NFC+casefold）と一致するものは `FALSE_POSITIVE_EXISTS_LIVE` へ分離し、
  `AUTO_FIX_PAGE` や `--apply` 対象から除外。
- `--verify-view`（および `--apply` 時は自動実行）で候補のリンク元ページを `body-format=view` 取得し、
  `createpage.action` / `class="createlink"` が実際に残っているか検証。解決済みなら
  `FALSE_POSITIVE_VIEW_OK` へ分離して除外。

分類:
- AUTO_FIX_PAGE            : レジストリ上で同一スペースの非集約ページが 1 件だけ一致し実在確認済み
- AUTO_FIX_DATABASE        : ページ/集約行一致 0 件かつ、同一スペースの DB 本体が 1 件だけ一致し実在確認済み
- AUTO_FIX_AGG_ROW         : 非集約一致 0 件かつ、同一スペースの集約 DB 行が 1 件だけ一致
- AMBIGUOUS                : 候補が 2 件以上（要 redo / 確認）
- CANDIDATE_LIVE_ONLY      : レジストリ未一致だが同スペースにベース名一致ページが 1 件（目視確認用）
- CANDIDATE_REGISTRY_BASE  : 完全/raw_title一致なしだが、レジストリにベース名((2)/(DB)等除去)一致が 1 件（目視確認用）
- NOT_FOUND                : レジストリ・同スペースに候補なし
- FALSE_POSITIVE_EXISTS_LIVE : createpage.action だが同一タイトルの現行ページが同スペースに実在
- FALSE_POSITIVE_VIEW_OK   : --verify-view で Confluence 描画(view)上は正常リンクと確認済み

例:
  # 初回（プロジェクト全スペースを対象・キャッシュ自動作成）
  python scripts/list_undefined_links.py my_proj --env prod --csv reports/undefined_links.csv

  # 特定スペースのみ指定（複数回またはカンマ区切り可）
  python scripts/list_undefined_links.py my_proj --env prod --space-key MYSPACE --verify-view --csv reports/undefined_links.csv

  # 修復（タイトル一致のみの --apply は誤リンク防止のため廃止。Notion 裏取り付きのスクリプトを使用）
  python scripts/resolve_undefined_links_via_notion.py my_proj --env prod --apply --csv reports/undefined_links_notion_applied.csv
"""

from __future__ import annotations

import argparse
import csv
import datetime
import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import requests

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.project_manager import get_project_space_keys, resolve_project_dir

CACHE_VERSION = 1
_RE_CONFLICT_SUFFIX = re.compile(r"\s+\((\d+|[0-9a-fA-F]{8}(?:-\d+)?)\)$")
_RE_DB_SUFFIX = re.compile(r"\s+\(DB\)$", re.IGNORECASE)
_RE_VIEW_CREATELINK = re.compile(
    r'<a\b[^>]*\bclass=["\'][^"\']*\bcreatelink\b[^"\']*["\'][^>]*\bhref=["\']([^"\']*createpage\.action[^"\']*)["\']'
    r'|<a\b[^>]*\bhref=["\']([^"\']*createpage\.action[^"\']*)["\'][^>]*\bclass=["\'][^"\']*\bcreatelink\b[^"\']*["\']',
    re.IGNORECASE,
)


def _norm_cf(title: str) -> str:
    return unicodedata.normalize("NFC", (title or "").strip()).casefold()


def _base_cf(title: str) -> str:
    s = _RE_DB_SUFFIX.sub("", (title or "").strip()).strip()
    return _norm_cf(_RE_CONFLICT_SUFFIX.sub("", s).strip())


def _is_aggregated_entry(info: Dict[str, Any]) -> bool:
    if info.get("aggregated_page_title") or info.get("aggregated_anchor"):
        return True
    return str(info.get("node_type") or "") == "database_row" and "#" in str(info.get("url") or "")


def parse_createpage_url(url: str) -> Optional[Tuple[str, str]]:
    """Confluence の createpage.action URL から (space_key, title) を抽出する。"""
    if not url or "createpage.action" not in url:
        return None
    parsed = urllib.parse.urlparse(url)
    if not parsed.path.endswith("createpage.action"):
        return None
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    sk = (qs.get("spaceKey") or [""])[0].strip()
    title = (qs.get("title") or [""])[0].strip()
    if not title:
        return None
    return sk, title


def extract_adf_undefined_links(adf_doc: Any, default_space_key: str = "") -> List[Dict[str, str]]:
    """ADF JSON ツリーから createpage.action を指す UNDEFINED リンク情報を抽出する。"""
    found: List[Dict[str, str]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            ntype = node.get("type")
            if ntype in ("inlineCard", "blockCard"):
                u = str((node.get("attrs") or {}).get("url") or "")
                parsed = parse_createpage_url(u)
                if parsed:
                    sk, title = parsed
                    found.append({
                        "kind": str(ntype),
                        "space_key": sk or default_space_key,
                        "title": title,
                        "raw_url": u,
                    })
            for m in node.get("marks") or []:
                if isinstance(m, dict) and m.get("type") == "link":
                    href = str((m.get("attrs") or {}).get("href") or "")
                    parsed = parse_createpage_url(href)
                    if parsed:
                        sk, title = parsed
                        found.append({
                            "kind": "text_link",
                            "space_key": sk or default_space_key,
                            "title": title,
                            "raw_url": href,
                        })
            for ch in node.get("content") or []:
                _walk(ch)
        elif isinstance(node, list):
            for it in node:
                _walk(it)

    _walk(adf_doc)
    return found


def extract_view_createlinks(view_html: str, default_space_key: str = "") -> Set[Tuple[str, str]]:
    """body-format=view HTML から実際に createlink 描画されている (space_key_cf, norm_cf(title)) 集合を返す。"""
    hits: Set[Tuple[str, str]] = set()
    if not view_html or "createpage.action" not in view_html:
        return hits
    for m in _RE_VIEW_CREATELINK.finditer(view_html):
        raw_href = html.unescape(m.group(1) or m.group(2) or "")
        parsed = parse_createpage_url(raw_href)
        if parsed:
            sk, title = parsed
            hits.add(((sk or default_space_key).strip().casefold(), _norm_cf(title)))
    return hits


def patch_adf_undefined_links(
    adf_doc: Any,
    fix_map: Dict[Tuple[str, str], Dict[str, str]],
    default_space_key: str = "",
) -> Tuple[Any, int]:
    """
    ADF JSON ツリー内の確定済み UNDEFINED リンクを置換する。
    fix_map[(space_key.casefold(), norm_cf(title))] = {"url": ..., "label": ..., "mode": "page"|"agg_row"}
    Returns: (patched_doc, replaced_count)
    """
    replaced = 0

    def _lookup(sk: str, title: str) -> Optional[Dict[str, str]]:
        eff_sk = (sk or default_space_key).strip().casefold()
        return fix_map.get((eff_sk, _norm_cf(title)))

    def _walk(node: Any) -> Any:
        nonlocal replaced
        if isinstance(node, list):
            return [_walk(it) for it in node]
        if not isinstance(node, dict):
            return node

        ntype = node.get("type")
        if ntype in ("inlineCard", "blockCard"):
            u = str((node.get("attrs") or {}).get("url") or "")
            parsed = parse_createpage_url(u)
            if parsed:
                sk, title = parsed
                fix = _lookup(sk, title)
                if fix:
                    replaced += 1
                    if fix.get("mode") == "agg_row":
                        return {
                            "type": "text",
                            "text": fix.get("label") or title,
                            "marks": [{"type": "link", "attrs": {"href": fix["url"]}}],
                        }
                    new_node = dict(node)
                    new_attrs = dict(node.get("attrs") or {})
                    new_attrs.pop("__confluenceMetadata", None)
                    new_attrs["url"] = fix["url"]
                    new_node["attrs"] = new_attrs
                    return new_node

        new_node = dict(node)
        marks = node.get("marks")
        if isinstance(marks, list):
            new_marks = []
            for m in marks:
                if isinstance(m, dict) and m.get("type") == "link":
                    href = str((m.get("attrs") or {}).get("href") or "")
                    parsed = parse_createpage_url(href)
                    if parsed:
                        sk, title = parsed
                        fix = _lookup(sk, title)
                        if fix:
                            replaced += 1
                            nm = dict(m)
                            na = dict(m.get("attrs") or {})
                            na.pop("__confluenceMetadata", None)
                            na["href"] = fix["url"]
                            nm["attrs"] = na
                            new_marks.append(nm)
                            continue
                new_marks.append(m)
            new_node["marks"] = new_marks

        if "content" in node and isinstance(node["content"], list):
            new_node["content"] = [_walk(ch) for ch in node["content"]]
        return new_node

    return _walk(adf_doc), replaced


def build_scan_snapshot(pages: List[Dict[str, Any]], *, space_key: str, space_id: str = "") -> Dict[str, Any]:
    """API から取得した全ページ一覧を軽量なキャッシュ辞書へ変換する。"""
    pages_meta: List[List[str]] = []
    pages_with_refs: List[Dict[str, Any]] = []
    for p in pages:
        pid = str(p.get("id") or "")
        title = str(p.get("title") or "")
        webui = str((p.get("_links") or {}).get("webui") or "")
        pages_meta.append([pid, title, webui])

        raw_adf = ((p.get("body") or {}).get("atlas_doc_format") or {}).get("value")
        if not raw_adf or "createpage.action" not in str(raw_adf):
            continue
        try:
            adf_doc = json.loads(raw_adf) if isinstance(raw_adf, str) else raw_adf
        except Exception:
            continue
        refs = extract_adf_undefined_links(adf_doc, default_space_key=space_key)
        if refs:
            pages_with_refs.append({
                "id": pid,
                "title": title,
                "webui": webui,
                "refs": refs,
            })

    return {
        "version": CACHE_VERSION,
        "space_key": space_key,
        "space_id": space_id,
        "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "page_count": len(pages_meta),
        "pages_meta": pages_meta,
        "pages_with_createpage": pages_with_refs,
    }


def save_scan_cache(path: str, snapshot: Dict[str, Any]) -> None:
    out_dir = os.path.dirname(os.path.abspath(path))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False)
    os.replace(tmp_path, path)


def load_scan_cache(path: str, expected_space_key: str = "") -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
            return None
        if expected_space_key and str(data.get("space_key") or "").casefold() != expected_space_key.casefold():
            return None
        if not isinstance(data.get("pages_meta"), list) or not isinstance(data.get("pages_with_createpage"), list):
            return None
        return data
    except Exception:
        return None


def _resolve_next_url(base_url: str, next_link: str) -> str:
    if next_link.startswith(("http://", "https://")):
        return next_link
    base = base_url.rstrip("/")
    if base.endswith("/wiki"):
        if next_link.startswith("/wiki/"):
            return f"{base[:-5]}{next_link}"
        return f"{base}{next_link if next_link.startswith('/') else '/' + next_link}"
    return f"{base}{next_link if next_link.startswith('/') else '/' + next_link}"


def _http_request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    *,
    auth: Tuple[str, str],
    params: Optional[Dict[str, Any]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    timeout: int = 60,
    max_retries: int = 5,
    retry_statuses: Tuple[int, ...] = (429, 500, 502, 503, 504),
) -> requests.Response:
    for attempt in range(max_retries):
        res = session.request(method.upper(), url, params=params, json=json_body, auth=auth, timeout=timeout)
        if res.status_code in retry_statuses and attempt < max_retries - 1:
            ra = res.headers.get("Retry-After")
            try:
                wait_s = max(1.0, min(30.0, float(ra))) if ra else min(15.0, 2.0 ** attempt)
            except (TypeError, ValueError):
                wait_s = min(15.0, 2.0 ** attempt)
            time.sleep(wait_s)
            continue
        return res
    raise RuntimeError(f"Unexpected retry termination for {method} {url}")


def _get_space_id(session: requests.Session, base_url: str, auth: Tuple[str, str], space_key: str) -> Optional[str]:
    res = _http_request_with_retry(
        session,
        "get",
        f"{base_url}/api/v2/spaces",
        auth=auth,
        params={"keys": space_key, "limit": 5},
        timeout=30,
    )
    if res.status_code != 200:
        raise RuntimeError(f"Space lookup failed for {space_key!r}: HTTP {res.status_code} - {res.text[:200]}")
    results = (res.json() or {}).get("results") or []
    for sp in results:
        if str(sp.get("key") or "").casefold() == space_key.casefold():
            return str(sp["id"])
    return str(results[0]["id"]) if results else None


def _fetch_space_snapshot_streaming(
    session: requests.Session,
    base_url: str,
    auth: Tuple[str, str],
    space_id: str,
    *,
    space_key: str,
    max_pages: Optional[int] = None,
    page_limit: int = 250,
    progress_label: str = "",
) -> Dict[str, Any]:
    """全ページをストリーミング走査し、メモリを抑えつつ軽量スナップショットを直接構築する。"""
    pages_meta: List[List[str]] = []
    pages_with_refs: List[Dict[str, Any]] = []
    next_url: Optional[str] = f"{base_url}/api/v2/spaces/{space_id}/pages"
    first_params: Dict[str, Any] = {
        "status": "current",
        "body-format": "atlas_doc_format",
        "limit": min(250, max(1, page_limit)),
    }
    is_first = True
    seen_urls: Set[str] = set()

    while next_url and next_url not in seen_urls:
        seen_urls.add(next_url)
        res = _http_request_with_retry(
            session,
            "get",
            next_url,
            auth=auth,
            params=(first_params if is_first else None),
            timeout=60,
        )
        is_first = False
        if res.status_code != 200:
            raise RuntimeError(f"Failed to list pages for spaceId={space_id}: HTTP {res.status_code} - {res.text[:200]}")
        data = res.json() or {}
        batch = data.get("results") or []
        if not isinstance(batch, list) or not batch:
            break
        for p in batch:
            pid = str(p.get("id") or "")
            title = str(p.get("title") or "")
            webui = str((p.get("_links") or {}).get("webui") or "")
            pages_meta.append([pid, title, webui])

            raw_adf = ((p.get("body") or {}).get("atlas_doc_format") or {}).get("value")
            if raw_adf and "createpage.action" in str(raw_adf):
                try:
                    adf_doc = json.loads(raw_adf) if isinstance(raw_adf, str) else raw_adf
                    refs = extract_adf_undefined_links(adf_doc, default_space_key=space_key)
                    if refs:
                        pages_with_refs.append({
                            "id": pid,
                            "title": title,
                            "webui": webui,
                            "refs": refs,
                        })
                except Exception:
                    pass
            if max_pages and len(pages_meta) >= max_pages:
                break
        if progress_label:
            print(
                f"\r[SCAN] {progress_label}: {len(pages_meta)} ページ取得済み (createpage候補: {len(pages_with_refs)} ページ)...",
                end="",
                file=sys.stderr,
                flush=True,
            )
        if max_pages and len(pages_meta) >= max_pages:
            break
        nxt = (data.get("_links") or {}).get("next")
        next_url = _resolve_next_url(base_url, nxt) if nxt else None

    if progress_label:
        print("", file=sys.stderr)

    return {
        "version": CACHE_VERSION,
        "space_key": space_key,
        "space_id": space_id,
        "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "page_count": len(pages_meta),
        "pages_meta": pages_meta,
        "pages_with_createpage": pages_with_refs,
    }


_RE_DETAIL_PAGE_TITLE = re.compile(
    r"^(?:\[[^\]]+\]\s*)?(?P<db>.+?)\s*-\s*詳細ページ一覧(?:\s*(?:[\(（][^)）]*[\)）]|\d+/\d+))?\s*$"
)
_RE_LEADING_TEST_PREFIX = re.compile(r"^\[[^\]]+\]\s*")


def _strip_test_prefix(title: str) -> str:
    return _RE_LEADING_TEST_PREFIX.sub("", (title or "").strip()).strip()


def build_detail_page_to_parent_db_map(
    registry_paths: List[str],
    default_space_key: str = "",
) -> Dict[str, Any]:
    """registry.json の database ノードから、詳細ページ一覧の confluence_id / title / DB名 -> 親DB情報マップを構築する。"""
    by_id: Dict[str, Dict[str, str]] = {}
    by_title: Dict[str, Dict[str, str]] = {}
    db_by_base_space: Dict[Tuple[str, str], List[Dict[str, str]]] = defaultdict(list)
    db_by_base_any: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    def_sk_cf = (default_space_key or "").strip().casefold()

    for p in registry_paths:
        if not p or not os.path.isfile(p):
            continue
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            continue
        nodes = data.get("nodes")
        if not isinstance(nodes, dict):
            nodes = data.get("mapping") if isinstance(data.get("mapping"), dict) else {}
        if not isinstance(nodes, dict):
            continue
        for k, info in nodes.items():
            if not isinstance(info, dict) or str(info.get("node_type") or "") != "database":
                continue
            sk = str(info.get("space_key") or default_space_key).strip()
            db_meta = {
                "db_notion_id": str(info.get("notion_id") or k).strip(),
                "db_confluence_id": str(info.get("confluence_id") or "").strip(),
                "db_title": str(info.get("title") or info.get("raw_title") or k).strip(),
                "space_key": sk,
            }
            for raw_t in (info.get("title"), info.get("raw_title")):
                stripped_t = _strip_test_prefix(str(raw_t or ""))
                b_key = _base_cf(stripped_t)
                if b_key:
                    sk_cf = sk.casefold()
                    if not any(x["db_notion_id"] == db_meta["db_notion_id"] for x in db_by_base_space[(sk_cf, b_key)]):
                        db_by_base_space[(sk_cf, b_key)].append(db_meta)
                    if not any(x["db_notion_id"] == db_meta["db_notion_id"] for x in db_by_base_any[b_key]):
                        db_by_base_any[b_key].append(db_meta)

            first_cid = str(info.get("aggregated_detail_page_id") or "").strip()
            if first_cid:
                by_id[first_cid] = db_meta
            first_title = str(info.get("aggregated_detail_page_title") or "").strip()
            if first_title:
                by_title[_norm_cf(first_title)] = db_meta
                by_title[_norm_cf(_strip_test_prefix(first_title))] = db_meta
            for pm in (info.get("aggregated_detail_pages") or []):
                if not isinstance(pm, dict):
                    continue
                pcid = str(pm.get("confluence_id") or "").strip()
                if pcid:
                    by_id[pcid] = db_meta
                ptitle = str(pm.get("title") or "").strip()
                if ptitle:
                    by_title[_norm_cf(ptitle)] = db_meta
                    by_title[_norm_cf(_strip_test_prefix(ptitle))] = db_meta
    return {
        "by_id": by_id,
        "by_title": by_title,
        "db_by_base_space": dict(db_by_base_space),
        "db_by_base_any": dict(db_by_base_any),
        "default_space_key_cf": def_sk_cf,
    }


def _normalize_group_notion_id(raw_id: Any) -> str:
    s = str(raw_id or "").strip().lower()
    for suf in ("__details", "__wrapper", "__subpages"):
        if s.endswith(suf):
            s = s[: -len(suf)]
            break
    s = re.sub(r"__details_\d+$", "", s)
    return s.replace("-", "").strip()


def _resolve_allowed_groups_for_space(proj_dir: str, env: str, space_key: str) -> Optional[Set[str]]:
    """groups.csv + project.json から指定スペースに属する group_id 集合を返す（未構成なら None）。"""
    sk_cf = (space_key or "").strip().casefold()
    if not sk_cf or not proj_dir:
        return None
    groups_path = os.path.join(proj_dir, "groups.csv")
    if not os.path.isfile(groups_path):
        return None
    default_sk = ""
    cfg_path = os.path.join(proj_dir, "project.json")
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f) or {}
            default_sk = str(((cfg.get("environments") or {}).get(env) or {}).get("confluence_space_key") or "").strip()
        except Exception:
            default_sk = ""
    col = "test_confluence_space_key" if env == "test" else "confluence_space_key"
    allowed: Set[str] = set()
    try:
        with open(groups_path, "r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                gid = str((row or {}).get("group_id") or "").strip()
                if not gid:
                    continue
                g_sk = str((row or {}).get(col) or default_sk or "").strip().casefold()
                if g_sk == sk_cf:
                    allowed.add(gid)
    except Exception:
        return None
    return allowed or None


def build_node_to_group_map(
    proj_dir: str,
    env: str = "prod",
    space_key: str = "",
) -> Dict[str, Any]:
    """snapshots / db_triage.csv / run_manifest.json から confluence_id / notion_id -> group_id マップを構築する。
    優先度: snapshots (グループ自ツリー由来で最も正確) > db_triage.csv (skip/consolidate除外・スペース一致限定) > run_manifest.json (auto-split再開で他グループ混入し得るため最終フォールバック)。
    """
    import glob as _glob

    snap_by_cid: Dict[str, str] = {}
    snap_by_nid: Dict[str, str] = {}
    triage_by_nid: Dict[str, Set[str]] = defaultdict(set)
    manifest_by_cid: Dict[str, str] = {}
    manifest_by_nid: Dict[str, str] = {}
    if not proj_dir or not os.path.isdir(proj_dir):
        return {
            "snap_by_cid": snap_by_cid,
            "snap_by_nid": snap_by_nid,
            "triage_by_nid": {},
            "manifest_by_cid": manifest_by_cid,
            "manifest_by_nid": manifest_by_nid,
        }

    allowed_groups = _resolve_allowed_groups_for_space(proj_dir, env, space_key)

    def _is_allowed(gid: str) -> bool:
        return bool(gid) and (allowed_groups is None or gid in allowed_groups)

    # 1. snapshots（各グループの Notion ツリー走査から生成されるため他グループ混入なし）
    snaps_dir = os.path.join(proj_dir, env, "snapshots")
    if os.path.isdir(snaps_dir):
        for sp in sorted(_glob.glob(os.path.join(snaps_dir, "*.json"))):
            base = os.path.basename(sp)
            m_g = re.match(r"^(?P<gid>.+?)_(?:pre|final)_snapshot\.json$", base)
            gid = m_g.group("gid").strip() if m_g else ""
            if not _is_allowed(gid):
                continue
            try:
                with open(sp, "r", encoding="utf-8") as f:
                    sdata = json.load(f) or {}
            except Exception:
                continue
            raw_nodes = sdata.get("nodes")
            if isinstance(raw_nodes, dict):
                items_iter = raw_nodes.items()
            elif isinstance(raw_nodes, list):
                items_iter = [(None, n) for n in raw_nodes]
            else:
                items_iter = []
            for raw_k, node in items_iter:
                if not isinstance(node, dict):
                    continue
                cid = str(node.get("confluence_id") or "").strip()
                if cid:
                    snap_by_cid[cid] = gid
                nid = _normalize_group_notion_id(node.get("notion_id") or node.get("id") or raw_k)
                if nid:
                    snap_by_nid[nid] = gid

    # 2. db_triage.csv（各グループの Notion ツリー由来: skip/consolidate除外、複数候補は集合保持）
    triage_dir = os.path.join(proj_dir, "triage")
    if os.path.isdir(triage_dir):
        for tp in sorted(_glob.glob(os.path.join(triage_dir, "*_db_triage.csv"))):
            base = os.path.basename(tp)
            gid = base[: -len("_db_triage.csv")].strip()
            if not _is_allowed(gid):
                continue
            try:
                with open(tp, "r", encoding="utf-8-sig", newline="") as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        mode = str((row or {}).get("migration_mode") or "").strip().lower()
                        if mode in ("skip", "consolidate", "external"):
                            continue
                        raw_id = _normalize_group_notion_id((row or {}).get("db_id"))
                        if raw_id:
                            triage_by_nid[raw_id].add(gid)
            except Exception:
                continue

    # 3. run_manifest.json（最終フォールバック: auto-split再開で他グループノードが混入し得るため優先度最低）
    runs_dir = os.path.join(proj_dir, env, "runs")
    if os.path.isdir(runs_dir):
        manifest_entries: List[Tuple[str, Dict[str, Any]]] = []
        for mp in sorted(_glob.glob(os.path.join(runs_dir, "*", "run_manifest.json"))):
            try:
                with open(mp, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            sort_key = str(data.get("executed_at") or os.path.basename(os.path.dirname(mp)))
            manifest_entries.append((sort_key, data))
        manifest_entries.sort(key=lambda kv: kv[0])
        for _sk, data in manifest_entries:
            gid = str(data.get("group_id") or "").strip()
            if not _is_allowed(gid):
                continue
            for node in (data.get("created_nodes") or []):
                if not isinstance(node, dict):
                    continue
                cid = str(node.get("confluence_id") or "").strip()
                if cid and cid not in manifest_by_cid:
                    manifest_by_cid[cid] = gid
                nid = _normalize_group_notion_id(node.get("notion_id"))
                if nid and nid not in manifest_by_nid:
                    manifest_by_nid[nid] = gid

    return {
        "snap_by_cid": snap_by_cid,
        "snap_by_nid": snap_by_nid,
        "triage_by_nid": dict(triage_by_nid),
        "manifest_by_cid": manifest_by_cid,
        "manifest_by_nid": manifest_by_nid,
    }


def aggregate_findings_by_parent_db(
    findings: List[Dict[str, Any]],
    detail_to_db_map: Dict[str, Any],
    node_to_group_map: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """有効な UNDEFINED リンク一覧を詳細ページ一覧の親DB単位に集約して返す。"""
    by_id = detail_to_db_map.get("by_id") or {}
    by_title = detail_to_db_map.get("by_title") or {}
    db_by_base_space = detail_to_db_map.get("db_by_base_space") or {}
    db_by_base_any = detail_to_db_map.get("db_by_base_any") or {}
    def_sk_cf = str(detail_to_db_map.get("default_space_key_cf") or "")
    snap_by_cid = (node_to_group_map or {}).get("snap_by_cid") or {}
    snap_by_nid = (node_to_group_map or {}).get("snap_by_nid") or {}
    triage_by_nid = (node_to_group_map or {}).get("triage_by_nid") or {}
    manifest_by_cid = (node_to_group_map or {}).get("manifest_by_cid") or {}
    manifest_by_nid = (node_to_group_map or {}).get("manifest_by_nid") or {}
    buckets: Dict[Tuple[bool, str, str], Dict[str, Any]] = {}

    for r in findings:
        cls_name = str(r.get("classification") or "")
        if cls_name.startswith("FALSE_POSITIVE_"):
            continue
        src_id = str(r.get("source_id") or "").strip()
        src_title = str(r.get("source_title") or "").strip()
        stripped_src = _strip_test_prefix(src_title)
        meta = by_id.get(src_id) or by_title.get(_norm_cf(src_title)) or by_title.get(_norm_cf(stripped_src))
        if not meta:
            m_det = _RE_DETAIL_PAGE_TITLE.match(src_title)
            if m_det:
                inferred_db = m_det.group("db").strip()
                b_key = _base_cf(inferred_db)
                cands = db_by_base_space.get((def_sk_cf, b_key)) if def_sk_cf else None
                if not cands:
                    cands = db_by_base_any.get(b_key)
                if cands and len(cands) == 1:
                    meta = cands[0]
        if meta:
            is_other = False
            key = (False, meta["db_notion_id"] or meta["db_title"], meta["db_confluence_id"])
            db_title = meta["db_title"]
            db_notion_id = meta["db_notion_id"]
            db_conf_id = meta["db_confluence_id"]
        else:
            m_det = _RE_DETAIL_PAGE_TITLE.match(src_title)
            if m_det:
                inferred_db = m_det.group("db").strip()
                is_other = False
                key = (False, f"__title__:{_norm_cf(inferred_db)}", "")
                db_title = inferred_db
                db_notion_id = ""
                db_conf_id = ""
            else:
                is_other = True
                key = (True, "__other__", "")
                db_title = "(非詳細ページ / その他)"
                db_notion_id = ""
                db_conf_id = ""

        b = buckets.get(key)
        if b is None:
            b = {
                "is_other": is_other,
                "db_title": db_title,
                "db_notion_id": db_notion_id,
                "db_confluence_id": db_conf_id,
                "group_ids": set(),
                "total_links": 0,
                "total_occurrences": 0,
                "source_pages": {},
                "counts_by_cls": defaultdict(int),
                "target_counts": defaultdict(int),
            }
            buckets[key] = b
        norm_db_nid = _normalize_group_notion_id(db_notion_id) if db_notion_id else ""
        gid_snap = (
            (snap_by_nid.get(norm_db_nid) if norm_db_nid else None)
            or (snap_by_cid.get(db_conf_id) if db_conf_id else None)
            or snap_by_cid.get(src_id)
        )
        if gid_snap:
            b["group_ids"].add(gid_snap)
        elif norm_db_nid and triage_by_nid.get(norm_db_nid):
            b["group_ids"].update(triage_by_nid[norm_db_nid])
        else:
            gid_man = (
                (manifest_by_nid.get(norm_db_nid) if norm_db_nid else None)
                or (manifest_by_cid.get(db_conf_id) if db_conf_id else None)
                or manifest_by_cid.get(src_id)
            )
            if gid_man:
                b["group_ids"].add(gid_man)
        b["total_links"] += 1
        b["total_occurrences"] += int(r.get("count") or 1)
        if src_id:
            b["source_pages"][src_id] = src_title
        b["counts_by_cls"][cls_name] += 1
        tgt_label = str(r.get("target_title") or "").strip() or "(empty)"
        b["target_counts"][tgt_label] += int(r.get("count") or 1)

    rows: List[Dict[str, Any]] = []
    for b in buckets.values():
        sample_targets = [
            f"{t!r}(x{cnt})"
            for t, cnt in sorted(b["target_counts"].items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        ]
        rows.append({
            "is_other": b["is_other"],
            "db_title": b["db_title"],
            "db_notion_id": b["db_notion_id"],
            "db_confluence_id": b["db_confluence_id"],
            "group_ids": sorted(b["group_ids"]),
            "total_links": b["total_links"],
            "total_occurrences": b["total_occurrences"],
            "source_page_count": len(b["source_pages"]),
            "counts_by_cls": dict(b["counts_by_cls"]),
            "sample_targets": sample_targets,
        })
    rows.sort(key=lambda x: (x["is_other"], -x["total_links"], -x["total_occurrences"], x["db_title"]))
    return rows


def load_registry_entries(paths: List[str], default_space_key: str = "") -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    seen_keys: Set[Tuple[str, str]] = set()
    for path in paths:
        if not path:
            continue
        if not os.path.exists(path):
            raise FileNotFoundError(f"レジストリが見つかりません: {path}")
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
            sk = str(info.get("space_key") or top_sk or "").strip()
            nid = str(info.get("notion_id") or key)
            dedup_k = (nid, cid)
            if dedup_k in seen_keys:
                continue
            seen_keys.add(dedup_k)
            entries.append({
                "notion_id": nid,
                "confluence_id": cid,
                "title": str(info.get("title") or "").strip(),
                "raw_title": str(info.get("raw_title") or info.get("title") or "").strip(),
                "space_key": sk,
                "node_type": str(info.get("node_type") or "page").strip(),
                "url": url,
                "is_agg": _is_aggregated_entry(info),
                "aggregated_page_title": str(info.get("aggregated_page_title") or "").strip(),
                "wrapper_page_id": str(info.get("wrapper_page_id") or "").strip(),
            })
    return entries


def classify_snapshot_undefined_links(
    snapshot: Dict[str, Any],
    *,
    space_key: str,
    web_base_url: str,
    registry_entries: Optional[List[Dict[str, Any]]] = None,
    verify_page_exists: Optional[Callable[[str], bool]] = None,
    verify_database_exists: Optional[Callable[[str], bool]] = None,
    fetch_view_html: Optional[Callable[[str], Optional[str]]] = None,
) -> List[Dict[str, Any]]:
    """軽量スナップショットから UNDEFINED リンクを分類し、誤検知（実在/view解決済み）を除外する。"""
    live_pages_by_id: Dict[str, str] = {}
    live_titles_cf: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    live_titles_by_base: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    for row in snapshot.get("pages_meta") or []:
        if len(row) < 2:
            continue
        pid = str(row[0] or "")
        title = str(row[1] or "").strip()
        if pid:
            live_pages_by_id[pid] = title
        if title:
            live_titles_cf[_norm_cf(title)].append({"id": pid, "title": title})
            live_titles_by_base[_base_cf(title)].append({"id": pid, "title": title})

    reg_entries = registry_entries or []
    reg_by_space_raw: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    reg_by_space_title: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    reg_by_space_base: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    reg_by_all_raw: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    reg_by_all_title: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for e in reg_entries:
        if e["node_type"] not in ("page", "database_row", "database"):
            continue
        sk_cf = e["space_key"].casefold() if e["space_key"] else space_key.casefold()
        if e["raw_title"]:
            nr = _norm_cf(e["raw_title"])
            reg_by_space_raw[(sk_cf, nr)].append(e)
            reg_by_space_base[(sk_cf, _base_cf(e["raw_title"]))].append(e)
            reg_by_all_raw[nr].append(e)
        if e["title"]:
            nt = _norm_cf(e["title"])
            reg_by_space_title[(sk_cf, nt)].append(e)
            reg_by_all_title[nt].append(e)
            stripped_db = _RE_DB_SUFFIX.sub("", e["title"]).strip()
            if stripped_db and stripped_db != e["title"]:
                ns = _norm_cf(stripped_db)
                reg_by_space_title[(sk_cf, ns)].append(e)
                reg_by_all_title[ns].append(e)
            reg_by_space_base[(sk_cf, _base_cf(e["title"]))].append(e)

    exists_cache: Dict[Tuple[str, str], bool] = {}

    def _check_exists(target_sk: str, cid: str, node_type: str = "page") -> bool:
        if not cid:
            return False
        is_db = node_type == "database"
        if not is_db and target_sk.casefold() == space_key.casefold() and cid in live_pages_by_id:
            return True
        ck = ("db" if is_db else "page", cid)
        if ck in exists_cache:
            return exists_cache[ck]
        verifier = verify_database_exists if is_db else verify_page_exists
        if verifier is not None:
            ok = bool(verifier(cid))
            exists_cache[ck] = ok
            return ok
        if is_db:
            return True
        return target_sk.casefold() == space_key.casefold() and cid in live_pages_by_id

    def _dedup_entries(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen: Set[Tuple[str, str, str, bool]] = set()
        for it in items:
            k = (it["node_type"], it["confluence_id"], it["title"], it["is_agg"])
            if k not in seen:
                seen.add(k)
                out.append(it)
        return out

    findings: List[Dict[str, Any]] = []
    for p in snapshot.get("pages_with_createpage") or []:
        src_id = str(p.get("id") or "")
        src_title = str(p.get("title") or "")
        webui = str(p.get("webui") or "")
        src_url = f"{web_base_url}{webui}" if (web_base_url and webui) else (
            f"{web_base_url}/spaces/{space_key}/pages/{src_id}" if (web_base_url and src_id) else ""
        )
        refs = p.get("refs") or []
        if not refs:
            continue

        grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for ref in refs:
            gk = (ref.get("space_key") or space_key, ref.get("title") or "")
            if not gk[1]:
                continue
            slot = grouped.setdefault(gk, {"count": 0, "kinds": set(), "sample_raw_url": ref.get("raw_url") or ""})
            slot["count"] += 1
            slot["kinds"].add(str(ref.get("kind") or ""))

        for (tgt_sk, tgt_title), meta in grouped.items():
            sk_cf = tgt_sk.casefold()
            t_cf = _norm_cf(tgt_title)
            is_same_space = sk_cf == space_key.casefold()

            exact_live_matches = live_titles_cf.get(t_cf, []) if is_same_space else []
            if exact_live_matches:
                c_desc = "; ".join(f"live:{m['id']}({m['title']})" for m in exact_live_matches[:5])
                findings.append({
                    "classification": "FALSE_POSITIVE_EXISTS_LIVE",
                    "source_id": src_id,
                    "source_title": src_title,
                    "source_url": src_url,
                    "target_space_key": tgt_sk,
                    "target_title": tgt_title,
                    "count": meta["count"],
                    "adf_node_types": ",".join(sorted(meta["kinds"])),
                    "fix_mode": "",
                    "fix_url": "",
                    "fix_target_title": "",
                    "same_title_match": "yes",
                    "candidates": c_desc,
                    "note": "同一タイトルの現行ページが同スペースに実在するため除外",
                    "sample_raw_url": meta["sample_raw_url"],
                    "applied": "",
                })
                continue

            raw_hits = reg_by_space_raw.get((sk_cf, t_cf), [])
            title_hits = reg_by_space_title.get((sk_cf, t_cf), [])
            all_hits = _dedup_entries(raw_hits + title_hits)
            cross_space_fallback = False
            if not all_hits:
                cross_hits = _dedup_entries(
                    [
                        h for h in (reg_by_all_raw.get(t_cf, []) + reg_by_all_title.get(t_cf, []))
                        if (h["space_key"] or space_key).casefold() != sk_cf
                    ]
                )
                if cross_hits:
                    all_hits = cross_hits
                    cross_space_fallback = True

            standalone_hits = [
                h for h in all_hits
                if h["node_type"] in ("page", "database_row")
                and not h["is_agg"]
                and h["confluence_id"]
                and _check_exists(h["space_key"] or tgt_sk, h["confluence_id"], "page")
            ]
            agg_hits = [h for h in all_hits if h["is_agg"] and h["url"] and "#" in h["url"]]
            db_hits = [
                h for h in all_hits
                if h["node_type"] == "database"
                and h["confluence_id"]
                and _check_exists(h["space_key"] or tgt_sk, h["confluence_id"], "database")
            ]

            live_suffix_cands = (
                [c for c in live_titles_by_base.get(_base_cf(tgt_title), []) if _norm_cf(c["title"]) != t_cf]
                if is_same_space
                else []
            )
            base_reg_hits = _dedup_entries(reg_by_space_base.get((sk_cf, _base_cf(tgt_title)), [])) if not all_hits else []

            classification = "NOT_FOUND"
            fix_url = ""
            fix_target_title = ""
            fix_mode = ""
            same_title_match = "no"
            note_parts: List[str] = []
            cand_desc: List[str] = []

            if len(standalone_hits) == 1 and len(agg_hits) == 0 and len(db_hits) == 0:
                h = standalone_hits[0]
                eff_sk = h["space_key"] or tgt_sk
                classification = "AUTO_FIX_PAGE"
                fix_url = f"{web_base_url}/spaces/{eff_sk}/pages/{h['confluence_id']}"
                fix_target_title = h["title"]
                fix_mode = "page"
                same_title_match = "yes" if _norm_cf(h["title"]) == t_cf else "no"
                note_parts.append(f"レジストリ一意一致({h['node_type']}): pageId={h['confluence_id']} ({h['title']!r})")
                if cross_space_fallback:
                    note_parts.append(f"CROSS_SPACE:{eff_sk}")
                if same_title_match == "yes":
                    note_parts.append("WARN:target_titleと同一タイトル")
            elif len(standalone_hits) == 0 and len(agg_hits) == 1 and len(db_hits) == 0:
                h = agg_hits[0]
                eff_sk = h["space_key"] or tgt_sk
                classification = "AUTO_FIX_AGG_ROW"
                fix_url = h["url"]
                fix_target_title = h["title"]
                fix_mode = "agg_row"
                note_parts.append(f"集約DB行一意一致: {h['aggregated_page_title'] or h['confluence_id']}")
                if cross_space_fallback:
                    note_parts.append(f"CROSS_SPACE:{eff_sk}")
            elif len(standalone_hits) == 0 and len(agg_hits) == 0 and len(db_hits) == 1:
                h = db_hits[0]
                eff_sk = h["space_key"] or tgt_sk
                classification = "AUTO_FIX_DATABASE"
                wrapper_id = str(h.get("wrapper_page_id") or "").strip()
                if wrapper_id and _check_exists(eff_sk, wrapper_id, "page"):
                    fix_url = f"{web_base_url}/spaces/{eff_sk}/pages/{wrapper_id}"
                    note_parts.append(f"DB一意一致(ラッパーページ優先): pageId={wrapper_id}, dbId={h['confluence_id']} ({h['title']!r})")
                else:
                    fix_url = h["url"] or f"{web_base_url}/spaces/{eff_sk}/database/{h['confluence_id']}"
                    note_parts.append(f"DB一意一致: dbId={h['confluence_id']} ({h['title']!r})")
                if cross_space_fallback:
                    note_parts.append(f"CROSS_SPACE:{eff_sk}")
                fix_target_title = h["title"]
                fix_mode = "database"
            elif len(standalone_hits) + len(agg_hits) + len(db_hits) >= 2:
                classification = "AMBIGUOUS"
                for h in standalone_hits[:5]:
                    cand_desc.append(f"{h['node_type']}:{h['confluence_id']}({h['title']})")
                for h in agg_hits[:5]:
                    cand_desc.append(f"agg:{h['confluence_id']}({h['title']})")
                for h in db_hits[:5]:
                    cand_desc.append(f"db:{h['confluence_id']}({h['title']})")
                note_parts.append(f"複数候補(独立={len(standalone_hits)}, 集約={len(agg_hits)}, DB={len(db_hits)})のため要redo/確認")
            else:
                if len(base_reg_hits) == 1:
                    bh = base_reg_hits[0]
                    classification = "CANDIDATE_REGISTRY_BASE"
                    cand_desc.append(f"{'agg' if bh['is_agg'] else bh['node_type']}:{bh['confluence_id']}({bh['title']})")
                    note_parts.append("レジストリのベース名((2)/(DB)等除去)一致が1件")
                elif len(base_reg_hits) >= 2:
                    classification = "AMBIGUOUS"
                    for bh in base_reg_hits[:5]:
                        cand_desc.append(f"{'agg' if bh['is_agg'] else bh['node_type']}:{bh['confluence_id']}({bh['title']})")
                    note_parts.append(f"レジストリのベース名一致が{len(base_reg_hits)}件")
                elif len(live_suffix_cands) == 1:
                    classification = "CANDIDATE_LIVE_ONLY"
                    c = live_suffix_cands[0]
                    cand_desc.append(f"live:{c['id']}({c['title']})")
                    note_parts.append("レジストリ未一致・同スペースベース名一致が1件")
                elif len(live_suffix_cands) >= 2:
                    classification = "AMBIGUOUS"
                    for c in live_suffix_cands[:5]:
                        cand_desc.append(f"live:{c['id']}({c['title']})")
                    note_parts.append(f"同スペースベース名一致が{len(live_suffix_cands)}件")
                elif all_hits:
                    stale_cands = [f"{'agg' if h['is_agg'] else h['node_type']}:{h['confluence_id']}({h['title']})" for h in all_hits[:5]]
                    cand_desc.extend(stale_cands)
                    note_parts.append("レジストリ記録ありだがConfluence実在確認不可/URL不足")

            findings.append({
                "classification": classification,
                "source_id": src_id,
                "source_title": src_title,
                "source_url": src_url,
                "target_space_key": tgt_sk,
                "target_title": tgt_title,
                "count": meta["count"],
                "adf_node_types": ",".join(sorted(meta["kinds"])),
                "fix_mode": fix_mode,
                "fix_url": fix_url,
                "fix_target_title": fix_target_title,
                "same_title_match": same_title_match,
                "candidates": "; ".join(cand_desc),
                "note": " / ".join(note_parts),
                "sample_raw_url": meta["sample_raw_url"],
                "applied": "",
            })

    # オプション: view HTML で createlink が本当に描画されているか検証（AUTO_FIX_* 対象）
    if fetch_view_html is not None:
        src_ids_to_verify = sorted({
            r["source_id"]
            for r in findings
            if r["classification"] in ("AUTO_FIX_PAGE", "AUTO_FIX_DATABASE", "AUTO_FIX_AGG_ROW") and r["source_id"]
        })
        view_createlinks_by_src: Dict[str, Optional[Set[Tuple[str, str]]]] = {}
        for idx, sid in enumerate(src_ids_to_verify, start=1):
            if len(src_ids_to_verify) >= 10 and (idx == 1 or idx % 20 == 0 or idx == len(src_ids_to_verify)):
                print(
                    f"\r[VERIFY-VIEW] {idx}/{len(src_ids_to_verify)} ページ確認中...",
                    end="",
                    file=sys.stderr,
                    flush=True,
                )
            vhtml = fetch_view_html(sid)
            view_createlinks_by_src[sid] = (
                extract_view_createlinks(vhtml, default_space_key=space_key)
                if vhtml is not None
                else None
            )
        if len(src_ids_to_verify) >= 10:
            print("", file=sys.stderr)

        for r in findings:
            if r["classification"] not in ("AUTO_FIX_PAGE", "AUTO_FIX_DATABASE", "AUTO_FIX_AGG_ROW"):
                continue
            cl_set = view_createlinks_by_src.get(r["source_id"])
            if cl_set is None:
                continue
            key = (r["target_space_key"].casefold(), _norm_cf(r["target_title"]))
            if key not in cl_set:
                r["classification"] = "FALSE_POSITIVE_VIEW_OK"
                r["fix_mode"] = ""
                r["fix_url"] = ""
                r["note"] = f"view描画上でcreatelinkなし(解決済み/誤検知のため除外) | {r['note']}"

    cls_order = {
        "AUTO_FIX_PAGE": 0,
        "AUTO_FIX_DATABASE": 1,
        "AUTO_FIX_AGG_ROW": 2,
        "AMBIGUOUS": 3,
        "CANDIDATE_REGISTRY_BASE": 4,
        "CANDIDATE_LIVE_ONLY": 5,
        "NOT_FOUND": 6,
        "FALSE_POSITIVE_EXISTS_LIVE": 7,
        "FALSE_POSITIVE_VIEW_OK": 8,
    }
    findings.sort(
        key=lambda r: (
            cls_order.get(r["classification"], 9),
            r["target_space_key"],
            r["target_title"].casefold(),
            r["source_title"].casefold(),
        )
    )
    return findings


def classify_and_collect_undefined_links(
    pages: List[Dict[str, Any]],
    *,
    space_key: str,
    web_base_url: str,
    registry_entries: Optional[List[Dict[str, Any]]] = None,
    verify_page_exists: Optional[Callable[[str], bool]] = None,
    verify_database_exists: Optional[Callable[[str], bool]] = None,
    fetch_view_html: Optional[Callable[[str], Optional[str]]] = None,
) -> List[Dict[str, Any]]:
    """テスト・直接呼び出し互換ヘルパー: pages 一覧からスナップショットを作って分類する。"""
    snapshot = build_scan_snapshot(pages, space_key=space_key)
    return classify_snapshot_undefined_links(
        snapshot,
        space_key=space_key,
        web_base_url=web_base_url,
        registry_entries=registry_entries,
        verify_page_exists=verify_page_exists,
        verify_database_exists=verify_database_exists,
        fetch_view_html=fetch_view_html,
    )


def apply_fixes(
    session: requests.Session,
    base_url: str,
    auth: Tuple[str, str],
    space_key: str,
    findings: List[Dict[str, Any]],
) -> Tuple[int, int]:
    """AUTO_FIX_PAGE / AUTO_FIX_DATABASE / AUTO_FIX_AGG_ROW を最新 version で安全に ADF PUT 更新する。"""
    by_page: Dict[str, Dict[Tuple[str, str], Dict[str, str]]] = defaultdict(dict)
    rows_by_page: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in findings:
        if r["classification"] in ("AUTO_FIX_PAGE", "AUTO_FIX_DATABASE", "AUTO_FIX_AGG_ROW") and r.get("fix_url"):
            key = (r["target_space_key"].casefold(), _norm_cf(r["target_title"]))
            by_page[r["source_id"]][key] = {
                "url": r["fix_url"],
                "label": r["target_title"],
                "mode": r["fix_mode"] or "page",
            }
            rows_by_page[r["source_id"]].append(r)

    updated_pages = 0
    failed_pages = 0
    for pid, fix_map in by_page.items():
        ok = False
        last_err = ""
        for _attempt in range(3):
            get_res = _http_request_with_retry(
                session,
                "get",
                f"{base_url}/api/v2/pages/{pid}",
                auth=auth,
                params={"body-format": "atlas_doc_format"},
                timeout=30,
            )
            if get_res.status_code != 200:
                last_err = f"GET HTTP {get_res.status_code}"
                break
            pdata = get_res.json() or {}
            ver = int(((pdata.get("version") or {}).get("number")) or 1)
            title = str(pdata.get("title") or "")
            raw_adf = ((pdata.get("body") or {}).get("atlas_doc_format") or {}).get("value") or "{}"
            adf_doc = json.loads(raw_adf) if isinstance(raw_adf, str) else raw_adf
            patched_doc, replaced_cnt = patch_adf_undefined_links(adf_doc, fix_map, default_space_key=space_key)
            if replaced_cnt == 0:
                ok = True
                for r in rows_by_page[pid]:
                    r["applied"] = "skipped_already_fixed"
                break
            put_res = _http_request_with_retry(
                session,
                "put",
                f"{base_url}/api/v2/pages/{pid}",
                auth=auth,
                json_body={
                    "id": pid,
                    "status": "current",
                    "title": title,
                    "body": {
                        "representation": "atlas_doc_format",
                        "value": json.dumps(patched_doc, ensure_ascii=False),
                    },
                    "version": {"number": ver + 1},
                },
                timeout=60,
            )
            if put_res.status_code == 200:
                ok = True
                updated_pages += 1
                for r in rows_by_page[pid]:
                    r["applied"] = f"updated(v{ver + 1})"
                print(f"[UPDATED] [{title}] (ID:{pid}, v{ver + 1}, 置換={replaced_cnt}箇所)")
                break
            if put_res.status_code == 409:
                time.sleep(1.0)
                continue
            last_err = f"PUT HTTP {put_res.status_code} - {put_res.text[:200]}"
            break

        if not ok:
            failed_pages += 1
            for r in rows_by_page[pid]:
                r["applied"] = f"error:{last_err}"
            print(f"[ERROR] page {pid} 更新失敗: {last_err}", file=sys.stderr)

    return updated_pages, failed_pages


def _normalize_space_keys(raw_keys: List[str], env_default: str = "") -> List[str]:
    out: List[str] = []
    for raw in raw_keys:
        for part in str(raw or "").split(","):
            sk = part.strip()
            if sk and sk not in out:
                out.append(sk)
    if not out and env_default:
        out.append(env_default.strip())
    return out


def main(argv: Optional[List[str]] = None) -> int:
    from dotenv import load_dotenv

    load_dotenv(".env")
    parser = argparse.ArgumentParser(
        description="Confluence スペース内の UNDEFINED リンクを ADF ベースで検出し、キャッシュ再利用・誤検知除外の上で一覧化します。"
    )
    parser.add_argument("project_id", nargs="?", default="", help="プロジェクト ID またはディレクトリパス（--registry のみ指定時は省略可）")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ（既定: projects）")
    parser.add_argument("--space-key", action="append", default=[], help="対象スペースキー（複数指定またはカンマ区切り可。省略時はプロジェクト内の全スペース）")
    parser.add_argument("--registry", action="append", default=[], help="registry.json パス（複数指定可）")
    parser.add_argument("--env", choices=("test", "prod"), default="prod", help="対象環境（既定: prod）")
    parser.add_argument("--cache", default="", help="軽量スキャンキャッシュ JSON パス（単一スペース時・project_id 指定時は自動設定）")
    parser.add_argument("--refresh-cache", action="store_true", help="既存キャッシュを無視して Confluence API から再取得・上書きする")
    parser.add_argument("--no-cache", action="store_true", help="キャッシュの読み書きを行わない")
    parser.add_argument("--verify-view", action="store_true", help="AUTO_FIX_* 候補のリンク元ページを body-format=view で再検証する")
    parser.add_argument("--group-by-db", action="store_true", help="詳細ページ一覧の親DBごとに UNDEFINED リンクを集約して一覧表示する")
    parser.add_argument("--csv", default="", help="結果を出力する CSV ファイルパス")
    parser.add_argument("--max-pages", type=int, default=0, help="デバッグ用: スキャンする最大ページ数（0=全件）")
    parser.add_argument("--apply", action="store_true", help="[廃止] 誤リンク防止のため resolve_undefined_links_via_notion.py --apply へ統合済み（指定時は案内して終了）")
    args = parser.parse_args(argv)

    norm_sks = _normalize_space_keys(args.space_key)
    if args.apply:
        proj_arg = f" {args.project_id}" if args.project_id else ""
        env_arg = f" --env {args.env}" if args.project_id else ""
        sk_arg = "".join(f" --space-key {sk}" for sk in norm_sks)
        csv_arg = f" --csv {args.csv}" if args.csv else ""
        print(
            "[ERROR] list_undefined_links.py の --apply は、タイトル一致のみによる誤リンク"
            "（移行対象外ページが同名ページ/集約行へ接続される問題）を防ぐため廃止されました。\n"
            "代わりに Notion 裏取り・行アンカースコープ対応の scripts/resolve_undefined_links_via_notion.py を使用してください:\n"
            f"  .venv/bin/python scripts/resolve_undefined_links_via_notion.py{proj_arg}{env_arg}{sk_arg} --apply{csv_arg}",
            file=sys.stderr,
        )
        return 2

    reg_paths: List[str] = list(args.registry)
    proj_dir = ""
    if args.project_id:
        proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
        p = os.path.join(proj_dir, args.env, "registry.json")
        if p not in reg_paths:
            reg_paths.append(p)

    space_keys = list(norm_sks)
    if not space_keys and proj_dir:
        space_keys = get_project_space_keys(proj_dir, env=args.env)
    if not space_keys:
        space_keys = _normalize_space_keys([], os.environ.get("CONFLUENCE_SPACE_KEY", ""))
    if not space_keys:
        parser.error("--space-key を指定するか、プロジェクト設定（project.json / groups.csv）または .env に CONFLUENCE_SPACE_KEY を設定してください。")

    base_url = (os.environ.get("CONFLUENCE_API_URL") or os.environ.get("CONFLUENCE_URL") or "").strip().rstrip("/")
    web_base_url = (os.environ.get("CONFLUENCE_URL") or base_url).strip().rstrip("/")
    if base_url and not base_url.endswith("/wiki"):
        base_url = f"{base_url}/wiki"
    if web_base_url and not web_base_url.endswith("/wiki"):
        web_base_url = f"{web_base_url}/wiki"
    username = (os.environ.get("CONFLUENCE_USERNAME") or os.environ.get("CONFLUENCE_SCOPED_USERNAME") or "").strip()
    token = (os.environ.get("CONFLUENCE_API_TOKEN") or os.environ.get("CONFLUENCE_SCOPED_API_TOKEN") or "").strip()
    if not (base_url and username and token):
        raise RuntimeError(
            "Confluence 認証情報が .env に見つかりません "
            "(CONFLUENCE_URL / CONFLUENCE_USERNAME / CONFLUENCE_API_TOKEN)。"
        )

    auth = (username, token)
    session = requests.Session()

    reg_entries = load_registry_entries(reg_paths, default_space_key=space_keys[0]) if reg_paths else []
    if reg_paths:
        print(f"[INFO] レジストリ読み込み: {len(reg_entries)} 件 ({', '.join(reg_paths)})", file=sys.stderr)

    def _verify_page_exists(cid: str) -> bool:
        r = _http_request_with_retry(
            session,
            "get",
            f"{base_url}/api/v2/pages/{cid}",
            auth=auth,
            timeout=20,
        )
        if r.status_code != 200:
            return False
        return str((r.json() or {}).get("status") or "").lower() == "current"

    def _verify_database_exists(cid: str) -> bool:
        r = _http_request_with_retry(
            session,
            "get",
            f"{base_url}/api/v2/databases/{cid}",
            auth=auth,
            timeout=20,
        )
        if r.status_code != 200:
            return False
        return str((r.json() or {}).get("status") or "current").lower() == "current"

    def _fetch_view_html(pid: str) -> Optional[str]:
        r = _http_request_with_retry(
            session,
            "get",
            f"{base_url}/api/v2/pages/{pid}",
            auth=auth,
            params={"body-format": "view"},
            timeout=30,
        )
        if r.status_code != 200:
            return None
        return str(((r.json() or {}).get("body") or {}).get("view", {}).get("value") or "")

    do_verify_view = bool(args.verify_view)
    all_csv_rows: List[Dict[str, Any]] = []
    multi_space = len(space_keys) > 1
    if multi_space:
        print(f"[INFO] 対象スペース ({len(space_keys)} 件): {', '.join(space_keys)}", file=sys.stderr)

    for sp_idx, space_key in enumerate(space_keys, start=1):
        if multi_space:
            print(f"\n=== スペース: {space_key} ({sp_idx}/{len(space_keys)}) ===")
        cache_path = ""
        if not args.no_cache:
            if args.cache and not multi_space:
                cache_path = args.cache
            elif proj_dir:
                safe_sk = re.sub(r"[^A-Za-z0-9_.-]+", "_", space_key)
                cache_path = os.path.join(proj_dir, args.env, "runs", f"undefined_links_cache_{safe_sk}.json")
            else:
                safe_sk = re.sub(r"[^A-Za-z0-9_.-]+", "_", space_key)
                cache_path = os.path.join("reports", f"undefined_links_cache_{safe_sk}.json")

        snapshot: Optional[Dict[str, Any]] = None
        if cache_path and not args.refresh_cache and not args.max_pages:
            snapshot = load_scan_cache(cache_path, expected_space_key=space_key)
            if snapshot is not None:
                print(
                    f"[CACHE] キャッシュを読み込みました: {cache_path} "
                    f"({snapshot.get('page_count')} ページ, createpage候補={len(snapshot.get('pages_with_createpage') or [])}, "
                    f"取得日時={snapshot.get('fetched_at')})",
                    file=sys.stderr,
                )

        if snapshot is None:
            space_id = _get_space_id(session, base_url, auth, space_key)
            if not space_id:
                print(f"[ERROR] スペース {space_key!r} が見つかりませんでした。", file=sys.stderr)
                return 2
            snapshot = _fetch_space_snapshot_streaming(
                session,
                base_url,
                auth,
                space_id,
                space_key=space_key,
                max_pages=(args.max_pages or None),
                progress_label=space_key,
            )
            if cache_path and not args.max_pages:
                save_scan_cache(cache_path, snapshot)
                print(f"[CACHE] スキャンキャッシュを保存しました: {cache_path}", file=sys.stderr)

        findings = classify_snapshot_undefined_links(
            snapshot,
            space_key=space_key,
            web_base_url=web_base_url,
            registry_entries=reg_entries,
            verify_page_exists=_verify_page_exists,
            verify_database_exists=_verify_database_exists,
            fetch_view_html=(_fetch_view_html if do_verify_view else None),
        )

        counts_by_cls: Dict[str, int] = defaultdict(int)
        for r in findings:
            counts_by_cls[r["classification"]] += 1
        auto_fix_same_title = sum(
            1 for r in findings if r["classification"] == "AUTO_FIX_PAGE" and r["same_title_match"] == "yes"
        )
        auto_fix_renamed = counts_by_cls.get("AUTO_FIX_PAGE", 0) - auto_fix_same_title

        src_pages_cnt = len({
            r["source_id"]
            for r in findings
            if not r["classification"].startswith("FALSE_POSITIVE_")
        })
        print(
            f"スキャン完了: {snapshot.get('page_count', 0)} ページ / "
            f"有効 UNDEFINED リンク: {sum(v for k, v in counts_by_cls.items() if not k.startswith('FALSE_POSITIVE_'))} 件（対象ページ: {src_pages_cnt} 件）"
        )
        for cls_name in (
            "AUTO_FIX_PAGE",
            "AUTO_FIX_DATABASE",
            "AUTO_FIX_AGG_ROW",
            "AMBIGUOUS",
            "CANDIDATE_REGISTRY_BASE",
            "CANDIDATE_LIVE_ONLY",
            "NOT_FOUND",
            "FALSE_POSITIVE_EXISTS_LIVE",
            "FALSE_POSITIVE_VIEW_OK",
        ):
            extra_info = ""
            if cls_name == "AUTO_FIX_PAGE" and counts_by_cls.get(cls_name, 0):
                extra_info = f" (リネーム={auto_fix_renamed}, 同一タイトル={auto_fix_same_title})"
            print(f"  - {cls_name:26s}: {counts_by_cls.get(cls_name, 0)} 件{extra_info}")

        if args.group_by_db:
            detail_to_db = build_detail_page_to_parent_db_map(reg_paths, default_space_key=space_key)
            node_to_grp = build_node_to_group_map(proj_dir, env=args.env, space_key=space_key) if proj_dir else None
            grouped = aggregate_findings_by_parent_db(findings, detail_to_db, node_to_group_map=node_to_grp)
            print(f"\n=== 親DB別 集約一覧 ({len(grouped)} グループ) ===")
            for idx, g in enumerate(grouped, start=1):
                cls_summary = ", ".join(f"{k}={v}" for k, v in sorted(g["counts_by_cls"].items()))
                id_parts = []
                if g.get("group_ids"):
                    id_parts.append(f"group={','.join(g['group_ids'])}")
                if g["db_notion_id"]:
                    id_parts.append(f"notion_id={g['db_notion_id']}")
                if g["db_confluence_id"]:
                    id_parts.append(f"db_id={g['db_confluence_id']}")
                id_disp = f" ({', '.join(id_parts)})" if id_parts else ""
                print(
                    f"[{idx}] {g['db_title']}{id_disp} | "
                    f"リンク={g['total_links']}件 (延べx{g['total_occurrences']}, 対象ページ={g['source_page_count']}枚) | {cls_summary}"
                )
        else:
            for r in findings:
                if r["classification"].startswith("FALSE_POSITIVE_"):
                    continue
                extra = f"  [{r['note']}]" if r["note"] else ""
                if r["candidates"] and r["classification"] in ("AMBIGUOUS", "CANDIDATE_REGISTRY_BASE", "CANDIDATE_LIVE_ONLY", "NOT_FOUND"):
                    extra += f"  cands={r['candidates']}"
                print(
                    f"[{r['classification']}] [{r['source_title']}] (ID:{r['source_id']}) -> "
                    f"space={r['target_space_key']} title={r['target_title']!r} (x{r['count']}){extra}"
                )

        if multi_space:
            for r in findings:
                row_copy = {"source_space_key": space_key}
                row_copy.update(r)
                all_csv_rows.append(row_copy)
        else:
            all_csv_rows.extend(findings)

    if args.csv:
        out_dir = os.path.dirname(os.path.abspath(args.csv))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        fieldnames = [
            "classification",
            "source_id",
            "source_title",
            "source_url",
            "target_space_key",
            "target_title",
            "count",
            "adf_node_types",
            "fix_mode",
            "fix_url",
            "fix_target_title",
            "same_title_match",
            "candidates",
            "note",
            "sample_raw_url",
            "applied",
        ]
        if multi_space:
            fieldnames = ["source_space_key"] + fieldnames
        with open(args.csv, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(all_csv_rows)
        print(f"CSV を出力しました: {args.csv}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
