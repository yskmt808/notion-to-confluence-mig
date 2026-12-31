#!/usr/bin/env python3
"""
list_undefined_links.py で検出された UNDEFINED リンク（createpage.action）を
対象全件（AUTO_FIX_* / AMBIGUOUS / CANDIDATE_* / NOT_FOUND）について
Notion 側（api_backfill キャッシュ優先 → 不足分のみ Notion API）で再取得し、
真のリンク先・不具合原因の切り分け・安全置換（既定 DRY-RUN、--apply で反映）を行うスクリプト。

特徴:
- 集約詳細ページ（詳細ページ一覧）では Confluence ADF / Storage 内の `row-<32hex>` アンカーから
  正確な Notion 行 UUID を特定し、不要な API リクエストを抑制する。
- `list_undefined_links.py` のタイトル一致による `AUTO_FIX_*` 結果と、Notion API が示す
  真のターゲット UUID の一致/不一致（`CONFLICT`）を自動検証し、誤修正を防ぐ。
- 既定は DRY-RUN で根拠 CSV を出力する。`--apply` 指定時のみ Notion 側で一意確定できたリンクを
  最新 version で安全に ADF PUT 更新する。

使用例:
  # まずは DRY-RUN でプロジェクト全スペースをまとめて検証
  .venv/bin/python scripts/resolve_undefined_links_via_notion.py my_proj --env prod \\
    --csv reports/undefined_links_notion_audit.csv

  # 特定スペースのみ対象にして適用
  .venv/bin/python scripts/resolve_undefined_links_via_notion.py my_proj --env prod \\
    --space-key SPACE1 --space-key SPACE2 \\
    --apply \\
    --csv reports/undefined_links_notion_applied.csv
"""

from __future__ import annotations

import argparse
import csv
import glob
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

from scripts.list_undefined_links import (
    _get_space_id,
    _http_request_with_retry,
    _is_aggregated_entry,
    _norm_cf,
    _fetch_space_snapshot_streaming,
    classify_snapshot_undefined_links,
    load_registry_entries,
    load_scan_cache,
    parse_createpage_url,
    save_scan_cache,
)
from src.api_backfill import (
    NotionBackfillClient,
    format_notion_uuid,
    get_api_backfill_dir,
)
from src.converter import _is_external_non_notion_http_url, extract_uuids
from src.project_manager import get_project_space_keys, resolve_project_dir
from src.registry import normalize_notion_id

