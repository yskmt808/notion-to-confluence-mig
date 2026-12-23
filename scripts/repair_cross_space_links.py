#!/usr/bin/env python3
"""レジストリ情報を用いて、別スペース宛の <ri:page> リンクに欠落した ri:space-key を検出・修復するリカバリツール。

デフォルトは DRY-RUN（調査・レポート出力のみ）で動作し、--apply 指定時に Confluence ページを更新します。

使用例:
  # 1. 全スペース横断で DRY-RUN 調査（レポート出力付き）
  python3 scripts/repair_cross_space_links.py \
      --registry projects/myproj/prod/registry.json \
      --output-json reports/cross_space_repair.json \
      --output-md reports/cross_space_repair.md

  # 2. 特定1ページだけで適用テスト
  python3 scripts/repair_cross_space_links.py \
      --registry projects/myproj/prod/registry.json \
      --page-id 123456789 \
      --apply

  # 3. 特定スペース（または全スペース）で本番適用
  python3 scripts/repair_cross_space_links.py \
      --registry projects/myproj/prod/registry.json \
      --source-space SPACEB \
      --workers 4 \
      --checkpoint reports/cross_space_repair_cp.json \
      --apply
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import html
import json
import logging
import os
import re
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from dotenv import load_dotenv

from src.atomic_io import atomic_write_text
from src.importer import ConfluenceClient
from src.registry import extract_space_key_from_url, load_registry_file, normalize_notion_id

logger = logging.getLogger("repair_cross_space_links")

_CDATA_SPLIT_RE = re.compile(r"(<!\[CDATA\[.*?\]\]>)", re.DOTALL)
_RI_PAGE_TAG_RE = re.compile(
    r"<ri:page\b(?P<attrs>[^>]*?)(?P<close>\s*/?)>",
    re.IGNORECASE,
)
_RI_SPACE_KEY_ATTR_RE = re.compile(r"\bri:space-key\s*=", re.IGNORECASE)
_RI_CONTENT_TITLE_ATTR_RE = re.compile(
    r'\bri:content-title\s*=\s*"(?P<dq>[^"]*)"|\bri:content-title\s*=\s*\'(?P<sq>[^\']*)\'',
    re.IGNORECASE,
)
_LINK_BODY_RE = re.compile(
    r"<ac:(?:plain-text-)?link-body\b[^>]*>(.*?)</ac:(?:plain-text-)?link-body>",
    re.IGNORECASE | re.DOTALL,
)
_AC_LINK_OPEN_RE = re.compile(r"<ac:link\b(?P<link_attrs>[^>]*)>", re.IGNORECASE)
_AC_ANCHOR_ATTR_RE = re.compile(
    r'\bac:anchor\s*=\s*"(?P<dq>[^"]*)"|\bac:anchor\s*=\s*\'(?P<sq>[^\']*)\'',
    re.IGNORECASE,
)
_AC_CARD_APPEARANCE_RE = re.compile(
    r'\s*\bac:card-appearance\s*=\s*(?:"[^"]*"|\'[^\']*\')',
    re.IGNORECASE,
)
_ROW_ANCHOR_UUID_RE = re.compile(r"^row-([0-9a-f]{32})$", re.IGNORECASE)
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def _extract_link_body_text(xml_chunk: str, start_pos: int) -> str:
    """<ri:page> タグ直後〜</ac:link> 内のリンク表示テキストを取得する。"""
    end_idx = xml_chunk.lower().find("</ac:link>", start_pos)
    if end_idx == -1:
        return ""
    segment = xml_chunk[start_pos:end_idx]
    bm = _LINK_BODY_RE.search(segment)
    if not bm:
        return ""
    raw = bm.group(1)
    # <![CDATA[...]]> を含む場合もテキストを抽出
    raw = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", raw, flags=re.DOTALL)
    plain = _HTML_TAG_STRIP_RE.sub("", raw)
    return html.unescape(plain).strip()


def _find_enclosing_ac_link_open(xml_chunk: str, ri_page_start: int) -> Optional[re.Match[str]]:
    """<ri:page> タグを囲んでいる直近の <ac:link ...> 開始タグを返す。"""
    lower_prefix = xml_chunk[:ri_page_start].lower()
    open_idx = lower_prefix.rfind("<ac:link")
    if open_idx == -1:
        return None
    close_idx = lower_prefix.rfind("</ac:link>")
    if close_idx > open_idx:
        return None
    m = _AC_LINK_OPEN_RE.match(xml_chunk, open_idx)
    if not m or m.end() > ri_page_start:
        return None
    return m


def _extract_ac_link_anchor(ac_link_match: Optional[re.Match[str]]) -> str:
    """<ac:link ...> 開始タグの ac:anchor 属性値を返す。"""
    if not ac_link_match:
        return ""
    link_attrs = ac_link_match.group("link_attrs") or ""
    am = _AC_ANCHOR_ATTR_RE.search(link_attrs)
    if not am:
        return ""
    val = am.group("dq") if am.group("dq") is not None else am.group("sq")
    return html.unescape(val).strip()


def _is_real_page_entry(entry: Dict[str, Any]) -> bool:
    """レジストリエントリが Confluence の実ページ（DB本体やアンカー行ではない）かどうかを判定する。"""
    if not isinstance(entry, dict):
        return False
    conf_id = str(entry.get("confluence_id") or "").strip()
    if not conf_id:
        return False
    node_type = str(entry.get("node_type") or "page").strip().lower()
    if node_type == "database":
        return False
    if entry.get("aggregated_page_title"):
        return False
    url = str(entry.get("url") or "").strip()
    if url:
        if "#" in url:
            return False
        if "/database/" in url and "/pages/" not in url:
            return False
    return True


def _resolve_target_from_ref(
    ref: Dict[str, Any],
    nodes_by_notion_id: Dict[str, Dict[str, Any]],
    pages_by_conf_id: Dict[str, Dict[str, str]],
) -> Tuple[str, str, str]:
    """resolved_references 1件から (target_title, link_label, target_space_key) を解決する。"""
    ref_type = str(ref.get("ref_type") or "").strip()
    if ref_type == "db_view":
        return "", "", ""
    if ref_type == "link_to_page_db" and not ref.get("is_simple_link"):
        return "", "", ""

    target_nid = normalize_notion_id(ref.get("target_notion_id"))
    target_node = nodes_by_notion_id.get(target_nid) if target_nid else None
    wrapper_node: Optional[Dict[str, Any]] = None

    if isinstance(target_node, dict) and str(target_node.get("node_type") or "").lower() == "database":
        wrapper_node = nodes_by_notion_id.get(f"{target_nid}__wrapper") if target_nid else None
        if not wrapper_node and target_node.get("wrapper_page_id"):
            wpid = str(target_node["wrapper_page_id"]).strip()
            wrapper_node = pages_by_conf_id.get(wpid)

    effective_node = wrapper_node or target_node
    target_title = ""
    if isinstance(effective_node, dict):
        if effective_node.get("aggregated_page_title"):
            target_title = str(effective_node["aggregated_page_title"]).strip()
        else:
            target_title = str(effective_node.get("title") or "").strip()
    if not target_title:
        target_title = str(ref.get("link_label") or ref.get("target_raw_title") or "").strip()

    target_space_key = ""
    for cand_node in (wrapper_node, target_node):
        if isinstance(cand_node, dict):
            sk = str(cand_node.get("space_key") or "").strip()
            if not sk:
                sk = extract_space_key_from_url(
                    cand_node.get("url") or cand_node.get("aggregated_detail_page_url")
                )
            if sk:
                target_space_key = sk
                break
    if not target_space_key:
        target_space_key = extract_space_key_from_url(str(ref.get("resolved_url") or ""))
    if not target_space_key:
        res_cid = str(ref.get("resolved_confluence_id") or "").strip()
        if res_cid and res_cid in pages_by_conf_id:
            target_space_key = str(pages_by_conf_id[res_cid].get("space_key") or "").strip()

    link_label = str(ref.get("link_label") or target_title or "").strip()
    return target_title, link_label, target_space_key


def build_registry_space_index(
    registry_paths: List[str],
    default_space_key: str = "",
) -> Dict[str, Any]:
    """複数レジストリJSONから実ページ一覧・スペース別タイトル集合・集約詳細ページ/アンカー索引・resolved_references索引を構築する。"""
    titles_by_space: Dict[str, Set[str]] = {}
    spaces_by_title: Dict[str, Set[str]] = {}
    pages_by_conf_id: Dict[str, Dict[str, str]] = {}
    nodes_by_notion_id: Dict[str, Dict[str, Any]] = {}
    spaces_by_anchor: Dict[str, Set[str]] = {}
    aggregated_rows_by_title: Dict[str, List[Dict[str, str]]] = {}
    seen_agg_row_targets: Set[Tuple[str, str, str, str]] = set()
    raw_resolved_refs: List[Dict[str, Any]] = []
    resolved_ref_page_ids: Set[str] = set()

    def _register_title(space_key: str, title: str) -> None:
        sk = (space_key or "").strip()
        t = (title or "").strip()
        if sk and t:
            titles_by_space.setdefault(sk, set()).add(t)
            spaces_by_title.setdefault(t, set()).add(sk)

    for reg_path in registry_paths:
        if not reg_path or not os.path.exists(reg_path):
            raise FileNotFoundError(f"レジストリファイルが見つかりません: {reg_path}")
        reg = load_registry_file(reg_path, default_space_key=default_space_key)
        for nid, entry in (reg.get("nodes") or {}).items():
            if not isinstance(entry, dict):
                continue
            norm_nid = normalize_notion_id(entry.get("notion_id") or nid)
            if norm_nid:
                nodes_by_notion_id[norm_nid] = entry
            nodes_by_notion_id[str(nid)] = entry

            url = str(entry.get("url") or "").strip()
            space_key = (
                str(entry.get("space_key") or "").strip()
                or extract_space_key_from_url(url)
                or extract_space_key_from_url(entry.get("aggregated_detail_page_url"))
                or str(default_space_key or "").strip()
            )
            title = str(entry.get("title") or "").strip()
            agg_page_title = str(entry.get("aggregated_page_title") or "").strip()
            agg_detail_title = str(entry.get("aggregated_detail_page_title") or "").strip()
            agg_anchor = str(entry.get("aggregated_anchor") or "").strip()
            if not agg_anchor and "#" in url:
                agg_anchor = url.split("#", 1)[1].strip()

            # 集約詳細ページ自体が __details ノードとして登録されていなくても、
            # DB本体や集約行メタデータからタイトル・スペースを索引化する
            if space_key and agg_page_title:
                _register_title(space_key, agg_page_title)
            if space_key and agg_detail_title:
                _register_title(space_key, agg_detail_title)
            if space_key and agg_anchor:
                spaces_by_anchor.setdefault(agg_anchor, set()).add(space_key)
            if space_key and norm_nid and len(norm_nid) == 32:
                spaces_by_anchor.setdefault(f"row-{norm_nid}", set()).add(space_key)

            # 集約行のタイトル直接参照を解決できるよう索引化
            if space_key and agg_page_title and title:
                dedup_key = (title, space_key, agg_page_title, agg_anchor)
                if dedup_key not in seen_agg_row_targets:
                    seen_agg_row_targets.add(dedup_key)
                    aggregated_rows_by_title.setdefault(title, []).append({
                        "title": title,
                        "space_key": space_key,
                        "aggregated_page_title": agg_page_title,
                        "aggregated_anchor": agg_anchor,
                    })

            if not _is_real_page_entry(entry):
                continue
            conf_id = str(entry.get("confluence_id") or "").strip()
            if not conf_id or not space_key:
                continue
            if title:
                _register_title(space_key, title)
            if conf_id not in pages_by_conf_id:
                pages_by_conf_id[conf_id] = {
                    "confluence_id": conf_id,
                    "space_key": space_key,
                    "title": title,
                    "url": url,
                    "notion_id": str(entry.get("notion_id") or nid),
                }
        for ref in (reg.get("resolved_references") or []):
            if not isinstance(ref, dict):
                continue
            src_cid = str(ref.get("source_confluence_id") or "").strip()
            if src_cid:
                resolved_ref_page_ids.add(src_cid)
                raw_resolved_refs.append(ref)

    resolved_links_by_page: Dict[str, Dict[str, Any]] = {}
    for ref in raw_resolved_refs:
        src_cid = str(ref.get("source_confluence_id") or "").strip()
        target_title, link_label, target_space_key = _resolve_target_from_ref(
            ref,
            nodes_by_notion_id=nodes_by_notion_id,
            pages_by_conf_id=pages_by_conf_id,
        )
        if not src_cid or not target_title or not target_space_key:
            continue
        page_bucket = resolved_links_by_page.setdefault(
            src_cid,
            {"by_title_and_label": {}, "by_title": {}},
        )
        page_bucket["by_title"].setdefault(target_title, set()).add(target_space_key)
        page_bucket["by_title_and_label"].setdefault((target_title, link_label), set()).add(target_space_key)

    return {
        "titles_by_space": titles_by_space,
        "spaces_by_title": spaces_by_title,
        "pages_by_conf_id": pages_by_conf_id,
        "resolved_ref_page_ids": resolved_ref_page_ids,
        "resolved_links_by_page": resolved_links_by_page,
        "spaces_by_anchor": spaces_by_anchor,
        "aggregated_rows_by_title": aggregated_rows_by_title,
        "nodes_by_notion_id": nodes_by_notion_id,
    }


def _lookup_resolved_ref_space(
    resolved_links_for_page: Optional[Dict[str, Any]],
    raw_title: str,
    link_body_text: str,
    allow_title_only_fallback: bool,
) -> str:
    """resolved_references 索引から単一スペースが一意に確定できる場合のみそのスペースキーを返す。"""
    if not resolved_links_for_page:
        return ""
    by_tl = resolved_links_for_page.get("by_title_and_label") or {}
    if link_body_text:
        cands = by_tl.get((raw_title, link_body_text))
        if cands and len(cands) == 1:
            return next(iter(cands))
        if cands and len(cands) > 1:
            return ""
    if allow_title_only_fallback:
        by_t = resolved_links_for_page.get("by_title") or {}
        cands = by_t.get(raw_title)
        if cands and len(cands) == 1:
            return next(iter(cands))
    return ""


def _lookup_anchor_space(
    anchor: str,
    spaces_by_anchor: Optional[Dict[str, Set[str]]],
    nodes_by_notion_id: Optional[Dict[str, Dict[str, Any]]],
) -> str:
    """ac:anchor（row-<32hex> または aggregated_anchor）から単一スペースが一意に確定できる場合のみ返す。"""
    anc = (anchor or "").strip()
    if not anc:
        return ""
    cands: Set[str] = set()
    if spaces_by_anchor and anc in spaces_by_anchor:
        cands.update(s for s in spaces_by_anchor[anc] if s)
    if not cands and nodes_by_notion_id:
        m = _ROW_ANCHOR_UUID_RE.match(anc)
        if m:
            entry = nodes_by_notion_id.get(m.group(1).lower())
            if isinstance(entry, dict):
                sk = str(entry.get("space_key") or "").strip() or extract_space_key_from_url(
                    entry.get("url") or entry.get("aggregated_detail_page_url")
                )
                if sk:
                    cands.add(sk)
    if len(cands) == 1:
        return next(iter(cands))
    return ""


def _build_ri_page_with_space(target_sk: str, attrs: str, close: str) -> str:
    sep = "" if (not attrs or attrs[0].isspace()) else " "
    return f'<ri:page ri:space-key="{html.escape(target_sk)}"{sep}{attrs}{close}>'


def repair_cross_space_links_in_storage(
    storage_body: str,
    current_space_key: str,
    titles_by_space: Dict[str, Set[str]],
    spaces_by_title: Dict[str, Set[str]],
    target_spaces: Optional[Set[str]] = None,
    resolved_links_for_page: Optional[Dict[str, Any]] = None,
    spaces_by_anchor: Optional[Dict[str, Set[str]]] = None,
    aggregated_rows_by_title: Optional[Dict[str, List[Dict[str, str]]]] = None,
    nodes_by_notion_id: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Storage Format XML 内の <ri:page> タグを検査し、一意に別スペースと判明したリンクに ri:space-key を付与する。

    - 集約詳細ページへの <ac:link ac:anchor="row-<uuid>"> はアンカーからスペースを直接確定する。
    - 集約行のタイトルが直接 <ri:page ri:content-title="..."> になっている場合、自スペースに無く
      別スペースの集約行へ一意に確定できるときは、集約詳細ページ＋ac:anchor へ修復する。
    - resolved_links_for_page に一意な解決履歴がある場合はそのスペースキーで確定する。
    - CDATA セクション (<![CDATA[...]]>) 内は変更しない。
    """
    cur_sk = (current_space_key or "").strip()
    local_titles = titles_by_space.get(cur_sk, set())

    repaired: List[Dict[str, str]] = []
    ambiguous_same_and_other: List[Dict[str, Any]] = []
    ambiguous_multi_target: List[Dict[str, Any]] = []
    unknown_titles: List[str] = []
    already_scoped = 0
    same_space_only = 0
    unknown_title = 0
    filtered_out_target = 0
    resolved_ref_repaired = 0
    resolved_ref_confirmed_same = 0
    anchor_repaired = 0
    agg_row_promoted = 0

    def _empty_stats() -> Dict[str, Any]:
        return {
            "changed": False,
            "repaired": repaired,
            "ambiguous_same_and_other": ambiguous_same_and_other,
            "ambiguous_multi_target": ambiguous_multi_target,
            "unknown_titles": unknown_titles,
            "already_scoped": already_scoped,
            "same_space_only": same_space_only,
            "unknown_title": unknown_title,
            "filtered_out_target": filtered_out_target,
            "resolved_ref_repaired": resolved_ref_repaired,
            "resolved_ref_confirmed_same": resolved_ref_confirmed_same,
            "anchor_repaired": anchor_repaired,
            "agg_row_promoted": agg_row_promoted,
        }

    if not storage_body or "<ri:page" not in storage_body.lower():
        return storage_body, _empty_stats()

    def _repair_xml_chunk(xml_chunk: str) -> str:
        nonlocal already_scoped, same_space_only, unknown_title, filtered_out_target
        nonlocal resolved_ref_repaired, resolved_ref_confirmed_same, anchor_repaired, agg_row_promoted

        edits: List[Tuple[int, int, str]] = []
        edited_link_opens: Set[int] = set()

        for match in _RI_PAGE_TAG_RE.finditer(xml_chunk):
            attrs = match.group("attrs") or ""
            close = match.group("close") or ""
            if _RI_SPACE_KEY_ATTR_RE.search(attrs):
                already_scoped += 1
                continue
            tm = _RI_CONTENT_TITLE_ATTR_RE.search(attrs)
            if not tm:
                continue
            raw_attr_val = tm.group("dq") if tm.group("dq") is not None else tm.group("sq")
            raw_title = html.unescape(raw_attr_val)
            ac_open_match = _find_enclosing_ac_link_open(xml_chunk, match.start())
            anchor = _extract_ac_link_anchor(ac_open_match)

            def _record_space_patch(target_sk: str, method: str) -> None:
                nonlocal filtered_out_target, resolved_ref_repaired, anchor_repaired
                if target_spaces and target_sk not in target_spaces:
                    filtered_out_target += 1
                    return
                if method == "resolved_references":
                    resolved_ref_repaired += 1
                elif method == "anchor":
                    anchor_repaired += 1
                repaired.append({
                    "title": raw_title,
                    "target_space": target_sk,
                    "method": method,
                })
                edits.append((match.start(), match.end(), _build_ri_page_with_space(target_sk, attrs, close)))

            # 1. ac:anchor="row-<uuid>" 等があれば、アンカーからスペースを直接確定（タイトル未登録・同名競合も解決）
            if anchor:
                anchor_sk = _lookup_anchor_space(
                    anchor,
                    spaces_by_anchor=spaces_by_anchor,
                    nodes_by_notion_id=nodes_by_notion_id,
                )
                if anchor_sk:
                    if anchor_sk == cur_sk:
                        same_space_only += 1
                        continue
                    _record_space_patch(anchor_sk, "anchor")
                    continue

            all_spaces = spaces_by_title.get(raw_title, set())
            if not all_spaces:
                # 2. 通常ページとして存在しないタイトルでも、別スペースの集約DB行に一意一致すれば
                #    集約詳細ページ + ac:anchor へ修復する
                agg_cands = (aggregated_rows_by_title or {}).get(raw_title) or []
                other_agg_cands = [c for c in agg_cands if c.get("space_key") and c.get("space_key") != cur_sk]
                if len(other_agg_cands) == 1 and len(agg_cands) == 1:
                    cand = other_agg_cands[0]
                    target_sk = cand["space_key"]
                    agg_page_title = cand["aggregated_page_title"]
                    agg_anchor = cand["aggregated_anchor"]
                    if target_spaces and target_sk not in target_spaces:
                        filtered_out_target += 1
                        continue
                    new_ri_page = (
                        f'<ri:page ri:space-key="{html.escape(target_sk)}" '
                        f'ri:content-title="{html.escape(agg_page_title)}" />'
                    )
                    edits.append((match.start(), match.end(), new_ri_page))
                    if (
                        ac_open_match
                        and agg_anchor
                        and not anchor
                        and ac_open_match.start() not in edited_link_opens
                    ):
                        link_attrs = ac_open_match.group("link_attrs") or ""
                        cleaned_attrs = _AC_CARD_APPEARANCE_RE.sub("", link_attrs)
                        new_open = f'<ac:link{cleaned_attrs} ac:anchor="{html.escape(agg_anchor)}">'
                        edits.append((ac_open_match.start(), ac_open_match.end(), new_open))
                        edited_link_opens.add(ac_open_match.start())
                    agg_row_promoted += 1
                    repaired.append({
                        "title": raw_title,
                        "target_space": target_sk,
                        "method": "aggregated_row_title",
                        "target_page_title": agg_page_title,
                        "anchor": agg_anchor,
                    })
                    continue
                if len(other_agg_cands) > 1:
                    ambiguous_multi_target.append({
                        "title": raw_title,
                        "current_space": cur_sk,
                        "candidate_spaces": sorted({c["space_key"] for c in other_agg_cands}),
                    })
                    continue
                unknown_title += 1
                if len(unknown_titles) < 500:
                    unknown_titles.append(raw_title)
                continue

            other_spaces = sorted(s for s in all_spaces if s and s != cur_sk)

            if raw_title in local_titles:
                if other_spaces:
                    link_body_text = _extract_link_body_text(xml_chunk, match.end())
                    # 自スペース同名リンクが混在する恐れがあるため、title + link_body 完全一致時のみ確定する
                    resolved_sk = _lookup_resolved_ref_space(
                        resolved_links_for_page,
                        raw_title=raw_title,
                        link_body_text=link_body_text,
                        allow_title_only_fallback=False,
                    )
                    if resolved_sk:
                        if resolved_sk == cur_sk:
                            resolved_ref_confirmed_same += 1
                            continue
                        if resolved_sk in all_spaces:
                            _record_space_patch(resolved_sk, "resolved_references")
                            continue
                    ambiguous_same_and_other.append({
                        "title": raw_title,
                        "current_space": cur_sk,
                        "other_spaces": other_spaces,
                    })
                else:
                    same_space_only += 1
                continue

            if not other_spaces:
                same_space_only += 1
                continue

            if len(other_spaces) > 1:
                link_body_text = _extract_link_body_text(xml_chunk, match.end())
                resolved_sk = _lookup_resolved_ref_space(
                    resolved_links_for_page,
                    raw_title=raw_title,
                    link_body_text=link_body_text,
                    allow_title_only_fallback=True,
                )
                if resolved_sk and resolved_sk != cur_sk and resolved_sk in all_spaces:
                    _record_space_patch(resolved_sk, "resolved_references")
                    continue
                ambiguous_multi_target.append({
                    "title": raw_title,
                    "current_space": cur_sk,
                    "candidate_spaces": other_spaces,
                })
                continue

            _record_space_patch(other_spaces[0], "unique_title")

        if not edits:
            return xml_chunk
        edits.sort(key=lambda e: e[0], reverse=True)
        out = xml_chunk
        for start, end, repl in edits:
            out = out[:start] + repl + out[end:]
        return out

    parts = _CDATA_SPLIT_RE.split(storage_body)
    new_parts: List[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            # CDATA セクション内は変更しない
            new_parts.append(part)
        else:
            new_parts.append(_repair_xml_chunk(part))
    updated_body = "".join(new_parts)
    stats = _empty_stats()
    stats["changed"] = updated_body != storage_body
    return updated_body, stats


def _load_checkpoint(path: str) -> Set[str]:
    if not path or not os.path.exists(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("processed_page_ids"), list):
            return {str(x) for x in data["processed_page_ids"] if x}
    except Exception as e:
        logger.warning(f"Failed to load checkpoint {path}: {e}")
    return set()


def _save_checkpoint(path: str, processed_ids: Set[str]) -> None:
    if not path:
        return
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = {
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "processed_page_ids": sorted(processed_ids),
    }
    atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2),
        prefix=".cross_space_cp_",
        suffix=".tmp",
        encoding="utf-8",
    )


