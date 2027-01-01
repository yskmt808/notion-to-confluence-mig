#!/usr/bin/env python3
"""
Confluence スペース内の全現行ページから「移行対象外の外部ページ」コールアウトを
読み取り専用で洗い出し、registry.json (nodes / unresolved_references / resolved_references) と
突き合わせて「実際には移行対象だった誤判定」およびその原因を切り分ける診断スクリプト。

使用例:
  # プロジェクト全スペースを走査（軽量キャッシュ自動作成・再利用）
  .venv/bin/python scripts/list_external_page_callouts.py my_proj --env prod --csv reports/ext_callouts.csv

  # 特定スペースのみ再取得
  .venv/bin/python scripts/list_external_page_callouts.py my_proj --env prod --space-key SP1 --refresh-cache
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
import unicodedata
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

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
from src.converter import NotionToConfluenceConverter, format_ri_page, should_use_inline_card_for_link
from src.project_manager import get_project_space_keys, resolve_project_dir
from src.registry import RegistryLock, normalize_notion_id, save_registry_file

CACHE_VERSION = 3
_CALLOUT_PREFIXES = ("移行対象外の外部ページ", "未展開の外部データベース")
_DB_CALLOUT_PREFIX = "未展開の外部データベース"

_MACRO_TOKEN_RE = re.compile(
    r"<ac:structured-macro\b[^>]*>|</ac:structured-macro>",
    re.IGNORECASE,
)
_MACRO_NAME_NOTE_RE = re.compile(r'\bac:name=["\']note["\']', re.IGNORECASE)
_MACRO_TITLE_PARAM_RE = re.compile(
    r'<ac:parameter\b[^>]*\bac:name=["\']title["\'][^>]*>\s*((?:移行対象外の外部ページ|未展開の外部データベース)\s*[:：]?\s*.*?)\s*</ac:parameter>',
    re.IGNORECASE | re.DOTALL,
)
_UNRES_START_RE = re.compile(
    r'<ac:structured-macro\b[^>]*\bac:name=["\']anchor["\'][^>]*>\s*'
    r'<ac:parameter\b[^>]*>\s*unresolved-start:([^<\s]+)\s*</ac:parameter>\s*'
    r'</ac:structured-macro>',
    re.IGNORECASE | re.DOTALL,
)
_UNRES_END_RE = re.compile(
    r'<ac:structured-macro\b[^>]*\bac:name=["\']anchor["\'][^>]*>\s*'
    r'<ac:parameter\b[^>]*>\s*unresolved-end:([^<\s]+)\s*</ac:parameter>\s*'
    r'</ac:structured-macro>',
    re.IGNORECASE | re.DOTALL,
)
_UUID32_RE = re.compile(r"^[0-9a-f]{32}$")


def _norm_cf(text: str) -> str:
    return unicodedata.normalize("NFC", (text or "").strip()).casefold()


def _strip_callout_prefix(title: str) -> str:
    s = html.unescape(str(title or "")).strip()
    m = re.match(r"^(?:移行対象外の外部ページ|未展開の外部データベース)\s*[:：]\s*(.*)$", s)
    if m:
        return m.group(1).strip()
    return s


def _callout_kind_from_title(title: str) -> str:
    s = html.unescape(str(title or "")).strip()
    return "external_db" if s.startswith(_DB_CALLOUT_PREFIX) else "external_page"


def extract_storage_external_page_callouts(storage_html: str) -> List[Dict[str, str]]:
    """
    Storage Format XML から「移行対象外の外部ページ」「未展開の外部データベース」note マクロをすべて抽出し、
    直前の `unresolved-start:<marker_id>`（対応する `unresolved-end:<marker_id>` が後方にあるもの）を紐付ける。
    """
    if not storage_html or not any(pfx in storage_html for pfx in _CALLOUT_PREFIXES):
        return []

    marker_spans: List[Tuple[int, int, str]] = []
    starts: Dict[str, List[int]] = defaultdict(list)
    for m in _UNRES_START_RE.finditer(storage_html):
        starts[m.group(1).strip()].append(m.end())
    for m in _UNRES_END_RE.finditer(storage_html):
        mid = m.group(1).strip()
        if starts.get(mid):
            marker_spans.append((starts[mid].pop(0), m.start(), mid))

    # バランス走査で各 <ac:structured-macro ac:name="note"> の正確な開始・終了位置を取得
    # （直前に別の note マクロがあっても跨いで誤結合しない）
    note_spans: List[Tuple[int, int]] = []
    stack: List[Tuple[int, bool]] = []
    for tm in _MACRO_TOKEN_RE.finditer(storage_html):
        tok = tm.group(0)
        if tok.lower().startswith("<ac:structured-macro"):
            stack.append((tm.start(), bool(_MACRO_NAME_NOTE_RE.search(tok))))
        elif stack:
            s_pos, is_note = stack.pop()
            if is_note:
                note_spans.append((s_pos, tm.end()))

    hits: List[Dict[str, str]] = []
    for pos_s, pos_e in sorted(note_spans):
        frag = storage_html[pos_s:pos_e]
        mt = _MACRO_TITLE_PARAM_RE.search(frag)
        if not mt:
            continue
        raw_title = html.unescape(mt.group(1) or "").strip()
        label = _strip_callout_prefix(raw_title)
        marker_id = ""
        best_span_len: Optional[int] = None
        for ms, me, mid in marker_spans:
            if ms <= pos_s and pos_e <= me:
                slen = me - ms
                if best_span_len is None or slen < best_span_len:
                    best_span_len = slen
                    marker_id = mid
        hits.append({
            "callout_kind": _callout_kind_from_title(raw_title),
            "callout_title": raw_title,
            "label": label,
            "marker_id": marker_id,
        })
    return hits


def load_registry_diagnostic_index(
    paths: List[str],
    default_space_key: str = "",
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[Dict[str, Any]]], Dict[str, Dict[str, Any]]]:
    """
    registry.json 群から以下を返す:
    - nodes_by_nid[norm_32hex] -> entry
    - nodes_by_title_cf[norm_cf(title)] -> [entry, ...]
    - refs_by_marker[marker_id] -> {**ref, "_ref_list": "unresolved"|"resolved"}
    """
    nodes_by_nid: Dict[str, Dict[str, Any]] = {}
    nodes_by_title_cf: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    seen_title_cid: set[Tuple[str, str]] = set()
    refs_by_marker: Dict[str, Dict[str, Any]] = {}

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
        if isinstance(raw_nodes, dict):
            for key, info in raw_nodes.items():
                if not isinstance(info, dict):
                    continue
                cid = str(info.get("confluence_id") or "").strip()
                url = str(info.get("url") or info.get("web_url") or "").strip()
                if not cid and not url:
                    continue
                nid = normalize_notion_id(info.get("notion_id") or key)
                entry = {
                    "notion_id": nid,
                    "confluence_id": cid,
                    "title": str(info.get("title") or "").strip(),
                    "raw_title": str(info.get("raw_title") or info.get("title") or "").strip(),
                    "space_key": str(info.get("space_key") or top_sk or "").strip(),
                    "node_type": str(info.get("node_type") or "page").strip(),
                    "url": url,
                    "is_agg": _is_aggregated_entry(info),
                    "wrapper_page_id": str(info.get("wrapper_page_id") or "").strip(),
                    "aggregated_page_title": str(info.get("aggregated_page_title") or "").strip(),
                    "aggregated_anchor": str(info.get("aggregated_anchor") or "").strip(),
                    "views": info.get("views") if isinstance(info.get("views"), dict) else {},
                    "views_info": info.get("views_info") if isinstance(info.get("views_info"), list) else [],
                }
                if nid and _UUID32_RE.match(nid):
                    prev = nodes_by_nid.get(nid)
                    if prev is None or (not prev.get("confluence_id") and cid):
                        nodes_by_nid[nid] = entry
                for tval in (entry["title"], entry["raw_title"]):
                    if tval and entry["node_type"] in ("page", "database_row", "database"):
                        tk = _norm_cf(tval)
                        dk = (tk, f"{entry['space_key']}:{cid}:{nid}")
                        if dk not in seen_title_cid:
                            seen_title_cid.add(dk)
                            nodes_by_title_cf[tk].append(entry)

        for list_key, tag in (("unresolved_references", "unresolved"), ("resolved_references", "resolved")):
            raw_refs = data.get(list_key)
            if not isinstance(raw_refs, list):
                continue
            for ref in raw_refs:
                if not isinstance(ref, dict):
                    continue
                mid = str(ref.get("marker_id") or ref.get("id") or "").strip()
                if mid:
                    rec = dict(ref)
                    rec["_ref_list"] = tag
                    refs_by_marker.setdefault(mid, rec)

    return nodes_by_nid, dict(nodes_by_title_cf), refs_by_marker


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


def _fetch_space_callouts_streaming(
    session: requests.Session,
    base_url: str,
    auth: Tuple[str, str],
    space_id: str,
    *,
    space_key: str,
    page_size: int = 250,
    progress_label: str = "",
) -> Dict[str, Any]:
    """
    1 パス目を ADF で軽量走査し、「移行対象外の外部ページ」文字列を含むページのみ
    storage を取得して marker_id とコールアウト一覧を抽出する。
    """
    next_url: Optional[str] = f"{base_url}/api/v2/pages"
    params: Optional[Dict[str, Any]] = {
        "space-id": space_id,
        "status": "current",
        "body-format": "atlas_doc_format",
        "limit": min(max(1, int(page_size)), 250),
    }
    page_count = 0
    candidate_pages: List[Dict[str, str]] = []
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
            if raw_adf and any(pfx in str(raw_adf) for pfx in _CALLOUT_PREFIXES):
                candidate_pages.append({
                    "id": str(p.get("id") or ""),
                    "title": str(p.get("title") or ""),
                    "webui": str((p.get("_links") or {}).get("webui") or ""),
                })
        print(
            f"\r[SCAN {label}] {page_count} ページ走査済み (コールアウト候補={len(candidate_pages)}枚)...",
            end="",
            file=sys.stderr,
            flush=True,
        )
        raw_next = (data.get("_links") or {}).get("next")
        next_url = _resolve_next_url(base_url, raw_next) if raw_next else None
        params = None
    print("", file=sys.stderr)

    pages_with_callouts: List[Dict[str, Any]] = []
    for idx, cp in enumerate(candidate_pages, start=1):
        print(
            f"\r[STORAGE {label}] {idx}/{len(candidate_pages)} ページ解析中...",
            end="",
            file=sys.stderr,
            flush=True,
        )
        sr = _http_request_with_retry(
            session,
            "get",
            f"{base_url}/api/v2/pages/{cp['id']}",
            auth=auth,
            params={"body-format": "storage"},
            timeout=30,
        )
        if sr.status_code != 200:
            continue
        sval = str((((sr.json() or {}).get("body") or {}).get("storage") or {}).get("value") or "")
        callouts = extract_storage_external_page_callouts(sval)
        if callouts:
            pages_with_callouts.append({
                "id": cp["id"],
                "title": cp["title"],
                "webui": cp["webui"],
                "callouts": callouts,
            })
    if candidate_pages:
        print("", file=sys.stderr)

    return {
        "version": CACHE_VERSION,
        "space_key": space_key,
        "space_id": space_id,
        "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "page_count": page_count,
        "pages_with_callouts": pages_with_callouts,
    }


def classify_snapshot_callouts(
    snapshot: Dict[str, Any],
    *,
    space_key: str,
    web_base_url: str,
    nodes_by_nid: Dict[str, Dict[str, Any]],
    nodes_by_title_cf: Dict[str, List[Dict[str, Any]]],
    refs_by_marker: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    for p in snapshot.get("pages_with_callouts") or []:
        src_id = str(p.get("id") or "")
        src_title = str(p.get("title") or "")
        webui = str(p.get("webui") or "")
        src_url = f"{web_base_url}{webui}" if (web_base_url and webui) else (
            f"{web_base_url}/spaces/{space_key}/pages/{src_id}" if (web_base_url and src_id) else ""
        )
        for co in p.get("callouts") or []:
            label = str(co.get("label") or "").strip()
            marker_id = str(co.get("marker_id") or "").strip()
            ref = refs_by_marker.get(marker_id) if marker_id else None
            ref_list = str(ref.get("_ref_list") or "missing_in_registry") if ref else ("no_marker" if not marker_id else "missing_in_registry")
            raw_tid = str((ref or {}).get("target_notion_id") or "").strip()
            norm_tid = normalize_notion_id(raw_tid)
            ref_src_cid = str((ref or {}).get("source_confluence_id") or "").strip()
            if not ref:
                ref_src_cid_status = "no_ref"
            elif not ref_src_cid:
                ref_src_cid_status = "empty"
            elif ref_src_cid == src_id:
                ref_src_cid_status = "match"
            else:
                ref_src_cid_status = "mismatch"
            if not norm_tid:
                tid_kind = "empty"
            elif _UUID32_RE.match(norm_tid):
                tid_kind = "uuid32"
            else:
                tid_kind = "non_uuid"

            entry = nodes_by_nid.get(norm_tid) if tid_kind == "uuid32" else None
            tgt_sk = ""
            tgt_cid = ""
            tgt_title = ""
            tgt_url = ""
            candidates = ""

            if entry is not None:
                tgt_sk = entry.get("space_key") or space_key
                tgt_cid = entry.get("confluence_id") or ""
                tgt_title = entry.get("title") or ""
                tgt_url = entry.get("url") or ""
                if tgt_sk.casefold() == space_key.casefold():
                    cls_name = "MIGRATED_MARKER_STUCK_SAME_SPACE"
                else:
                    cls_name = "MIGRATED_MARKER_STUCK_CROSS_SPACE"
            else:
                title_hits = nodes_by_title_cf.get(_norm_cf(label), []) if label else []
                same_hits = [h for h in title_hits if (h.get("space_key") or space_key).casefold() == space_key.casefold()]
                use_hits = same_hits if same_hits else title_hits
                if len(use_hits) == 1:
                    h = use_hits[0]
                    tgt_sk = h.get("space_key") or space_key
                    tgt_cid = h.get("confluence_id") or ""
                    tgt_title = h.get("title") or ""
                    tgt_url = h.get("url") or ""
                    cls_name = (
                        "MIGRATED_TITLE_MATCH_SAME_SPACE"
                        if tgt_sk.casefold() == space_key.casefold()
                        else "MIGRATED_TITLE_MATCH_CROSS_SPACE"
                    )
                elif len(use_hits) >= 2:
                    cls_name = "AMBIGUOUS_TITLE_MATCH"
                    candidates = "; ".join(
                        f"{h.get('space_key')}:{h.get('confluence_id')}({h.get('title')})" for h in use_hits[:5]
                    )
                elif tid_kind == "uuid32":
                    cls_name = "UNMIGRATED_CONFIRMED_MARKER"
                else:
                    cls_name = "NO_MARKER_OR_NON_UUID_NO_MATCH"

            findings.append({
                "source_space_key": space_key,
                "callout_kind": str(co.get("callout_kind") or _callout_kind_from_title(co.get("callout_title") or "")),
                "classification": cls_name,
                "ref_list": ref_list,
                "target_id_kind": tid_kind,
                "source_id": src_id,
                "source_title": src_title,
                "source_url": src_url,
                "marker_id": marker_id,
                "ref_source_confluence_id": ref_src_cid,
                "ref_src_cid_status": ref_src_cid_status,
                "ref_type": str((ref or {}).get("ref_type") or ""),
                "is_simple_link": "1" if (ref or {}).get("is_simple_link") else "",
                "view_spec": (ref or {}).get("view_spec") if isinstance((ref or {}).get("view_spec"), dict) else {},
                "label": label,
                "target_notion_id": norm_tid,
                "target_space_key": tgt_sk,
                "target_confluence_id": tgt_cid,
                "target_title": tgt_title,
                "target_url": tgt_url,
                "candidates": candidates,
                "applied": "",
            })

    cls_order = {
        "MIGRATED_MARKER_STUCK_SAME_SPACE": 0,
        "MIGRATED_MARKER_STUCK_CROSS_SPACE": 1,
        "MIGRATED_TITLE_MATCH_SAME_SPACE": 2,
        "MIGRATED_TITLE_MATCH_CROSS_SPACE": 3,
        "AMBIGUOUS_TITLE_MATCH": 4,
        "NO_MARKER_OR_NON_UUID_NO_MATCH": 5,
        "UNMIGRATED_CONFIRMED_MARKER": 6,
    }
    findings.sort(
        key=lambda r: (
            cls_order.get(r["classification"], 9),
            r["source_space_key"],
            r["source_title"].casefold(),
            r["label"].casefold(),
        )
    )
    return findings


def _select_database_view_id(entry: Dict[str, Any], view_spec: Optional[Dict[str, Any]]) -> Optional[str]:
    conf_views = entry.get("views") or {}
    views_info = entry.get("views_info") or []
    v_spec = view_spec if isinstance(view_spec, dict) else {}
    v_type = str(v_spec.get("type") or "").lower()
    v_name = str(v_spec.get("name") or "")
    target_view_id = None
    if v_type == "board" or "ボード" in v_name:
        target_view_id = next((v.get("id") for v in views_info if isinstance(v, dict) and v.get("type") == "board"), None)
        if not target_view_id:
            target_view_id = next((vid for name, vid in conf_views.items() if "ボード" in name or "board" in name.lower()), None)
    elif v_type == "gallery" or "ギャラリー" in v_name:
        target_view_id = next((v.get("id") for v in views_info if isinstance(v, dict) and v.get("type") == "gallery"), None)
        if not target_view_id:
            target_view_id = next((vid for name, vid in conf_views.items() if "ギャラリー" in name or "gallery" in name.lower()), None)
    elif v_name and v_name in conf_views:
        target_view_id = conf_views[v_name]
    if not target_view_id and conf_views:
        target_view_id = next(iter(conf_views.values()), None)
    return str(target_view_id) if target_view_id else None


def _build_callout_replacement_html(
    entry: Dict[str, Any],
    *,
    source_space_key: str,
    label: str,
    web_base_url: str,
    ref_type: str = "",
    is_simple_link: bool = False,
    view_spec: Optional[Dict[str, Any]] = None,
    title_by_cid: Optional[Dict[str, str]] = None,
) -> str:
    """MIGRATED_MARKER_STUCK_* のコールアウトを正規の Confluence Storage XML へ変換する。"""
    tgt_sk = str(entry.get("space_key") or source_space_key or "").strip()
    cid = str(entry.get("confluence_id") or "").strip()
    title = str(entry.get("title") or label or "Page").strip()
    disp = html.escape(label or title)
    url = str(entry.get("url") or "").strip()

    if entry.get("is_agg") and url and "#" in url:
        return f'<p><a href="{html.escape(url)}">{disp}</a></p>'
    if entry.get("node_type") == "database":
        db_url = url or f"{web_base_url}/spaces/{tgt_sk}/database/{cid}"
        if ref_type == "db_view" or (ref_type == "link_to_page_db" and not is_simple_link):
            conv = NotionToConfluenceConverter()
            vid = _select_database_view_id(entry, view_spec)
            return conv.generate_database_view_embed(db_url, vid)
        wrapper_id = str(entry.get("wrapper_page_id") or "").strip()
        if wrapper_id:
            w_title = (title_by_cid or {}).get(wrapper_id) or ""
            if w_title:
                raw_lbl = label or w_title
                w_card = ' ac:card-appearance="inline"' if should_use_inline_card_for_link(raw_lbl, w_title) else ""
                w_ri = format_ri_page(w_title, current_space_key=source_space_key, target_space_key=tgt_sk)
                return f'<p><ac:link{w_card}>{w_ri}<ac:link-body>{html.escape(raw_lbl)}</ac:link-body></ac:link></p>'
            w_url = f"{web_base_url}/spaces/{tgt_sk}/pages/{wrapper_id}"
            return f'<p><a href="{html.escape(w_url)}" data-card-appearance="inline">{html.escape(w_url)}</a></p>'
        return f'<p><a href="{html.escape(db_url)}" data-card-appearance="inline">{html.escape(db_url)}</a></p>'

    # 通常の移行済みページ（ri:space-key は source_space_key と比較して正しく付与）
    # 表示名とリンク先ページ名が一致する場合のみインラインカード化し、カスタム表示名は通常リンクを維持
    raw_label = label or title
    card_attr = ' ac:card-appearance="inline"' if should_use_inline_card_for_link(raw_label, title) else ""
    ri_page_xml = format_ri_page(
        title,
        target_info=entry,
        current_space_key=source_space_key,
        target_space_key=tgt_sk,
    )
    return (
        f'<p><ac:link{card_attr}>'
        f"{ri_page_xml}"
        f"<ac:link-body>{disp}</ac:link-body>"
        f"</ac:link></p>"
    )


def apply_stuck_marker_fixes(
    session: requests.Session,
    base_url: str,
    web_base_url: str,
    auth: Tuple[str, str],
    findings: List[Dict[str, Any]],
    nodes_by_nid: Dict[str, Dict[str, Any]],
    registry_path: str = "",
) -> Tuple[int, int, int]:
    """
    `MIGRATED_MARKER_STUCK_*` のみを最新 Storage Format で安全に置換し、
    `registry_path` 指定時は `unresolved_references` から `resolved_references` へ移動する。
    Returns: (updated_pages, failed_pages, resolved_markers)
    """
    import time as _time

    exists_cache: Dict[Tuple[str, str], bool] = {}

    def _exists(entry: Dict[str, Any]) -> bool:
        cid = str(entry.get("confluence_id") or "").strip()
        if not cid:
            return False
        is_db = entry.get("node_type") == "database" and not entry.get("wrapper_page_id")
        target_id = str(entry.get("wrapper_page_id") or cid).strip() if entry.get("node_type") == "database" else cid
        ck = ("db" if is_db else "page", target_id)
        if ck in exists_cache:
            return exists_cache[ck]
        ep = "databases" if is_db else "pages"
        r = _http_request_with_retry(session, "get", f"{base_url}/api/v2/{ep}/{target_id}", auth=auth, timeout=20)
        ok = r.status_code == 200 and str((r.json() or {}).get("status") or "current").lower() == "current"
        exists_cache[ck] = ok
        return ok

    by_page: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in findings:
        if r.get("classification") not in ("MIGRATED_MARKER_STUCK_SAME_SPACE", "MIGRATED_MARKER_STUCK_CROSS_SPACE"):
            continue
        mid = str(r.get("marker_id") or "").strip()
        nid = str(r.get("target_notion_id") or "").strip()
        entry = nodes_by_nid.get(nid)
        if not mid or not entry:
            r["applied"] = "skipped_missing_marker_or_entry"
            continue
        if not _exists(entry):
            r["applied"] = "skipped_target_missing"
            continue
        by_page[str(r["source_id"])].append(r)

    title_by_cid = {
        str(e["confluence_id"]): str(e["title"])
        for e in nodes_by_nid.values()
        if e.get("confluence_id") and e.get("title") and e.get("node_type") == "page"
    }
    updated_pages = 0
    failed_pages = 0
    resolved_info_by_marker: Dict[str, Dict[str, str]] = {}
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    for pid, rows in by_page.items():
        ok = False
        last_err = ""
        for _ in range(3):
            gr = _http_request_with_retry(
                session,
                "get",
                f"{base_url}/api/v2/pages/{pid}",
                auth=auth,
                params={"body-format": "storage"},
                timeout=30,
            )
            if gr.status_code != 200:
                last_err = f"GET HTTP {gr.status_code}"
                break
            pdata = gr.json() or {}
            ver = int(((pdata.get("version") or {}).get("number")) or 1)
            title = str(pdata.get("title") or "")
            body = str((((pdata.get("body") or {}).get("storage") or {}).get("value")) or "")
            updated_body = body
            applied_rows: List[Dict[str, Any]] = []
            for r in rows:
                mid = str(r["marker_id"]).strip()
                entry = nodes_by_nid[r["target_notion_id"]]
                pat = re.compile(
                    rf'<ac:structured-macro[^>]*ac:name="anchor"[^>]*>\s*'
                    rf'<ac:parameter[^>]*>unresolved-start:{re.escape(mid)}</ac:parameter>\s*'
                    rf'</ac:structured-macro>.*?'
                    rf'<ac:structured-macro[^>]*ac:name="anchor"[^>]*>\s*'
                    rf'<ac:parameter[^>]*>unresolved-end:{re.escape(mid)}</ac:parameter>\s*'
                    rf'</ac:structured-macro>',
                    re.DOTALL,
                )
                if not pat.search(updated_body):
                    r["applied"] = "skipped_marker_not_found"
                    continue
                repl = _build_callout_replacement_html(
                    entry,
                    source_space_key=r["source_space_key"],
                    label=r.get("label") or entry.get("title") or "",
                    web_base_url=web_base_url,
                    ref_type=str(r.get("ref_type") or ""),
                    is_simple_link=bool(r.get("is_simple_link")),
                    view_spec=(r.get("view_spec") if isinstance(r.get("view_spec"), dict) else None),
                    title_by_cid=title_by_cid,
                )
                updated_body = pat.sub(lambda _m, s=repl: s, updated_body, count=1)
                applied_rows.append(r)

            if not applied_rows or updated_body == body:
                ok = True
                break

            pr = _http_request_with_retry(
                session,
                "put",
                f"{base_url}/api/v2/pages/{pid}",
                auth=auth,
                json_body={
                    "id": pid,
                    "status": "current",
                    "title": title,
                    "body": {"representation": "storage", "value": updated_body},
                    "version": {"number": ver + 1},
                },
                timeout=60,
            )
            if pr.status_code == 200:
                ok = True
                updated_pages += 1
                for r in applied_rows:
                    r["applied"] = f"updated(v{ver + 1})"
                    ent = nodes_by_nid[r["target_notion_id"]]
                    resolved_info_by_marker[str(r["marker_id"])] = {
                        "resolved_at": now_iso,
                        "resolved_confluence_id": str(ent.get("confluence_id") or ""),
                        "resolved_url": str(ent.get("url") or ""),
                    }
                print(f"[UPDATED] [{title}] (ID:{pid}, v{ver + 1}, 置換={len(applied_rows)}件)")
                break
            if pr.status_code == 409:
                _time.sleep(1.0)
                continue
            last_err = f"PUT HTTP {pr.status_code} - {pr.text[:200]}"
            break

        if not ok:
            failed_pages += 1
            for r in rows:
                if not r.get("applied"):
                    r["applied"] = f"error:{last_err}"
            print(f"[ERROR] page {pid} 更新失敗: {last_err}", file=sys.stderr)

    # registry.json の unresolved_references -> resolved_references を整合更新
    if registry_path and os.path.exists(registry_path) and resolved_info_by_marker:
        with RegistryLock(registry_path):
            with open(registry_path, "r", encoding="utf-8") as f:
                reg_data = json.load(f)
            if isinstance(reg_data, dict):
                old_unres = list(reg_data.get("unresolved_references") or [])
                old_res = list(reg_data.get("resolved_references") or [])
                new_unres = []
                moved = 0
                for ref in old_unres:
                    if not isinstance(ref, dict):
                        continue
                    mid = str(ref.get("marker_id") or ref.get("id") or "").strip()
                    if mid in resolved_info_by_marker:
                        rec = dict(ref)
                        rec.update(resolved_info_by_marker[mid])
                        old_res.append(rec)
                        moved += 1
                    else:
                        new_unres.append(ref)
                if moved:
                    reg_data["unresolved_references"] = new_unres
                    reg_data["resolved_references"] = old_res
                    save_registry_file(registry_path, reg_data)
                    print(f"[REGISTRY] {registry_path}: {moved} 件を resolved_references へ移動しました。")

    return updated_pages, failed_pages, len(resolved_info_by_marker)


def main(argv: Optional[List[str]] = None) -> int:
    from dotenv import load_dotenv

    load_dotenv(".env")
    parser = argparse.ArgumentParser(
        description="Confluence スペース内の「移行対象外の外部ページ」コールアウトを洗い出し、誤判定・原因を切り分けます（読み取り専用）。"
    )
    parser.add_argument("project_id", nargs="?", default="", help="プロジェクト ID またはディレクトリパス（--registry のみ指定時は省略可）")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ（既定: projects）")
    parser.add_argument("--env", choices=("test", "prod"), default="prod", help="対象環境（既定: prod）")
    parser.add_argument("--space-key", action="append", default=[], help="対象スペースキー（複数指定またはカンマ区切り可。省略時はプロジェクト内の全スペース）")
    parser.add_argument("--registry", action="append", default=[], help="registry.json パス（複数指定可）")
    parser.add_argument("--cache", default="", help="単一スペース時のキャッシュ JSON パス")
    parser.add_argument("--refresh-cache", action="store_true", help="既存キャッシュを無視して Confluence API から再取得する")
    parser.add_argument("--no-cache", action="store_true", help="キャッシュの読み書きを行わない")
    parser.add_argument("--show-all", action="store_true", help="UNMIGRATED_CONFIRMED_MARKER も明細表示する")
    parser.add_argument("--limit", type=int, default=100, help="明細表示の上限件数（0=全件、既定: 100）")
    parser.add_argument("--apply", action="store_true", help="MIGRATED_MARKER_STUCK_* を確定 Confluence リンクへ置換し registry.json を更新する（既定: DRY-RUN）")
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
    nodes_by_nid, nodes_by_title_cf, refs_by_marker = load_registry_diagnostic_index(
        reg_paths, default_space_key=space_keys[0]
    )
    print(
        f"[INFO] レジストリ読み込み: {len(nodes_by_nid)} nodes / {len(refs_by_marker)} markers ({', '.join(reg_paths)})",
        file=sys.stderr,
    )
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
                cache_path = os.path.join(proj_dir, args.env, "runs", f"ext_callouts_cache_{safe_sk}.json")
            else:
                safe_sk = re.sub(r"[^A-Za-z0-9_.-]+", "_", sk)
                cache_path = os.path.join("reports", f"ext_callouts_cache_{safe_sk}.json")

        snapshot: Optional[Dict[str, Any]] = None
        if cache_path and not args.refresh_cache:
            snapshot = load_cache(cache_path, expected_space_key=sk)
            if snapshot is not None:
                print(
                    f"[CACHE] {sk}: キャッシュ読み込み ({snapshot.get('page_count')} ページ, 対象={len(snapshot.get('pages_with_callouts') or [])})",
                    file=sys.stderr,
                )
        if snapshot is None:
            space_id = _get_space_id(session, base_url, auth, sk)
            if not space_id:
                print(f"[ERROR] スペース {sk!r} が見つかりませんでした。", file=sys.stderr)
                return 2
            snapshot = _fetch_space_callouts_streaming(
                session, base_url, auth, space_id, space_key=sk, progress_label=sk
            )
            if cache_path:
                save_cache(cache_path, snapshot)
                print(f"[CACHE] {sk}: キャッシュ保存 {cache_path}", file=sys.stderr)

        all_findings.extend(
            classify_snapshot_callouts(
                snapshot,
                space_key=sk,
                web_base_url=web_base_url,
                nodes_by_nid=nodes_by_nid,
                nodes_by_title_cf=nodes_by_title_cf,
                refs_by_marker=refs_by_marker,
            )
        )

    by_cls: Dict[str, int] = defaultdict(int)
    by_diag: Dict[Tuple[str, str, str, str, str], int] = defaultdict(int)
    for r in all_findings:
        by_cls[r["classification"]] += 1
        by_diag[(r.get("callout_kind") or "external_page", r["classification"], r["ref_list"], r["target_id_kind"], r["ref_src_cid_status"])] += 1

    print(f"\n=== 外部ページ／外部DB コールアウト分類サマリー ({len(all_findings)} 件) ===")
    for cls_name in (
        "MIGRATED_MARKER_STUCK_SAME_SPACE",
        "MIGRATED_MARKER_STUCK_CROSS_SPACE",
        "MIGRATED_TITLE_MATCH_SAME_SPACE",
        "MIGRATED_TITLE_MATCH_CROSS_SPACE",
        "AMBIGUOUS_TITLE_MATCH",
        "NO_MARKER_OR_NON_UUID_NO_MATCH",
        "UNMIGRATED_CONFIRMED_MARKER",
    ):
        print(f"  - {cls_name:36s}: {by_cls.get(cls_name, 0)} 件")

    print("\n=== 原因切り分け内訳 (種別 / 分類 / registry参照リスト / target_id種別 / source_cid整合) ===")
    for (ckind, cls_name, ref_list, tid_kind, src_st), cnt in sorted(by_diag.items(), key=lambda x: (-x[1], x[0])):
        print(f"  - {ckind:13s} | {cls_name:36s} | {ref_list:20s} | {tid_kind:8s} | src_cid={src_st:8s}: {cnt} 件")

    shown = 0
    for r in all_findings:
        if not args.show_all and r["classification"] == "UNMIGRATED_CONFIRMED_MARKER":
            continue
        shown += 1
        if args.limit and shown > args.limit:
            print(f"... (limit={args.limit} 件で打ち切り。全件は --csv で出力してください)")
            break
        tgt = (
            f" -> {r['target_space_key']}:{r['target_confluence_id']} ({r['target_title']!r})"
            if r["target_confluence_id"]
            else (f" cands={r['candidates']}" if r["candidates"] else "")
        )
        print(
            f"[{r.get('callout_kind', 'external_page')}/{r['classification']}] {r['source_space_key']} [{r['source_title']}] (ID:{r['source_id']}) "
            f"label={r['label']!r} marker={r['marker_id'] or '-'} ({r['ref_list']}/{r['target_id_kind']}){tgt}"
        )

    rc_exit = 0
    if args.apply:
        primary_reg = reg_paths[0] if len(reg_paths) == 1 else (
            os.path.join(proj_dir, args.env, "registry.json") if proj_dir else ""
        )
        upd_cnt, fail_cnt, res_cnt = apply_stuck_marker_fixes(
            session, base_url, web_base_url, auth, all_findings, nodes_by_nid, registry_path=primary_reg
        )
        print(f"\n自動修正完了: 更新ページ={upd_cnt} 件, 解決マーカー={res_cnt} 件, 失敗={fail_cnt} 件")
        if fail_cnt > 0:
            rc_exit = 1

    if args.csv:
        out_dir = os.path.dirname(os.path.abspath(args.csv))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(args.csv, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=[
                    "source_space_key",
                    "callout_kind",
                    "classification",
                    "ref_list",
                    "target_id_kind",
                    "ref_source_confluence_id",
                    "ref_src_cid_status",
                    "ref_type",
                    "source_id",
                    "source_title",
                    "source_url",
                    "marker_id",
                    "label",
                    "target_notion_id",
                    "target_space_key",
                    "target_confluence_id",
                    "target_title",
                    "target_url",
                    "candidates",
                    "applied",
                ],
                extrasaction="ignore",
            )
            writer.writeheader()
            writer.writerows(all_findings)
        print(f"CSV を出力しました: {args.csv}")

    return rc_exit


if __name__ == "__main__":
    raise SystemExit(main())