_RE_ROW_ANCHOR = re.compile(r"\brow-([0-9a-fA-F]{32})\b")
_RE_STORAGE_ANCHOR = re.compile(
    r'<ac:structured-macro\b[^>]*\bac:name=["\']anchor["\'][^>]*>.*?'
    r'<ac:parameter\b[^>]*>(.*?)</ac:parameter>.*?</ac:structured-macro>',
    re.IGNORECASE | re.DOTALL,
)
_RE_STORAGE_CREATEPAGE = re.compile(
    r'ri:content-title=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_RE_LEADING_DECOR = re.compile(r"^[\s\W_]+", re.UNICODE)


def _norm_heading_cf(text: str) -> str:
    s = unicodedata.normalize("NFC", (text or "").strip())
    s = _RE_LEADING_DECOR.sub("", s).strip()
    return s.casefold()


def _format_notion_web_url(norm_nid: str, original_url: str = "") -> str:
    if original_url:
        u = str(original_url).strip()
        if u.startswith(("http://", "https://")):
            return u
        if u.startswith("/"):
            return f"https://www.notion.so{u}"
    if norm_nid and len(norm_nid) == 32:
        return f"https://www.notion.so/{norm_nid}"
    return ""


def _plain_text_from_rich_text(rich_text: Any) -> str:
    if not isinstance(rich_text, list):
        return ""
    parts: List[str] = []
    for item in rich_text:
        if not isinstance(item, dict):
            continue
        pt = item.get("plain_text")
        if pt is None:
            pt = (item.get("text") or {}).get("content") or ""
        parts.append(str(pt))
    return "".join(parts).strip()


def _extract_adf_node_text(node: Any) -> str:
    parts: List[str] = []

    def _walk(n: Any) -> None:
        if isinstance(n, dict):
            if n.get("type") == "text" and n.get("text"):
                parts.append(str(n["text"]))
            for ch in n.get("content") or []:
                _walk(ch)
        elif isinstance(n, list):
            for it in n:
                _walk(it)

    _walk(node)
    return "".join(parts).strip()


def _find_row_nid_in_obj(obj: Any) -> str:
    """ADF extension ノード等の属性辞書から row-<32hex> アンカー UUID を抽出する。"""
    try:
        raw = json.dumps(obj, ensure_ascii=False)
    except Exception:
        return ""
    m = _RE_ROW_ANCHOR.search(raw)
    return m.group(1).lower() if m else ""


_SCOPED_ADF_CONTAINERS = ("expand", "nestedExpand", "bodiedExtension")


def _extract_valid_anchor_row_nid(
    node: Dict[str, Any],
    valid_row_nids: Optional[Set[str]] = None,
) -> str:
    """
    ADF のアンカーマクロ（extension / inlineExtension / bodiedExtension）または heading 属性から
    `row-<32hex>` を抽出する。`valid_row_nids` 指定時はその集合に含まれる UUID のみ採用する。
    """
    ntype = str(node.get("type") or "")
    attrs = node.get("attrs") or {}
    if not isinstance(attrs, dict):
        return ""
    found_nid = ""
    if ntype in ("extension", "bodiedExtension", "inlineExtension"):
        ext_key = str(attrs.get("extensionKey") or "").lower()
        if "anchor" in ext_key:
            found_nid = _find_row_nid_in_obj(attrs)
        elif not ext_key and valid_row_nids:
            cand = _find_row_nid_in_obj(attrs)
            if cand and cand in valid_row_nids:
                found_nid = cand
    elif ntype == "heading":
        found_nid = _find_row_nid_in_obj(attrs)

    if not found_nid:
        return ""
    if valid_row_nids is not None and found_nid not in valid_row_nids:
        return ""
    return found_nid


def extract_adf_createpage_occurrences(
    adf_doc: Any,
    default_space_key: str = "",
    valid_row_nids: Optional[Set[str]] = None,
) -> List[Dict[str, str]]:
    """
    ADF を文書順に走査し、createpage.action の出現箇所ごとに
    `space_key`, `title`, `kind`, `link_label`, `section_heading`, `row_nid`, `context_snippet` を返す。
    - `expand` / `nestedExpand` / `bodiedExtension` の前後で `current_row_nid` と `current_heading` を退避・復元し、
      ネストした子ページのアンカーが後続の親行へ漏れるのを防ぐ。
    - `valid_row_nids` 指定時は registry 上で該当 Confluence ページに属する行 UUID のみ採用する。
    """
    occurrences: List[Dict[str, str]] = []
    current_row_nid = ""
    current_heading = ""

    def _walk(node: Any, block_ctx: str = "") -> None:
        nonlocal current_row_nid, current_heading
        if isinstance(node, list):
            for it in node:
                _walk(it, block_ctx=block_ctx)
            return
        if not isinstance(node, dict):
            return

        ntype = str(node.get("type") or "")
        next_ctx = block_ctx
        if ntype in ("paragraph", "listItem", "tableCell", "tableHeader", "heading"):
            txt = _extract_adf_node_text(node)
            if txt:
                next_ctx = txt[:240]
            if ntype == "heading" and txt:
                current_heading = txt

        # 集約詳細ページのアンカーマクロ (row-<32hex>) を追跡
        found_nid = _extract_valid_anchor_row_nid(node, valid_row_nids=valid_row_nids)
        if found_nid:
            current_row_nid = found_nid

        if ntype in ("inlineCard", "blockCard"):
            u = str((node.get("attrs") or {}).get("url") or "")
            parsed = parse_createpage_url(u)
            if parsed:
                sk, title = parsed
                occurrences.append({
                    "kind": ntype,
                    "space_key": sk or default_space_key,
                    "title": title,
                    "raw_url": u,
                    "link_label": "",
                    "section_heading": current_heading,
                    "row_nid": current_row_nid,
                    "context_snippet": next_ctx,
                })
        else:
            for m in node.get("marks") or []:
                if isinstance(m, dict) and m.get("type") == "link":
                    href = str((m.get("attrs") or {}).get("href") or "")
                    parsed = parse_createpage_url(href)
                    if parsed:
                        sk, title = parsed
                        occurrences.append({
                            "kind": "text_link",
                            "space_key": sk or default_space_key,
                            "title": title,
                            "raw_url": href,
                            "link_label": str(node.get("text") or "").strip(),
                            "section_heading": current_heading,
                            "row_nid": current_row_nid,
                            "context_snippet": next_ctx,
                        })

        children = node.get("content") or []
        if ntype in _SCOPED_ADF_CONTAINERS:
            saved_row_nid = current_row_nid
            saved_heading = current_heading
            try:
                for ch in children:
                    _walk(ch, block_ctx=next_ctx)
            finally:
                current_row_nid = saved_row_nid
                current_heading = saved_heading
        else:
            for ch in children:
                _walk(ch, block_ctx=next_ctx)

    _walk(adf_doc)
    return occurrences


def extract_storage_row_anchors_for_titles(
    storage_html: str,
    valid_row_nids: Optional[Set[str]] = None,
) -> Dict[str, List[str]]:
    """
    ADF に row-<32hex> が現れなかった集約詳細ページ向けフォールバック。
    Confluence Storage HTML 内の anchor マクロと直後の ri:content-title を対応付ける。
    `valid_row_nids` 指定時は該当 Confluence ページに属する行 UUID のみ採用する。
    Returns: {norm_cf(ri_title): [row_nid, ...]}
    """
    if not storage_html or "row-" not in storage_html:
        return {}
    events: List[Tuple[int, str, str]] = []
    for m in _RE_STORAGE_ANCHOR.finditer(storage_html):
        param_txt = html.unescape(m.group(1) or "").strip()
        rm = _RE_ROW_ANCHOR.search(param_txt)
        if rm:
            rnid = rm.group(1).lower()
            if valid_row_nids is None or rnid in valid_row_nids:
                events.append((m.start(), "anchor", rnid))
    for m in _RE_STORAGE_CREATEPAGE.finditer(storage_html):
        t = html.unescape(m.group(1) or "").strip()
        if t:
            events.append((m.start(), "title", _norm_cf(t)))
    events.sort(key=lambda x: x[0])

    current_row = ""
    out: Dict[str, List[str]] = defaultdict(list)
    for _, kind, val in events:
        if kind == "anchor":
            current_row = val
        elif kind == "title" and current_row:
            if current_row not in out[val]:
                out[val].append(current_row)
    return dict(out)


def load_registry_index(
    paths: List[str],
    default_space_key: str = "",
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    """
    registry.json 群を読み込み、
    - by_nid[norm_32hex] -> entry
    - by_cid[confluence_id] -> [entry, ...]
    の両方向インデックスを返す。
    """
    by_nid: Dict[str, Dict[str, Any]] = {}
    by_cid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    seen_cid_nid: Set[Tuple[str, str]] = set()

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
            raw_nid = str(info.get("notion_id") or key)
            nid = normalize_notion_id(raw_nid)
            cid = str(info.get("confluence_id") or "").strip()
            url = str(info.get("url") or info.get("web_url") or "").strip()
            sk = str(info.get("space_key") or top_sk or "").strip()
            entry = {
                "notion_id": nid,
                "raw_notion_id": raw_nid,
                "confluence_id": cid,
                "title": str(info.get("title") or "").strip(),
                "raw_title": str(info.get("raw_title") or info.get("title") or "").strip(),
                "space_key": sk,
                "node_type": str(info.get("node_type") or "page").strip(),
                "url": url,
                "is_agg": _is_aggregated_entry(info),
                "aggregated_page_title": str(info.get("aggregated_page_title") or "").strip(),
                "aggregated_anchor": str(info.get("aggregated_anchor") or "").strip(),
                "wrapper_page_id": str(info.get("wrapper_page_id") or "").strip(),
            }
            if nid and len(nid) == 32:
                prev = by_nid.get(nid)
                if prev is None or (not prev.get("confluence_id") and cid):
                    by_nid[nid] = entry
            if cid:
                dk = (cid, nid or raw_nid)
                if dk not in seen_cid_nid:
                    seen_cid_nid.add(dk)
                    by_cid[cid].append(entry)

    return by_nid, dict(by_cid)


def load_needed_backfill_blocks(
    backfill_dir: str,
    needed_nids: Set[str],
) -> Dict[str, List[Dict[str, Any]]]:
    """
    api_backfill/dbs/*/rows/*.json から `needed_nids` に含まれる行の raw blocks のみを省メモリで読み込む。
    """
    found: Dict[str, List[Dict[str, Any]]] = {}
    if not backfill_dir or not needed_nids:
        return found
    dbs_dir = os.path.join(backfill_dir, "dbs")
    if not os.path.isdir(dbs_dir):
        return found
    for row_path in glob.glob(os.path.join(dbs_dir, "*", "rows", "*.json")):
        if len(found) >= len(needed_nids):
            break
        stem = normalize_notion_id(os.path.splitext(os.path.basename(row_path))[0])
        if stem and len(stem) == 32 and stem not in needed_nids:
            continue
        try:
            with open(row_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        nid = normalize_notion_id(payload.get("id") or payload.get("row_id") or stem)
        if nid not in needed_nids or nid in found:
            continue
        blocks = payload.get("blocks")
        if isinstance(blocks, list) and blocks:
            found[nid] = blocks
    return found


def extract_notion_link_candidates(blocks: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """
    Notion API ブロック配列（children_blocks 含む）を再帰走査し、
    全リンク・メンション・link_to_page・child_page/child_database・bookmark/embed 候補を抽出する。
    """
    candidates: List[Dict[str, str]] = []
    seen: Set[Tuple[str, str, str, str]] = set()

    def _add(
        *,
        ref_kind: str,
        label: str,
        notion_id: str = "",
        url: str = "",
        anchor: str = "",
        block_type: str = "",
        block_id: str = "",
        block_text: str = "",
    ) -> None:
        norm_nid = normalize_notion_id(notion_id) if notion_id else ""
        if norm_nid and len(norm_nid) != 32:
            norm_nid = ""
        key = (ref_kind, norm_nid, url.strip(), label.strip())
        if key in seen:
            return
        seen.add(key)
        candidates.append({
            "ref_kind": ref_kind,
            "label": label.strip(),
            "notion_id": norm_nid,
            "url": url.strip(),
            "anchor": anchor.strip(),
            "block_type": block_type,
            "block_id": block_id,
            "block_text": block_text[:200],
        })

    def _extract_from_rich_text(rich_text: Any, block_type: str, block_id: str, block_text: str) -> None:
        if not isinstance(rich_text, list):
            return
        for item in rich_text:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "")
            plain = str(item.get("plain_text") or (item.get("text") or {}).get("content") or "").strip()

            if itype == "mention":
                m = item.get("mention") or {}
                mtype = str(m.get("type") or "")
                if mtype == "page":
                    pid = str((m.get("page") or {}).get("id") or "")
                    _add(
                        ref_kind="mention_page",
                        label=plain,
                        notion_id=pid,
                        url=str(item.get("href") or ""),
                        block_type=block_type,
                        block_id=block_id,
                        block_text=block_text,
                    )
                elif mtype == "database":
                    did = str((m.get("database") or {}).get("id") or "")
                    _add(
                        ref_kind="mention_database",
                        label=plain,
                        notion_id=did,
                        url=str(item.get("href") or ""),
                        block_type=block_type,
                        block_id=block_id,
                        block_text=block_text,
                    )
                elif mtype == "link_preview":
                    u = str((m.get("link_preview") or {}).get("url") or item.get("href") or "")
                    if u:
                        is_ext = _is_external_non_notion_http_url(u)
                        uuids = [] if is_ext else extract_uuids(u)
                        _add(
                            ref_kind="external_link_preview" if is_ext else "notion_link_preview",
                            label=plain,
                            notion_id=(uuids[-1] if uuids else ""),
                            url=u,
                            block_type=block_type,
                            block_id=block_id,
                            block_text=block_text,
                        )
                elif mtype == "link_mention":
                    lm = m.get("link_mention") or {}
                    u = str(lm.get("href") or item.get("href") or "")
                    lm_label = str(lm.get("title") or plain).strip()
                    if u:
                        is_ext = _is_external_non_notion_http_url(u)
                        uuids = [] if is_ext else extract_uuids(u)
                        _add(
                            ref_kind="external_link_mention" if is_ext else "notion_link_mention",
                            label=lm_label,
                            notion_id=(uuids[-1] if uuids else ""),
                            url=u,
                            block_type=block_type,
                            block_id=block_id,
                            block_text=block_text,
                        )

            link_url = str(((item.get("text") or {}).get("link") or {}).get("url") or item.get("href") or "").strip()
            if link_url and itype != "mention":
                if _is_external_non_notion_http_url(link_url):
                    _add(
                        ref_kind="external_link",
                        label=plain,
                        url=link_url,
                        anchor=(link_url.split("#", 1)[1] if "#" in link_url else ""),
                        block_type=block_type,
                        block_id=block_id,
                        block_text=block_text,
                    )
                else:
                    base_url, _, frag = link_url.partition("#")
                    # Notion URL では ?p=<uuid> (peek) があればそちら、なければパスの末尾 UUID を優先
                    parsed = urllib.parse.urlparse(base_url)
                    qs = urllib.parse.parse_qs(parsed.query)
                    p_vals = qs.get("p") or []
                    nid = ""
                    if p_vals:
                        p_uuids = extract_uuids(p_vals[0])
                        if p_uuids:
                            nid = p_uuids[0]
                    if not nid:
                        path_uuids = extract_uuids(parsed.path)
                        if path_uuids:
                            nid = path_uuids[-1]
                    if not nid:
                        all_uuids = extract_uuids(base_url)
                        if all_uuids:
                            nid = all_uuids[-1]
                    _add(
                        ref_kind="notion_text_link",
                        label=plain,
                        notion_id=nid,
                        url=link_url,
                        anchor=frag,
                        block_type=block_type,
                        block_id=block_id,
                        block_text=block_text,
                    )

    def _walk(blks: Any) -> None:
        if not isinstance(blks, list):
            return
        for blk in blks:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "")
            bid = str(blk.get("id") or "")
            bdata = blk.get(btype) if isinstance(blk.get(btype), dict) else {}
            b_rt = bdata.get("rich_text") or []
            b_txt = _plain_text_from_rich_text(b_rt)

            if b_rt:
                _extract_from_rich_text(b_rt, btype, bid, b_txt)
            if isinstance(bdata.get("caption"), list):
                cap_txt = _plain_text_from_rich_text(bdata["caption"])
                _extract_from_rich_text(bdata["caption"], btype, bid, cap_txt)

            if btype == "link_to_page":
                lp_type = str(bdata.get("type") or "")
                if lp_type == "page_id" and bdata.get("page_id"):
                    _add(ref_kind="link_to_page", label="", notion_id=str(bdata["page_id"]), block_type=btype, block_id=bid)
                elif lp_type == "database_id" and bdata.get("database_id"):
                    _add(ref_kind="link_to_database", label="", notion_id=str(bdata["database_id"]), block_type=btype, block_id=bid)
            elif btype == "child_page":
                _add(
                    ref_kind="child_page",
                    label=str(bdata.get("title") or "").strip(),
                    notion_id=bid,
                    block_type=btype,
                    block_id=bid,
                )
            elif btype == "child_database":
                _add(
                    ref_kind="child_database",
                    label=str(bdata.get("title") or "").strip(),
                    notion_id=bid,
                    block_type=btype,
                    block_id=bid,
                )
            elif btype in ("bookmark", "embed", "link_preview"):
                u = str(bdata.get("url") or "").strip()
                if u:
                    is_ext = _is_external_non_notion_http_url(u)
                    uuids = [] if is_ext else extract_uuids(u)
                    cap = _plain_text_from_rich_text(bdata.get("caption") or [])
                    _add(
                        ref_kind=f"external_{btype}" if is_ext else f"notion_{btype}",
                        label=cap,
                        notion_id=(uuids[-1] if uuids else ""),
                        url=u,
                        block_type=btype,
                        block_id=bid,
                        block_text=cap,
                    )

            if isinstance(blk.get("children_blocks"), list):
                _walk(blk["children_blocks"])

    _walk(blocks)
    return candidates


def _resolve_target_from_notion_candidate(
    cand: Dict[str, str],
    registry_by_nid: Dict[str, Dict[str, Any]],
    *,
    web_base_url: str,
    source_space_key: str,
    target_title: str,
) -> Dict[str, str]:
    """
    1 件の Notion 候補から、Confluence 修正先 URL / 種別 / 原因分類を返す。
    """
    ref_kind = cand.get("ref_kind") or ""
    nid = cand.get("notion_id") or ""
    raw_url = cand.get("url") or ""
    anchor = cand.get("anchor") or ""

    if ref_kind.startswith("external_"):
        has_hash = "#" in raw_url
        return {
            "status": "RESOLVED_EXTERNAL_URL",
            "fix_mode": "external",
            "fix_url": raw_url,
            "fix_target_title": cand.get("label") or target_title,
            "fix_target_cid": "",
            "fix_target_space": "",
            "root_cause": "EXTERNAL_URL_WITH_HASH" if has_hash else "EXTERNAL_URL_OTHER",
        }

    if nid and nid in registry_by_nid:
        entry = registry_by_nid[nid]
        eff_sk = entry.get("space_key") or source_space_key
        cid = entry.get("confluence_id") or ""
        nt = entry.get("node_type") or "page"
        is_agg = bool(entry.get("is_agg"))
        same_space = eff_sk.casefold() == source_space_key.casefold()
        same_title = _norm_cf(entry.get("title") or "") == _norm_cf(target_title)

        if is_agg and entry.get("url") and "#" in entry["url"]:
            return {
                "status": "RESOLVED_MIGRATED_AGG_ROW",
                "fix_mode": "agg_row",
                "fix_url": entry["url"],
                "fix_target_title": entry.get("title") or target_title,
                "fix_target_cid": cid,
                "fix_target_space": eff_sk,
                "root_cause": "AGGREGATED_ROW_TARGET" if same_space else "CROSS_SPACE_AGG_ROW",
            }
        if nt == "database" and cid:
            wrapper_id = entry.get("wrapper_page_id") or ""
            fix_url = (
                f"{web_base_url}/spaces/{eff_sk}/pages/{wrapper_id}"
                if wrapper_id
                else (entry.get("url") or f"{web_base_url}/spaces/{eff_sk}/database/{cid}")
            )
            return {
                "status": "RESOLVED_MIGRATED_DB",
                "fix_mode": "database",
                "fix_url": fix_url,
                "fix_target_title": entry.get("title") or target_title,
                "fix_target_cid": wrapper_id or cid,
                "fix_target_space": eff_sk,
                "root_cause": "DATABASE_TARGET" if same_space else "CROSS_SPACE_DB",
            }
        if cid:
            if not same_space:
                rc = "CROSS_SPACE_LINK"
            elif same_title:
                rc = "SAME_SPACE_SAME_TITLE_UNRESOLVED"
            else:
                rc = "RENAMED_OR_CONFLICT_TITLE"
            return {
                "status": "RESOLVED_MIGRATED_PAGE",
                "fix_mode": "page",
                "fix_url": f"{web_base_url}/spaces/{eff_sk}/pages/{cid}",
                "fix_target_title": entry.get("title") or target_title,
                "fix_target_cid": cid,
                "fix_target_space": eff_sk,
                "root_cause": rc,
            }

    if nid:
        return {
            "status": "RESOLVED_UNMIGRATED",
            "fix_mode": "unmigrated",
            "fix_url": _format_notion_web_url(nid, raw_url),
            "fix_target_title": cand.get("label") or target_title,
            "fix_target_cid": "",
            "fix_target_space": "",
            "root_cause": "UNMIGRATED_NOTION_TARGET",
        }

    # notion_id が取れず、URL が Notion の場合（例: ワークスペースホーム等）
    if raw_url:
        return {
            "status": "RESOLVED_EXTERNAL_URL",
            "fix_mode": "external",
            "fix_url": raw_url,
            "fix_target_title": cand.get("label") or target_title,
            "fix_target_cid": "",
            "fix_target_space": "",
            "root_cause": "NOTION_URL_WITHOUT_UUID",
        }

    return {
        "status": "UNRESOLVED_NOT_FOUND_IN_NOTION",
        "fix_mode": "",
        "fix_url": "",
        "fix_target_title": "",
        "fix_target_cid": "",
        "fix_target_space": "",
        "root_cause": "NOTION_LINK_NOT_FOUND",
    }


def match_notion_candidates(
    candidates: List[Dict[str, str]],
    *,
    target_title: str,
    link_label: str,
    registry_by_nid: Dict[str, Dict[str, Any]],
    fetch_title_fn: Optional[Callable[[str, str], str]] = None,
) -> Tuple[List[Dict[str, str]], str]:
    """
    Notion ブロックから抽出した候補リストのうち、Confluence の `(target_title, link_label)` に
    一致するものを優先度付きで絞り込む。
    Returns: (matched_candidates, match_tier)
    """
    want_keys: List[str] = []
    label_cf = _norm_cf(link_label)
    title_cf = _norm_cf(target_title)
    if label_cf:
        want_keys.append(label_cf)
    if title_cf and title_cf not in want_keys:
        want_keys.append(title_cf)
    if not want_keys:
        return [], "no_key"

    def _dedup_by_target(items: List[Dict[str, str]]) -> List[Dict[str, str]]:
        out: List[Dict[str, str]] = []
        seen_t: Set[Tuple[str, str]] = set()
        for it in items:
            nid = it.get("notion_id") or ""
            url = it.get("url") or ""
            if it.get("ref_kind", "").startswith("external_"):
                tk = ("ext", url)
            elif nid:
                tk = ("nid", nid)
            else:
                tk = ("url", url)
            if tk not in seen_t:
                seen_t.add(tk)
                out.append(it)
        return out

    # Tier 1: link_label と Notion 側ラベル完全一致
    if label_cf:
        t1 = [c for c in candidates if _norm_cf(c.get("label") or "") == label_cf]
        if t1:
            return _dedup_by_target(t1), "exact_link_label"

    # Tier 2: target_title と Notion 側ラベル完全一致
    if title_cf:
        t2 = [c for c in candidates if _norm_cf(c.get("label") or "") == title_cf]
        if t2:
            return _dedup_by_target(t2), "exact_target_title"

    # Tier 3: registry.json 上の title / raw_title と完全一致（link_to_page 等のラベル空候補も拾える）
    t3: List[Dict[str, str]] = []
    for c in candidates:
        nid = c.get("notion_id") or ""
        if not nid or nid not in registry_by_nid:
            continue
        ent = registry_by_nid[nid]
        cand_keys = {_norm_cf(ent.get("title") or ""), _norm_cf(ent.get("raw_title") or "")}
        cand_keys.discard("")
        if any(wk in cand_keys for wk in want_keys):
            t3.append(c)
    if t3:
        return _dedup_by_target(t3), "exact_registry_title"

    # Tier 4: ラベル空の link_to_page / mention / notion_text_link のみ Notion API でタイトル補完
    if fetch_title_fn is not None:
        t4: List[Dict[str, str]] = []
        for c in candidates:
            if c.get("label"):
                continue
            nid = c.get("notion_id") or ""
            if not nid or nid in registry_by_nid:
                continue
            fetched = fetch_title_fn(nid, c.get("ref_kind") or "")
            if fetched:
                c_copy = dict(c)
                c_copy["label"] = fetched
                if _norm_cf(fetched) in want_keys:
                    t4.append(c_copy)
        if t4:
            return _dedup_by_target(t4), "exact_api_fetched_title"

    # Tier 5: 外部URLで末尾 # を含む + ラベルが欠落/URLそのままの場合等の補助確認
    t5 = [
        c for c in candidates
        if c.get("label") and any(
            (wk in _norm_cf(c["label"]) or _norm_cf(c["label"]) in wk)
            for wk in want_keys
            if len(wk) >= 2 and len(_norm_cf(c["label"])) >= 2
        )
    ]
    if t5:
        return _dedup_by_target(t5), "partial_label"

    return [], "none"


def patch_adf_with_notion_fixes(
    adf_doc: Any,
    fix_by_key: Dict[Tuple[Any, ...], Dict[str, str]],
    default_space_key: str = "",
    valid_row_nids: Optional[Set[str]] = None,
) -> Tuple[Any, int]:
    """
    ADF JSON 内の createpage.action リンクを Notion 確定済みターゲットで置換する。
    キー形式:
    - 4タプル `(row_nid, space_key_cf, target_title_cf, link_label_cf)`（行スコープ厳密一致）
    - 3タプル `(space_key_cf, target_title_cf, link_label_cf)`（後方互換・ページ全体）
    `link_label_cf == ""` はカードノード（inlineCard/blockCard）または空ラベルリンクのみに厳密一致させ、
    非空ラベルの text_link へ誤適用しない。
    `expand` / `nestedExpand` / `bodiedExtension` の前後で `current_row_nid` を退避・復元する。
    """
    replaced = 0
    current_row_nid = ""

    def _lookup(row_nid: str, sk: str, title: str, label: str) -> Optional[Dict[str, str]]:
        eff_sk = (sk or default_space_key).strip().casefold()
        t_cf = _norm_cf(title)
        l_cf = _norm_cf(label)
        hit = fix_by_key.get((row_nid, eff_sk, t_cf, l_cf))
        if hit is not None:
            return hit
        return fix_by_key.get((eff_sk, t_cf, l_cf))

    def _build_unmigrated_nodes(label: str, url: str, orig_marks: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        marks = [m for m in (orig_marks or []) if not (isinstance(m, dict) and m.get("type") == "link")]
        link_mark = {"type": "link", "attrs": {"href": url}}
        return [
            {"type": "text", "text": label, "marks": marks + [link_mark]},
            {"type": "text", "text": "（⚠️ 移行対象外ページ）"},
        ]

    def _walk_list(items: List[Any]) -> List[Any]:
        nonlocal replaced, current_row_nid
        out: List[Any] = []
        for it in items:
            if not isinstance(it, dict):
                out.append(it)
                continue
            ntype = str(it.get("type") or "")
            found_nid = _extract_valid_anchor_row_nid(it, valid_row_nids=valid_row_nids)
            if found_nid:
                current_row_nid = found_nid

            if ntype in ("inlineCard", "blockCard"):
                u = str((it.get("attrs") or {}).get("url") or "")
                parsed = parse_createpage_url(u)
                if parsed:
                    sk, title = parsed
                    fix = _lookup(current_row_nid, sk, title, "")
                    if fix:
                        replaced += 1
                        mode = fix.get("mode") or ""
                        lbl = fix.get("label") or title
                        if mode == "unmigrated":
                            if ntype == "blockCard":
                                out.append({
                                    "type": "paragraph",
                                    "content": _build_unmigrated_nodes(lbl, fix["url"]),
                                })
                            else:
                                out.extend(_build_unmigrated_nodes(lbl, fix["url"]))
                            continue
                        if mode in ("agg_row", "external"):
                            link_node = {
                                "type": "text",
                                "text": lbl,
                                "marks": [{"type": "link", "attrs": {"href": fix["url"]}}],
                            }
                            if ntype == "blockCard":
                                out.append({"type": "paragraph", "content": [link_node]})
                            else:
                                out.append(link_node)
                            continue
                        new_node = dict(it)
                        new_attrs = dict(it.get("attrs") or {})
                        new_attrs.pop("__confluenceMetadata", None)
                        new_attrs["url"] = fix["url"]
                        new_node["attrs"] = new_attrs
                        out.append(new_node)
                        continue

            marks = it.get("marks")
            if isinstance(marks, list):
                matched_fix: Optional[Dict[str, str]] = None
                for m in marks:
                    if isinstance(m, dict) and m.get("type") == "link":
                        href = str((m.get("attrs") or {}).get("href") or "")
                        parsed = parse_createpage_url(href)
                        if parsed:
                            sk, title = parsed
                            fix = _lookup(current_row_nid, sk, title, str(it.get("text") or ""))
                            if fix:
                                matched_fix = fix
                                break
                if matched_fix is not None:
                    replaced += 1
                    if matched_fix.get("mode") == "unmigrated":
                        lbl = str(it.get("text") or matched_fix.get("label") or "")
                        out.extend(_build_unmigrated_nodes(lbl, matched_fix["url"], marks))
                        continue
                    new_marks = []
                    for m in marks:
                        if isinstance(m, dict) and m.get("type") == "link":
                            href = str((m.get("attrs") or {}).get("href") or "")
                            if parse_createpage_url(href):
                                nm = dict(m)
                                na = dict(m.get("attrs") or {})
                                na.pop("__confluenceMetadata", None)
                                na["href"] = matched_fix["url"]
                                nm["attrs"] = na
                                new_marks.append(nm)
                                continue
                        new_marks.append(m)
                    new_node = dict(it)
                    new_node["marks"] = new_marks
                    if "content" in it and isinstance(it["content"], list):
                        if ntype in _SCOPED_ADF_CONTAINERS:
                            saved_row_nid = current_row_nid
                            try:
                                new_node["content"] = _walk_list(it["content"])
                            finally:
                                current_row_nid = saved_row_nid
                        else:
                            new_node["content"] = _walk_list(it["content"])
                    out.append(new_node)
                    continue

            new_node = dict(it)
            if "content" in it and isinstance(it["content"], list):
                if ntype in _SCOPED_ADF_CONTAINERS:
                    saved_row_nid = current_row_nid
                    try:
                        new_node["content"] = _walk_list(it["content"])
                    finally:
                        current_row_nid = saved_row_nid
                else:
                    new_node["content"] = _walk_list(it["content"])
            out.append(new_node)
        return out

    if isinstance(adf_doc, dict) and isinstance(adf_doc.get("content"), list):
        new_doc = dict(adf_doc)
        new_doc["content"] = _walk_list(adf_doc["content"])
        return new_doc, replaced
    if isinstance(adf_doc, list):
        return _walk_list(adf_doc), replaced
    return adf_doc, 0


def _pick_source_notion_ids(
    cid_entries: List[Dict[str, Any]],
    row_nid: str,
    section_heading: str,
    storage_row_map: Dict[str, List[str]],
    target_title: str,
) -> Tuple[List[str], str]:
    """
    Confluence source_id と ADF 出現箇所情報から、調査対象の Notion ソース UUID リストを決定する。
    Returns: (notion_ids, how_picked)
    """
    if row_nid and len(row_nid) == 32:
        return [row_nid], "adf_row_anchor"

    st_hits = storage_row_map.get(_norm_cf(target_title)) or []
    if st_hits:
        return list(st_hits), "storage_row_anchor"

    if not cid_entries:
        return [], "source_not_in_registry"

    non_agg = [e["notion_id"] for e in cid_entries if e.get("notion_id") and not e.get("is_agg")]
    agg = [e for e in cid_entries if e.get("notion_id") and e.get("is_agg")]

    if len(non_agg) == 1 and not agg:
        return non_agg, "registry_unique"

    if agg and section_heading:
        h_cf = _norm_heading_cf(section_heading)
        matched = [
            e["notion_id"]
            for e in agg
            if h_cf and (
                _norm_heading_cf(e.get("title") or "") == h_cf
                or _norm_heading_cf(e.get("raw_title") or "") == h_cf
            )
        ]
        if matched:
            return list(dict.fromkeys(matched)), "heading_match"

    all_nids = list(dict.fromkeys(e["notion_id"] for e in cid_entries if e.get("notion_id")))
    if len(all_nids) <= 5:
        return all_nids, "registry_small_set"
    return [], f"source_ambiguous_agg({len(all_nids)})"


def _normalize_space_keys(raw_keys: List[str], env_default: str) -> List[str]:
    out: List[str] = []
    for raw in raw_keys:
        for part in str(raw or "").split(","):
            sk = part.strip()
            if sk and sk not in out:
                out.append(sk)
    if not out and env_default:
        out.append(env_default.strip())
    return out


def _apply_notion_fixes_for_space(
    session: requests.Session,
    base_url: str,
    auth: Tuple[str, str],
    space_key: str,
    audit_rows: List[Dict[str, Any]],
    verify_page_exists: Optional[Callable[[str], bool]] = None,
    verify_database_exists: Optional[Callable[[str], bool]] = None,
    valid_row_nids_by_page: Optional[Dict[str, Set[str]]] = None,
) -> Tuple[int, int]:
    applicable_statuses = {
        "RESOLVED_MIGRATED_PAGE",
        "RESOLVED_MIGRATED_DB",
        "RESOLVED_MIGRATED_AGG_ROW",
        "RESOLVED_UNMIGRATED",
        "RESOLVED_EXTERNAL_URL",
    }
    by_page: Dict[str, Dict[Tuple[str, str, str, str], Dict[str, str]]] = defaultdict(dict)
    conflict_keys_by_page: Dict[str, Set[Tuple[str, str, str, str]]] = defaultdict(set)
    rows_by_page: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for r in audit_rows:
        if r.get("source_space_key") != space_key:
            continue
        res_st = r.get("notion_resolution") or ""
        if res_st not in applicable_statuses or not r.get("notion_fix_url"):
            continue
        cid = str(r.get("notion_fix_cid") or "").strip()
        if res_st == "RESOLVED_MIGRATED_PAGE" and cid and verify_page_exists is not None:
            if not verify_page_exists(cid):
                r["applied"] = "skipped_target_page_missing"
                continue
        if res_st == "RESOLVED_MIGRATED_DB" and cid and verify_database_exists is not None:
            mode_url = str(r.get("notion_fix_url") or "")
            is_wrapper_page = "/pages/" in mode_url
            ok = verify_page_exists(cid) if (is_wrapper_page and verify_page_exists is not None) else verify_database_exists(cid)
            if not ok:
                r["applied"] = "skipped_target_db_missing"
                continue
        pid = r["source_id"]
        k = (
            str(r.get("row_nid") or ""),
            r["target_space_key"].casefold(),
            _norm_cf(r["target_title"]),
            _norm_cf(r.get("link_label") or ""),
        )
        new_val = {
            "url": r["notion_fix_url"],
            "label": r.get("link_label") or r["target_title"],
            "mode": r["notion_fix_mode"],
        }
        prev = by_page[pid].get(k)
        if prev is not None and (prev["url"] != new_val["url"] or prev["mode"] != new_val["mode"]):
            conflict_keys_by_page[pid].add(k)
        else:
            by_page[pid][k] = new_val
        rows_by_page[pid].append(r)

    updated_pages = 0
    failed_pages = 0
    for pid, fix_map in by_page.items():
        for ck in conflict_keys_by_page.get(pid, set()):
            fix_map.pop(ck, None)
            for r in rows_by_page[pid]:
                rk = (
                    str(r.get("row_nid") or ""),
                    r["target_space_key"].casefold(),
                    _norm_cf(r["target_title"]),
                    _norm_cf(r.get("link_label") or ""),
                )
                if rk == ck:
                    r["applied"] = "skipped_same_page_conflict"
        if not fix_map:
            continue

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
            patched_doc, replaced_cnt = patch_adf_with_notion_fixes(
                adf_doc,
                fix_map,
                default_space_key=space_key,
                valid_row_nids=(valid_row_nids_by_page.get(pid) if valid_row_nids_by_page else None),
            )
            if replaced_cnt == 0:
                ok = True
                for r in rows_by_page[pid]:
                    if not r.get("applied"):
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
                    if not r.get("applied"):
                        r["applied"] = f"updated(v{ver + 1})"
                print(f"[UPDATED] {space_key} [{title}] (ID:{pid}, v{ver + 1}, 置換={replaced_cnt}箇所)")
                break
            if put_res.status_code == 409:
                time.sleep(1.0)
                continue
            last_err = f"PUT HTTP {put_res.status_code} - {put_res.text[:200]}"
            break

        if not ok:
            failed_pages += 1
            for r in rows_by_page[pid]:
                if not r.get("applied"):
                    r["applied"] = f"error:{last_err}"
            print(f"[ERROR] {space_key} page {pid} 更新失敗: {last_err}", file=sys.stderr)

    return updated_pages, failed_pages


def main(argv: Optional[List[str]] = None) -> int:
    from dotenv import load_dotenv

    load_dotenv(".env")
    parser = argparse.ArgumentParser(
        description="list_undefined_links.py 検出結果を全件 Notion API / api_backfill で検証・分類し、安全に修復します。"
    )
    parser.add_argument("project_id", nargs="?", default="", help="プロジェクト ID またはディレクトリパス（--registry のみ指定時は省略可）")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ（既定: projects）")
    parser.add_argument("--space-key", action="append", default=[], help="対象スペースキー（複数指定またはカンマ区切り可。省略時はプロジェクト内の全スペース）")
    parser.add_argument("--registry", action="append", default=[], help="registry.json パス（複数指定可）")
    parser.add_argument("--env", choices=("test", "prod"), default="prod", help="対象環境（既定: prod）")
    parser.add_argument("--cache", default="", help="単一スペース時のキャッシュ JSON パス")
    parser.add_argument("--refresh-cache", action="store_true", help="キャッシュを無視して Confluence から再取得する")
    parser.add_argument("--no-cache", action="store_true", help="キャッシュの読み書きを行わない")
    parser.add_argument("--verify-view", action="store_true", help="AUTO_FIX_* 候補に対して body-format=view 検証を行う（--apply 時は自動有効）")
    parser.add_argument("--include-false-positives", action="store_true", help="FALSE_POSITIVE_* も Notion 検証対象に含める")
    parser.add_argument("--notion-token", default="", help="Notion API トークン（既定: .env の NOTION_TOKEN）")
    parser.add_argument("--no-backfill-cache", action="store_true", help="api_backfill キャッシュを使わず全件 Notion API から取得する")
    parser.add_argument("--rate-limit", type=float, default=3.0, help="Notion API レート上限 req/s（既定: 3.0）")
    parser.add_argument("--max-depth", type=int, default=8, help="Notion ブロック再帰取得の最大深度（既定: 8）")
    parser.add_argument("--csv", default="", help="結果 CSV 出力パス")
    parser.add_argument("--apply", action="store_true", help="Notion 側で一意確定できたリンクを Confluence へ反映する（既定: DRY-RUN）")
    args = parser.parse_args(argv)

    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir) if args.project_id else ""
    space_keys = _normalize_space_keys(args.space_key, "")
    if not space_keys and proj_dir:
        space_keys = get_project_space_keys(proj_dir, env=args.env)
    if not space_keys:
        space_keys = _normalize_space_keys([], os.environ.get("CONFLUENCE_SPACE_KEY", ""))
    if not space_keys:
        parser.error("--space-key を指定するか、プロジェクト設定（project.json / groups.csv）または .env の CONFLUENCE_SPACE_KEY を設定してください。")

    notion_token = (args.notion_token or os.environ.get("NOTION_TOKEN") or "").strip()
    if not notion_token:
        parser.error("--notion-token を指定するか .env に NOTION_TOKEN を設定してください。")

    reg_paths: List[str] = list(args.registry)
    if proj_dir:
        p = os.path.join(proj_dir, args.env, "registry.json")
        if p not in reg_paths:
            reg_paths.append(p)
    if not reg_paths:
        parser.error("project_id または --registry が必要です。")

    base_url = (os.environ.get("CONFLUENCE_API_URL") or os.environ.get("CONFLUENCE_URL") or "").strip().rstrip("/")
    web_base_url = (os.environ.get("CONFLUENCE_URL") or base_url).strip().rstrip("/")
    if base_url and not base_url.endswith("/wiki"):
        base_url = f"{base_url}/wiki"
    if web_base_url and not web_base_url.endswith("/wiki"):
        web_base_url = f"{web_base_url}/wiki"
    username = (os.environ.get("CONFLUENCE_USERNAME") or os.environ.get("CONFLUENCE_SCOPED_USERNAME") or "").strip()
    conf_token = (os.environ.get("CONFLUENCE_API_TOKEN") or os.environ.get("CONFLUENCE_SCOPED_API_TOKEN") or "").strip()
    if not (base_url and username and conf_token):
        raise RuntimeError("Confluence 認証情報が .env に見つかりません。")

    auth = (username, conf_token)
    session = requests.Session()
    notion_client = NotionBackfillClient(notion_token, rate_limit=args.rate_limit)

    reg_entries = load_registry_entries(reg_paths, default_space_key=space_keys[0])
    registry_by_nid, registry_by_cid = load_registry_index(reg_paths, default_space_key=space_keys[0])
    print(
        f"[INFO] レジストリ読み込み: {len(registry_by_nid)} notion_id / {len(registry_by_cid)} confluence_id ({', '.join(reg_paths)})",
        file=sys.stderr,
    )

    page_exists_cache: Dict[str, bool] = {}
    db_exists_cache: Dict[str, bool] = {}

    def _verify_page_exists(cid: str) -> bool:
        if cid in page_exists_cache:
            return page_exists_cache[cid]
        r = _http_request_with_retry(session, "get", f"{base_url}/api/v2/pages/{cid}", auth=auth, timeout=20)
        ok = r.status_code == 200 and str((r.json() or {}).get("status") or "").lower() == "current"
        page_exists_cache[cid] = ok
        return ok

    def _verify_database_exists(cid: str) -> bool:
        if cid in db_exists_cache:
            return db_exists_cache[cid]
        r = _http_request_with_retry(session, "get", f"{base_url}/api/v2/databases/{cid}", auth=auth, timeout=20)
        ok = r.status_code == 200 and str((r.json() or {}).get("status") or "current").lower() == "current"
        db_exists_cache[cid] = ok
        return ok

    def _fetch_view_html(pid: str) -> Optional[str]:
        r = _http_request_with_retry(
            session, "get", f"{base_url}/api/v2/pages/{pid}", auth=auth, params={"body-format": "view"}, timeout=30
        )
        if r.status_code != 200:
            return None
        return str(((r.json() or {}).get("body") or {}).get("view", {}).get("value") or "")

    # 1. 各スペースの検出結果と対象リンク元ページの ADF を収集
    do_verify_view = bool(args.verify_view or args.apply)
    active_items: List[Dict[str, Any]] = []
    adf_cache: Dict[str, Any] = {}
    storage_row_map_cache: Dict[str, Dict[str, List[str]]] = {}

    for sk in space_keys:
        cache_path = ""
        if not args.no_cache:
            if args.cache and len(space_keys) == 1:
                cache_path = args.cache
            elif proj_dir:
                safe_sk = re.sub(r"[^A-Za-z0-9_.-]+", "_", sk)
                cache_path = os.path.join(proj_dir, args.env, "runs", f"undefined_links_cache_{safe_sk}.json")
            else:
                safe_sk = re.sub(r"[^A-Za-z0-9_.-]+", "_", sk)
                cache_path = os.path.join("reports", f"undefined_links_cache_{safe_sk}.json")

        snapshot: Optional[Dict[str, Any]] = None
        if cache_path and not args.refresh_cache:
            snapshot = load_scan_cache(cache_path, expected_space_key=sk)
            if snapshot is not None:
                print(
                    f"[CACHE] {sk}: キャッシュ読み込み ({snapshot.get('page_count')} ページ, 候補={len(snapshot.get('pages_with_createpage') or [])})",
                    file=sys.stderr,
                )
        if snapshot is None:
            space_id = _get_space_id(session, base_url, auth, sk)
            if not space_id:
                print(f"[ERROR] スペース {sk!r} が見つかりませんでした。", file=sys.stderr)
                return 2
            snapshot = _fetch_space_snapshot_streaming(
                session, base_url, auth, space_id, space_key=sk, progress_label=sk
            )
            if cache_path:
                save_scan_cache(cache_path, snapshot)

        findings = classify_snapshot_undefined_links(
            snapshot,
            space_key=sk,
            web_base_url=web_base_url,
            registry_entries=reg_entries,
            verify_page_exists=_verify_page_exists,
            verify_database_exists=_verify_database_exists,
            fetch_view_html=(_fetch_view_html if do_verify_view else None),
        )
        for f_row in findings:
            if not args.include_false_positives and f_row["classification"].startswith("FALSE_POSITIVE_"):
                continue
            item = dict(f_row)
            item["source_space_key"] = sk
            active_items.append(item)

    if not active_items:
        print("検証対象の UNDEFINED リンクは 0 件です。")
        return 0

    unique_src_ids = sorted({it["source_id"] for it in active_items if it.get("source_id")})
    print(
        f"[INFO] Notion 検証対象: {len(active_items)} 件（ユニークリンク元ページ={len(unique_src_ids)} 枚）",
        file=sys.stderr,
    )

    # 2. リンク元ページの ADF を取得し、createpage.action の出現箇所・row アンカー・表示ラベルを特定
    occ_by_src: Dict[str, List[Dict[str, str]]] = {}
    for idx, pid in enumerate(unique_src_ids, start=1):
        print(f"\r[ADF] {idx}/{len(unique_src_ids)} ページ取得中...", end="", file=sys.stderr, flush=True)
        r = _http_request_with_retry(
            session, "get", f"{base_url}/api/v2/pages/{pid}", auth=auth, params={"body-format": "atlas_doc_format"}, timeout=30
        )
        if r.status_code != 200:
            occ_by_src[pid] = []
            continue
        raw_adf = (((r.json() or {}).get("body") or {}).get("atlas_doc_format") or {}).get("value") or "{}"
        try:
            doc = json.loads(raw_adf) if isinstance(raw_adf, str) else raw_adf
        except Exception:
            doc = {}
        adf_cache[pid] = doc
        sk_of_pid = next((it["source_space_key"] for it in active_items if it["source_id"] == pid), space_keys[0])
        cid_ents = registry_by_cid.get(pid) or []
        valid_nids: Optional[Set[str]] = (
            {e["notion_id"] for e in cid_ents if e.get("notion_id") and len(e["notion_id"]) == 32}
            if cid_ents
            else None
        )
        occs = extract_adf_createpage_occurrences(
            doc,
            default_space_key=sk_of_pid,
            valid_row_nids=valid_nids,
        )
        occ_by_src[pid] = occs

        # 集約詳細ページで ADF に row-<32hex> が見当たらなければ Storage HTML で補完
        if len(cid_ents) > 1 and occs and not any(o.get("row_nid") for o in occs):
            sr = _http_request_with_retry(
                session, "get", f"{base_url}/api/v2/pages/{pid}", auth=auth, params={"body-format": "storage"}, timeout=30
            )
            if sr.status_code == 200:
                sval = str((((sr.json() or {}).get("body") or {}).get("storage") or {}).get("value") or "")
                storage_row_map_cache[pid] = extract_storage_row_anchors_for_titles(sval, valid_row_nids=valid_nids)
    print("", file=sys.stderr)

    # 3. 出現箇所ごとの調査対象 Notion UUID を確定し、api_backfill を優先ロード
    work_units: List[Dict[str, Any]] = []
    needed_nids: Set[str] = set()
    for it in active_items:
        pid = it["source_id"]
        sk = it["source_space_key"]
        tgt_sk = it["target_space_key"]
        tgt_title = it["target_title"]
        t_cf = _norm_cf(tgt_title)
        matching_occs = [
            o for o in occ_by_src.get(pid, [])
            if (o["space_key"] or sk).casefold() == tgt_sk.casefold() and _norm_cf(o["title"]) == t_cf
        ]
        if not matching_occs:
            matching_occs = [{
                "kind": it.get("adf_node_types") or "",
                "space_key": tgt_sk,
                "title": tgt_title,
                "raw_url": it.get("sample_raw_url") or "",
                "link_label": "",
                "section_heading": "",
                "row_nid": "",
                "context_snippet": "",
            }]

        # 同一ページ・同一 (tgt_sk, tgt_title, row_nid, link_label) は 1 単位にまとめる
        grouped_occs: Dict[Tuple[str, str], List[Dict[str, str]]] = defaultdict(list)
        for o in matching_occs:
            grouped_occs[(o.get("row_nid") or "", o.get("link_label") or "")].append(o)

        cid_ents = registry_by_cid.get(pid) or []
        st_map = storage_row_map_cache.get(pid) or {}
        for (row_nid, link_label), o_list in grouped_occs.items():
            sample_o = o_list[0]
            src_nids, how_picked = _pick_source_notion_ids(
                cid_ents, row_nid, sample_o.get("section_heading") or "", st_map, tgt_title
            )
            needed_nids.update(src_nids)
            work_units.append({
                "finding": it,
                "row_nid": row_nid,
                "link_label": link_label,
                "section_heading": sample_o.get("section_heading") or "",
                "context_snippet": sample_o.get("context_snippet") or "",
                "occurrence_count": len(o_list),
                "source_nids": src_nids,
                "source_pick_method": how_picked,
            })

    backfill_blocks: Dict[str, List[Dict[str, Any]]] = {}
    if proj_dir and not args.no_backfill_cache and needed_nids:
        bf_dir = get_api_backfill_dir(proj_dir)
        print(f"[INFO] api_backfill キャッシュを検索中（対象 Notion ID={len(needed_nids)} 件）...", file=sys.stderr)
        backfill_blocks = load_needed_backfill_blocks(bf_dir, needed_nids)
        print(f"[INFO] api_backfill ヒット: {len(backfill_blocks)}/{len(needed_nids)} 件", file=sys.stderr)

    # 4. 不足分の Notion ブロックを Notion API で取得（1 UUID につき 1 回のみ）
    notion_blocks_cache: Dict[str, Tuple[str, List[Dict[str, Any]], str]] = {}
    for nid, blks in backfill_blocks.items():
        notion_blocks_cache[nid] = ("api_backfill", blks, "ok")

    api_nids = sorted(n for n in needed_nids if n not in notion_blocks_cache)
    for idx, nid in enumerate(api_nids, start=1):
        print(f"\r[NOTION-API] {idx}/{len(api_nids)} ページ本文取得中...", end="", file=sys.stderr, flush=True)
        res = notion_client.fetch_block_children_recursive(nid, max_depth=args.max_depth)
        st = str(res.get("status") or "error")
        if st == "ok":
            notion_blocks_cache[nid] = ("notion_api", list(res.get("blocks") or []), "ok")
        else:
            http_st = res.get("http_status")
            err_tag = f"{st}({http_st})" if http_st else st
            notion_blocks_cache[nid] = ("notion_api", [], err_tag)
    if api_nids:
        print("", file=sys.stderr)

    title_meta_cache: Dict[str, str] = {}

    def _fetch_target_title(nid: str, ref_kind: str) -> str:
        if nid in title_meta_cache:
            return title_meta_cache[nid]
        if "database" in ref_kind:
            meta = notion_client.fetch_database_meta(nid)
        else:
            meta = notion_client.fetch_page_meta(nid)
        t = str(meta.get("title") or "").strip() if meta.get("status") == "ok" else ""
        title_meta_cache[nid] = t
        return t

    # 5. 各ユニットについて Notion 候補を照合し、原因・解決先・list_undefined_links との整合性を記録
    audit_rows: List[Dict[str, Any]] = []
    for wu in work_units:
        it = wu["finding"]
        src_nids = wu["source_nids"]
        all_cands: List[Dict[str, str]] = []
        data_sources: Set[str] = set()
        fetch_errors: List[str] = []
        for snid in src_nids:
            dsrc, blks, st = notion_blocks_cache.get(snid, ("none", [], "missing"))
            data_sources.add(dsrc)
            if st != "ok":
                fetch_errors.append(f"{snid}:{st}")
            elif blks:
                all_cands.extend(extract_notion_link_candidates(blks))

        notion_res = "UNRESOLVED_SOURCE_ERROR"
        root_cause = wu["source_pick_method"].upper()
        match_tier = ""
        fix_mode = ""
        fix_url = ""
        fix_title = ""
        fix_cid = ""
        fix_space = ""
        matched_nid = ""
        matched_ref_kind = ""
        matched_url = ""
        matched_label = ""
        cand_summary = ""
        auto_fix_check = ""

        if src_nids:
            if not all_cands and fetch_errors and len(fetch_errors) == len(src_nids):
                notion_res = "UNRESOLVED_SOURCE_ERROR"
                root_cause = f"SOURCE_INACCESSIBLE:{','.join(fetch_errors)}"
            else:
                matched, match_tier = match_notion_candidates(
                    all_cands,
                    target_title=it["target_title"],
                    link_label=wu["link_label"],
                    registry_by_nid=registry_by_nid,
                    fetch_title_fn=_fetch_target_title,
                )
                if not matched:
                    notion_res = "UNRESOLVED_NOT_FOUND_IN_NOTION"
                    root_cause = "NOTION_LINK_NOT_FOUND"
                    cand_summary = f"total_links_on_notion={len(all_cands)}"
                elif len(matched) == 1 and match_tier != "partial_label":
                    c = matched[0]
                    resolved = _resolve_target_from_notion_candidate(
                        c,
                        registry_by_nid,
                        web_base_url=web_base_url,
                        source_space_key=it["source_space_key"],
                        target_title=it["target_title"],
                    )
                    notion_res = resolved["status"]
                    root_cause = resolved["root_cause"]
                    fix_mode = resolved["fix_mode"]
                    fix_url = resolved["fix_url"]
                    fix_title = resolved["fix_target_title"]
                    fix_cid = resolved["fix_target_cid"]
                    fix_space = resolved["fix_target_space"]
                    matched_nid = c.get("notion_id") or ""
                    matched_ref_kind = c.get("ref_kind") or ""
                    matched_url = c.get("url") or ""
                    matched_label = c.get("label") or ""
                else:
                    notion_res = "AMBIGUOUS_NOTION"
                    root_cause = f"MULTIPLE_NOTION_MATCHES({match_tier})"
                    cand_summary = "; ".join(
                        f"{c.get('ref_kind')}:{c.get('notion_id') or c.get('url')}({c.get('label')})"
                        for c in matched[:5]
                    )

        # list_undefined_links.py の AUTO_FIX_* と Notion 確定結果の突き合わせ
        if it["classification"].startswith("AUTO_FIX_"):
            if notion_res in ("RESOLVED_MIGRATED_PAGE", "RESOLVED_MIGRATED_DB", "RESOLVED_MIGRATED_AGG_ROW") and fix_url:
                if it.get("fix_url") == fix_url:
                    auto_fix_check = "MATCH"
                else:
                    auto_fix_check = "CONFLICT_DIFF_URL"
            elif notion_res in ("RESOLVED_UNMIGRATED", "RESOLVED_EXTERNAL_URL"):
                auto_fix_check = "CONFLICT_WRONG_TARGET_TYPE"
            else:
                auto_fix_check = "UNVERIFIED"

        audit_rows.append({
            "source_space_key": it["source_space_key"],
            "list_classification": it["classification"],
            "auto_fix_check": auto_fix_check,
            "notion_resolution": notion_res,
            "root_cause": root_cause,
            "match_tier": match_tier,
            "source_id": it["source_id"],
            "source_title": it["source_title"],
            "row_nid": wu.get("row_nid") or "",
            "source_notion_ids": ",".join(src_nids[:5]),
            "source_pick_method": wu["source_pick_method"],
            "data_source": ",".join(sorted(data_sources)),
            "target_space_key": it["target_space_key"],
            "target_title": it["target_title"],
            "link_label": wu["link_label"],
            "section_heading": wu["section_heading"],
            "occurrence_count": wu["occurrence_count"],
            "matched_ref_kind": matched_ref_kind,
            "matched_notion_id": matched_nid,
            "matched_notion_url": matched_url,
            "matched_notion_label": matched_label,
            "notion_fix_mode": fix_mode,
            "notion_fix_url": fix_url,
            "notion_fix_space": fix_space,
            "notion_fix_cid": fix_cid,
            "notion_fix_title": fix_title,
            "list_fix_url": it.get("fix_url") or "",
            "candidates": cand_summary or (it.get("candidates") or ""),
            "context_snippet": wu["context_snippet"],
            "applied": "",
        })

    # サマリー出力
    by_res: Dict[str, int] = defaultdict(int)
    by_rc: Dict[str, int] = defaultdict(int)
    by_check: Dict[str, int] = defaultdict(int)
    for r in audit_rows:
        by_res[r["notion_resolution"]] += 1
        by_rc[r["root_cause"]] += 1
        if r["auto_fix_check"]:
            by_check[r["auto_fix_check"]] += 1

    print(f"\n=== Notion 検証結果サマリー ({len(audit_rows)} ユニット) ===")
    for k, v in sorted(by_res.items(), key=lambda x: (-x[1], x[0])):
        print(f"  - {k:34s}: {v} 件")

    print("\n=== 推定原因別内訳 ===")
    for k, v in sorted(by_rc.items(), key=lambda x: (-x[1], x[0])):
        print(f"  - {k:38s}: {v} 件")

    if by_check:
        print("\n=== list_undefined_links AUTO_FIX_* との整合性チェック ===")
        for k, v in sorted(by_check.items(), key=lambda x: (-x[1], x[0])):
            print(f"  - {k:34s}: {v} 件")

    if args.apply:
        valid_row_nids_by_page = {
            pid: {e["notion_id"] for e in ents if e.get("notion_id") and len(e["notion_id"]) == 32}
            for pid, ents in registry_by_cid.items()
            if ents
        }
        total_upd = 0
        total_fail = 0
        for sk in space_keys:
            u, fl = _apply_notion_fixes_for_space(
                session,
                base_url,
                auth,
                sk,
                audit_rows,
                verify_page_exists=_verify_page_exists,
                verify_database_exists=_verify_database_exists,
                valid_row_nids_by_page=valid_row_nids_by_page,
            )
            total_upd += u
            total_fail += fl
        print(f"\n適用完了: 更新ページ={total_upd} 件, 失敗={total_fail} 件")
        if total_fail > 0:
            rc_exit = 1
        else:
            rc_exit = 0
    else:
        rc_exit = 0

    csv_path = args.csv
    if not csv_path:
        tag = "_".join(re.sub(r"[^A-Za-z0-9_.-]+", "_", s) for s in space_keys[:2])
        if len(space_keys) > 2:
            tag += f"_plus{len(space_keys) - 2}"
        csv_path = os.path.join("reports", f"undefined_links_notion_audit_{tag}.csv")

    out_dir = os.path.dirname(os.path.abspath(csv_path))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    fieldnames = [
        "source_space_key",
        "list_classification",
        "auto_fix_check",
        "notion_resolution",
        "root_cause",
        "match_tier",
        "source_id",
        "source_title",
        "row_nid",
        "source_notion_ids",
        "source_pick_method",
        "data_source",
        "target_space_key",
        "target_title",
        "link_label",
        "section_heading",
        "occurrence_count",
        "matched_ref_kind",
        "matched_notion_id",
        "matched_notion_url",
        "matched_notion_label",
        "notion_fix_mode",
        "notion_fix_url",
        "notion_fix_space",
        "notion_fix_cid",
        "notion_fix_title",
        "list_fix_url",
        "candidates",
        "context_snippet",
        "applied",
    ]
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(audit_rows)
    print(f"CSV を出力しました: {csv_path}")
    return rc_exit


if __name__ == "__main__":
    raise SystemExit(main())