def _render_markdown_report(summary: Dict[str, Any]) -> str:
    lines = [
        "# 別スペース間リンク (ri:space-key) リカバリレポート",
        "",
        f"- **実行日時 (UTC)**: {summary['generated_at']}",
        f"- **モード**: {'APPLY (更新実行)' if summary['applied'] else 'DRY-RUN (調査のみ)'}",
        f"- **対象レジストリ**: {', '.join(summary['registries'])}",
        "",
        "## サマリー",
        "",
        "| 項目 | 件数 |",
        "| :--- | ---: |",
        f"| スキャン対象ページ数 | {summary['target_pages']} |",
        f"| スキャン済みページ数 | {summary['scanned_pages']} |",
        f"| チェックポイントスキップ | {summary['checkpoint_skipped']} |",
        f"| 修復対象ページ数 | {summary['pages_with_repairs']} |",
        f"| 更新成功ページ数 | {summary['updated_pages']} |",
        f"| 修復リンク数 | {summary['repaired_links']} |",
        f"| うち anchor で確定修復 | {summary.get('anchor_repaired_links', 0)} |",
        f"| うち集約DB行タイトルから集約ページへ修復 | {summary.get('agg_row_promoted_links', 0)} |",
        f"| うち resolved_references で確定修復 | {summary.get('resolved_ref_repaired_links', 0)} |",
        f"| うち resolved_references で自スペース確定維持 | {summary.get('resolved_ref_confirmed_same_space', 0)} |",
        f"| 曖昧リンク（自スペース＆他スペース同名） | {summary['ambiguous_same_and_other_count']} |",
        f"| 曖昧リンク（複数の別スペースで同名） | {summary['ambiguous_multi_target_count']} |",
        f"| レジストリ未登録タイトル数 | {summary.get('unknown_title_count', 0)} |",
        f"| 取得/更新エラーページ数 | {summary['error_pages']} |",
        "",
    ]
    if summary["repaired_pages"]:
        lines.extend([
            "## 修復対象ページ一覧（最大200件）",
            "",
            "| Confluence ID | スペース | タイトル | 修復リンク数 | 状態 |",
            "| :--- | :--- | :--- | ---: | :--- |",
        ])
        for item in summary["repaired_pages"][:200]:
            t_esc = str(item.get("title") or "").replace("|", "\\|")
            lines.append(
                f"| `{item['confluence_id']}` | `{item['space_key']}` | {t_esc} | {item['repaired_count']} | {item['status']} |"
            )
        lines.append("")
    if summary["ambiguous_samples"]:
        lines.extend([
            "## 曖昧のため自動スキップしたリンク（最大100件）",
            "",
            "| 種別 | ページID | 元スペース | リンク先タイトル | 候補他スペース |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ])
        for amb in summary["ambiguous_samples"][:100]:
            t_esc = str(amb.get("title") or "").replace("|", "\\|")
            cands = ", ".join(amb.get("spaces") or [])
            lines.append(
                f"| {amb['kind']} | `{amb['page_id']}` | `{amb['current_space']}` | {t_esc} | {cands} |"
            )
        lines.append("")
    if summary.get("unknown_title_samples"):
        lines.extend([
            "## レジストリ未登録タイトルのリンク（最大100件）",
            "",
            "| ページID | 元スペース | 未登録タイトル |",
            "| :--- | :--- | :--- |",
        ])
        for unk in summary["unknown_title_samples"][:100]:
            t_esc = str(unk.get("title") or "").replace("|", "\\|")
            lines.append(f"| `{unk['page_id']}` | `{unk['current_space']}` | {t_esc} |")
        lines.append("")
    if summary["errors"]:
        lines.extend([
            "## エラー一覧（最大100件）",
            "",
            "| ページID | スペース | タイトル | エラー |",
            "| :--- | :--- | :--- | :--- |",
        ])
        for err in summary["errors"][:100]:
            t_esc = str(err.get("title") or "").replace("|", "\\|")
            e_esc = str(err.get("error") or "").replace("|", "\\|").replace("\n", " ")[:200]
            lines.append(f"| `{err['confluence_id']}` | `{err['space_key']}` | {t_esc} | {e_esc} |")
        lines.append("")
    return "\n".join(lines)


def run_repair(
    client: ConfluenceClient,
    index: Dict[str, Any],
    *,
    apply: bool = False,
    source_spaces: Optional[Set[str]] = None,
    target_spaces: Optional[Set[str]] = None,
    page_ids: Optional[Set[str]] = None,
    only_from_resolved: bool = False,
    workers: int = 4,
    checkpoint_path: str = "",
    registries: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """レジストリ対象ページをスキャンし、別スペース宛の <ri:page> に ri:space-key を付与する。"""
    titles_by_space = index["titles_by_space"]
    spaces_by_title = index["spaces_by_title"]
    pages_by_conf_id = index["pages_by_conf_id"]
    resolved_ref_ids = index.get("resolved_ref_page_ids") or set()
    resolved_links_by_page = index.get("resolved_links_by_page") or {}
    spaces_by_anchor = index.get("spaces_by_anchor") or {}
    aggregated_rows_by_title = index.get("aggregated_rows_by_title") or {}
    nodes_by_notion_id = index.get("nodes_by_notion_id") or {}

    candidates: List[Dict[str, str]] = []
    if page_ids:
        for pid in sorted(page_ids):
            if pid in pages_by_conf_id:
                candidates.append(pages_by_conf_id[pid])
            else:
                candidates.append({
                    "confluence_id": pid,
                    "space_key": "",
                    "title": "",
                    "url": "",
                    "notion_id": "",
                })
    else:
        for pid, info in sorted(pages_by_conf_id.items()):
            if only_from_resolved and pid not in resolved_ref_ids:
                continue
            if source_spaces and info["space_key"] not in source_spaces:
                continue
            candidates.append(info)

    processed_ids = _load_checkpoint(checkpoint_path) if checkpoint_path else set()
    pending_candidates = [c for c in candidates if c["confluence_id"] not in processed_ids]
    checkpoint_skipped = len(candidates) - len(pending_candidates)

    lock = threading.Lock()
    repaired_pages: List[Dict[str, Any]] = []
    ambiguous_samples: List[Dict[str, Any]] = []
    unknown_title_samples: List[Dict[str, str]] = []
    errors: List[Dict[str, Any]] = []
    repaired_links_total = 0
    anchor_repaired_total = 0
    agg_row_promoted_total = 0
    resolved_ref_repaired_total = 0
    resolved_ref_confirmed_same_total = 0
    unknown_title_total = 0
    updated_pages_total = 0
    amb_same_count = 0
    amb_multi_count = 0
    scanned_count = 0
    last_log_ts = time.monotonic()

    def _process_one(info: Dict[str, str]) -> None:
        nonlocal repaired_links_total, anchor_repaired_total, agg_row_promoted_total
        nonlocal resolved_ref_repaired_total, resolved_ref_confirmed_same_total, unknown_title_total
        nonlocal updated_pages_total, amb_same_count, amb_multi_count, scanned_count, last_log_ts
        pid = info["confluence_id"]
        fallback_sk = info.get("space_key") or ""
        fallback_title = info.get("title") or ""
        try:
            page_obj = client.get_page_by_id(pid, expand="body.storage,version,title,space")
            if not page_obj:
                with lock:
                    scanned_count += 1
                    errors.append({
                        "confluence_id": pid,
                        "space_key": fallback_sk,
                        "title": fallback_title,
                        "error": "get_page_by_id returned empty response (404 or deleted)",
                    })
                    if checkpoint_path:
                        processed_ids.add(pid)
                return

            body_container = page_obj.get("body")
            storage_container = body_container.get("storage") if isinstance(body_container, dict) else None
            body_val = storage_container.get("value") if isinstance(storage_container, dict) else None
            if not isinstance(body_val, str):
                with lock:
                    scanned_count += 1
                    errors.append({
                        "confluence_id": pid,
                        "space_key": fallback_sk,
                        "title": fallback_title,
                        "error": "body.storage.value missing",
                    })
                return

            actual_sk = str(((page_obj.get("space") or {}).get("key")) or fallback_sk or "").strip()
            actual_title = str(page_obj.get("title") or fallback_title or "")
            cur_ver = int(((page_obj.get("version") or {}).get("number")) or 1)

            if source_spaces and actual_sk and actual_sk not in source_spaces:
                with lock:
                    scanned_count += 1
                    if checkpoint_path:
                        processed_ids.add(pid)
                return

            updated_body, stats = repair_cross_space_links_in_storage(
                storage_body=body_val,
                current_space_key=actual_sk,
                titles_by_space=titles_by_space,
                spaces_by_title=spaces_by_title,
                target_spaces=target_spaces,
                resolved_links_for_page=resolved_links_by_page.get(pid),
                spaces_by_anchor=spaces_by_anchor,
                aggregated_rows_by_title=aggregated_rows_by_title,
                nodes_by_notion_id=nodes_by_notion_id,
            )

            status = "unchanged"
            if stats["changed"]:
                if apply:
                    client.update_page(
                        page_id=pid,
                        space_key=actual_sk,
                        title=actual_title,
                        body=updated_body,
                        current_version=cur_ver,
                    )
                    status = f"updated (v{cur_ver} -> v{cur_ver + 1})"
                else:
                    status = "dry-run (would update)"

            with lock:
                scanned_count += 1
                anchor_repaired_total += int(stats.get("anchor_repaired", 0))
                agg_row_promoted_total += int(stats.get("agg_row_promoted", 0))
                resolved_ref_repaired_total += int(stats.get("resolved_ref_repaired", 0))
                resolved_ref_confirmed_same_total += int(stats.get("resolved_ref_confirmed_same", 0))
                unknown_title_total += int(stats.get("unknown_title", 0))
                amb_same_count += len(stats["ambiguous_same_and_other"])
                amb_multi_count += len(stats["ambiguous_multi_target"])
                for a in stats["ambiguous_same_and_other"]:
                    if len(ambiguous_samples) < 500:
                        ambiguous_samples.append({
                            "kind": "same_and_other_space",
                            "page_id": pid,
                            "current_space": actual_sk,
                            "title": a["title"],
                            "spaces": a["other_spaces"],
                        })
                for a in stats["ambiguous_multi_target"]:
                    if len(ambiguous_samples) < 500:
                        ambiguous_samples.append({
                            "kind": "multiple_target_spaces",
                            "page_id": pid,
                            "current_space": actual_sk,
                            "title": a["title"],
                            "spaces": a["candidate_spaces"],
                        })
                for ut in stats.get("unknown_titles") or []:
                    if len(unknown_title_samples) < 500:
                        unknown_title_samples.append({
                            "page_id": pid,
                            "current_space": actual_sk,
                            "title": ut,
                        })
                if stats["changed"]:
                    repaired_links_total += len(stats["repaired"])
                    if apply:
                        updated_pages_total += 1
                    repaired_pages.append({
                        "confluence_id": pid,
                        "space_key": actual_sk,
                        "title": actual_title,
                        "repaired_count": len(stats["repaired"]),
                        "links": stats["repaired"],
                        "status": status,
                    })
                if checkpoint_path:
                    processed_ids.add(pid)
                    if scanned_count % 50 == 0:
                        _save_checkpoint(checkpoint_path, processed_ids)
                now_ts = time.monotonic()
                if scanned_count % 50 == 0 or (now_ts - last_log_ts >= 10.0):
                    last_log_ts = now_ts
                    logger.info(
                        f"Progress: {scanned_count}/{len(pending_candidates)} scanned "
                        f"(repair_pages={len(repaired_pages)}, repaired_links={repaired_links_total}, errors={len(errors)})"
                    )
        except Exception as e:
            with lock:
                scanned_count += 1
                errors.append({
                    "confluence_id": pid,
                    "space_key": fallback_sk,
                    "title": fallback_title,
                    "error": str(e),
                })

    max_workers = max(1, int(workers or 1))
    if max_workers == 1 or len(pending_candidates) <= 1:
        for item in pending_candidates:
            _process_one(item)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(_process_one, item) for item in pending_candidates]
            for fut in concurrent.futures.as_completed(futures):
                fut.result()

    if checkpoint_path:
        _save_checkpoint(checkpoint_path, processed_ids)

    return {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "applied": bool(apply),
        "registries": list(registries or []),
        "target_pages": len(candidates),
        "checkpoint_skipped": checkpoint_skipped,
        "scanned_pages": scanned_count,
        "pages_with_repairs": len(repaired_pages),
        "updated_pages": updated_pages_total,
        "repaired_links": repaired_links_total,
        "anchor_repaired_links": anchor_repaired_total,
        "agg_row_promoted_links": agg_row_promoted_total,
        "resolved_ref_repaired_links": resolved_ref_repaired_total,
        "resolved_ref_confirmed_same_space": resolved_ref_confirmed_same_total,
        "ambiguous_same_and_other_count": amb_same_count,
        "ambiguous_multi_target_count": amb_multi_count,
        "unknown_title_count": unknown_title_total,
        "error_pages": len(errors),
        "repaired_pages": repaired_pages,
        "ambiguous_samples": ambiguous_samples,
        "unknown_title_samples": unknown_title_samples,
        "errors": errors,
    }


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    load_dotenv()

    parser = argparse.ArgumentParser(
        description="レジストリ情報をもとに別スペース宛の <ri:page> リンクに ri:space-key を補完・修復するツール"
    )
    parser.add_argument("--registry", nargs="+", required=True, help="移行済みレジストリ JSON パス（複数指定可）")
    parser.add_argument("--source-space", nargs="+", help="スキャン対象の元スペースキー（未指定時は全スペース）")
    parser.add_argument("--target-space", nargs="+", help="修復先の別スペースキー絞り込み（未指定時は全別スペース）")
    parser.add_argument("--page-id", nargs="+", help="特定の Confluence ページIDのみを対象にする（検証・テスト用）")
    parser.add_argument(
        "--only-from-resolved",
        action="store_true",
        help="レジストリの resolved_references に記録された元ページのみを高速スキャンする",
    )
    parser.add_argument("--workers", type=int, default=4, help="並列スキャン・更新ワーカー数（既定: 4）")
    parser.add_argument("--checkpoint", type=str, default="", help="中断・再開用チェックポイントJSONパス")
    parser.add_argument("--output-json", type=str, default="", help="検出・修復結果JSONの出力先")
    parser.add_argument("--output-md", type=str, default="", help="検出・修復結果Markdownの出力先")
    parser.add_argument("--apply", action="store_true", help="実際に Confluence ページを更新する（未指定時は DRY-RUN）")
    args = parser.parse_args(argv)

    conf_url = (os.getenv("CONFLUENCE_URL") or "").strip()
    conf_api_url = (os.getenv("CONFLUENCE_API_URL") or conf_url).strip()
    conf_user = (os.getenv("CONFLUENCE_SCOPED_USERNAME") or os.getenv("CONFLUENCE_USERNAME") or "").strip()
    conf_token = (os.getenv("CONFLUENCE_SCOPED_API_TOKEN") or os.getenv("CONFLUENCE_API_TOKEN") or "").strip()
    conf_space = (os.getenv("CONFLUENCE_SPACE_KEY") or "").strip()

    if not conf_api_url or not conf_user or not conf_token:
        print("❌ Confluence の接続情報 (CONFLUENCE_URL / CONFLUENCE_API_URL, CONFLUENCE_USERNAME, CONFLUENCE_API_TOKEN) を設定してください。")
        return 1

    index = build_registry_space_index(args.registry, default_space_key=conf_space)
    all_spaces = sorted(index["titles_by_space"].keys())
    print(
        f"📚 レジストリ読込完了: スペース数={len(all_spaces)} ({', '.join(all_spaces)}), "
        f"実ページ数={len(index['pages_by_conf_id'])}, "
        f"resolved_references 元ページ数={len(index['resolved_ref_page_ids'])}"
    )

    client = ConfluenceClient(
        base_url=conf_api_url,
        username=conf_user,
        token=conf_token,
        web_url=conf_url or conf_api_url,
    )

    summary = run_repair(
        client=client,
        index=index,
        apply=args.apply,
        source_spaces=set(args.source_space) if args.source_space else None,
        target_spaces=set(args.target_space) if args.target_space else None,
        page_ids=set(args.page_id) if args.page_id else None,
        only_from_resolved=bool(args.only_from_resolved),
        workers=args.workers,
        checkpoint_path=args.checkpoint,
        registries=args.registry,
    )

    print("\n🔍 別スペース間リンク (ri:space-key) リカバリ結果")
    print("=" * 70)
    print(f"- モード                            : {'APPLY (更新実行)' if summary['applied'] else 'DRY-RUN (調査のみ)'}")
    print(f"- スキャン対象 / 実施 / CPスキップ  : {summary['target_pages']} / {summary['scanned_pages']} / {summary['checkpoint_skipped']}")
    print(f"- 修復対象ページ数 / 更新成功数     : {summary['pages_with_repairs']} / {summary['updated_pages']}")
    print(
        f"- 修復リンク数                      : {summary['repaired_links']} "
        f"(anchor確定: {summary['anchor_repaired_links']}, "
        f"集約DB行昇格: {summary['agg_row_promoted_links']}, "
        f"resolved_references確定: {summary['resolved_ref_repaired_links']})"
    )
    print(f"- 自スペース確定維持                : {summary['resolved_ref_confirmed_same_space']}")
    print(f"- 曖昧（自＆他スペース同名）スキップ: {summary['ambiguous_same_and_other_count']}")
    print(f"- 曖昧（複数の他スペース同名）      : {summary['ambiguous_multi_target_count']}")
    print(f"- レジストリ未登録タイトル数        : {summary['unknown_title_count']}")
    print(f"- エラーページ数                    : {summary['error_pages']}")
    print("=" * 70)

    if args.output_json:
        parent = os.path.dirname(os.path.abspath(args.output_json))
        if parent:
            os.makedirs(parent, exist_ok=True)
        atomic_write_text(
            args.output_json,
            json.dumps(summary, ensure_ascii=False, indent=2),
            prefix=".cross_space_rep_",
            suffix=".tmp",
            encoding="utf-8",
        )
        print(f"💾 JSONレポートを出力しました: {args.output_json}")

    if args.output_md:
        parent = os.path.dirname(os.path.abspath(args.output_md))
        if parent:
            os.makedirs(parent, exist_ok=True)
        atomic_write_text(
            args.output_md,
            _render_markdown_report(summary),
            prefix=".cross_space_rep_",
            suffix=".tmp",
            encoding="utf-8",
        )
        print(f"💾 Markdownレポートを出力しました: {args.output_md}")

    if not args.apply and summary["pages_with_repairs"] > 0:
        print("💡 DRY-RUN のため更新は行っていません。修復を反映するには --apply を付けて再実行してください。")

    return 0 if summary["error_pages"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
