"""
重複タイトル（無題ページ・無題DB・同名ページ多数）の事前集計および
閾値ベースの短縮 Notion ID サフィックス自動付与ルール。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from typing import Any, Dict, List, Optional, Set

from src.db_triage import resolve_db_migration_mode
from src.extractor import (
    database_row_has_substantive_body,
    is_aggregatable_row_subpage,
    is_empty_database_row,
    normalize_notion_id,
)

DEFAULT_DUPLICATE_TITLE_THRESHOLD = 5
DEFAULT_SEQUENTIAL_CONFLICT_LIMIT = 5
TITLE_RULES_VERSION = 1

_ID_SUFFIX_RE = re.compile(r"\(([0-9a-fA-F]{6,12})(?:-\d+)?\)$")


def clean_confluence_title(title: Optional[str], default: str = "Untitled") -> str:
    """Confluence の制約に合わせて制御文字を空白化し、空なら default を補って 240 文字以内に整える。"""
    cleaned = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", str(title or "")).strip()
    if not cleaned:
        cleaned = default
    if len(cleaned) > 240:
        cleaned = cleaned[:237] + "..."
    return cleaned


def strip_title_prefix(title: Optional[str], title_prefix: str = "") -> str:
    """テスト用 title_prefix ([TEST] 等) が先頭に付いていれば剥がしたタイトルを返す。"""
    raw = str(title or "")
    pref = str(title_prefix or "")
    if pref and raw.startswith(pref):
        return raw[len(pref):]
    return raw


def normalize_title_key(
    title: Optional[str],
    title_prefix: str = "",
    default: str = "Untitled",
) -> str:
    """重複カウントおよびルール照合用のベースタイトルキーを返す。"""
    stripped = strip_title_prefix(title, title_prefix=title_prefix)
    return clean_confluence_title(stripped, default=default)


def format_id_suffixed_title(
    base_title: Optional[str],
    notion_node_id: str,
    existing_prefix: str = "",
    default: str = "Untitled",
) -> str:
    """
    先頭の existing_prefix（例: '[TEST] '）を維持しつつ、末尾に 8 桁の Notion ID サフィックス
    ' (a1b2c3d4)' を付与して 255 文字以内のタイトルを生成する。
    """
    raw = str(base_title or "")
    pref = str(existing_prefix or "")
    has_pref = bool(pref and raw.startswith(pref))
    prefix_part = pref if has_pref else ""
    body_raw = raw[len(pref):] if has_pref else raw

    body = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", body_raw).strip() or default
    short_nid = re.sub(r"[^0-9a-fA-F]", "", str(notion_node_id or ""))[:8].lower()
    if not short_nid:
        short_nid = uuid.uuid4().hex[:8]

    suffix = f" ({short_nid})"
    if body.endswith(suffix):
        full = f"{prefix_part}{body}"
        return full[:255]

    max_body = max(1, 255 - len(prefix_part) - len(suffix))
    body_trim = body[:max_body].rstrip() or default[:max_body]
    return f"{prefix_part}{body_trim}{suffix}"


def _atomic_write_json(path: str, data: Any, *, compact: bool = False) -> bool:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".title_rules_", suffix=".tmp", dir=parent or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if compact:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            else:
                json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
        return True
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        return False


def collect_tree_title_counts(
    root_node: Any,
    *,
    title_prefix: str = "",
    individual_db_child_threshold: int = 0,
    db_mode_overrides: Optional[Dict[str, str]] = None,
    db_consolidations: Optional[Dict[str, str]] = None,
    aggregate_row_subpages: bool = False,
    row_subpage_max_blocks: int = 50,
    skip_notion_ids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """
    移行対象ツリー内で Confluence 上の独立タイトルを消費するノードを集計し、
    ベースタイトル別の出現回数と DB ID→タイトルマップを返す。
    """
    counts: Dict[str, int] = {}
    db_titles_by_id: Dict[str, str] = {}
    total_counted = 0

    skip_set: Set[str] = set()
    for sid in (skip_notion_ids or set()):
        s = str(sid).strip()
        if s:
            skip_set.add(s)
            norm = normalize_notion_id(s)
            if norm:
                skip_set.add(norm)

    consolidation_sources: Set[str] = {
        (normalize_notion_id(k) or k)
        for k in (db_consolidations or {}).keys()
        if k
    }

    def _is_skipped(nid: str) -> bool:
        if not nid or not skip_set:
            return False
        norm = normalize_notion_id(nid)
        return (nid in skip_set) or (bool(norm) and norm in skip_set)

    def _record_node_title(node: Any) -> str:
        nonlocal total_counted
        is_db = getattr(node, "node_type", "") == "database"
        default_t = "Untitled Database" if is_db else "Untitled"
        key = normalize_title_key(getattr(node, "title", None), title_prefix=title_prefix, default=default_t)
        counts[key] = counts.get(key, 0) + 1
        total_counted += 1
        return key

    def _is_empty_row_node(row_node: Any) -> bool:
        if is_empty_database_row(row_node):
            return True
        if not title_prefix or getattr(row_node, "node_type", "") != "database_row":
            return False
        t_clean = strip_title_prefix(getattr(row_node, "title", None), title_prefix=title_prefix).strip()
        if t_clean not in ("Untitled Page", "無題", "Untitled", ""):
            return False
        if database_row_has_substantive_body(row_node):
            return False
        for k, v in (getattr(row_node, "properties", None) or {}).items():
            if k in ("schema", "title"):
                continue
            if v not in (None, "", [], {}):
                return False
        return True

    def _walk(node: Any) -> None:
        if node is None:
            return
        if getattr(node, "_is_virtual_container", False):
            for ch in (getattr(node, "children", None) or []):
                _walk(ch)
            return

        nid = str(getattr(node, "id", "") or "")
        norm_nid = normalize_notion_id(nid) or nid
        if _is_skipped(nid):
            return

        ntype = getattr(node, "node_type", "page")
        children = getattr(node, "children", None) or []

        if ntype == "database":
            mode = resolve_db_migration_mode(
                node,
                individual_db_child_threshold=individual_db_child_threshold,
                mode_overrides=db_mode_overrides,
            )
            if mode in ("skip", "consolidate") or norm_nid in consolidation_sources:
                return
            db_key = _record_node_title(node)
            if norm_nid:
                db_titles_by_id[norm_nid] = db_key

            if mode == "individual":
                for ch in children:
                    if getattr(ch, "node_type", "") == "database_row" and _is_empty_row_node(ch):
                        continue
                    _walk(ch)
            else:
                # aggregated / csv_only の各行自体は単独ページを作成しないため、配下の子サブツリーのみ辿る
                for ch in children:
                    if getattr(ch, "node_type", "") == "database_row":
                        for sub in (getattr(ch, "children", None) or []):
                            _walk(sub)
                    else:
                        _walk(ch)
            return

        if ntype == "database_row":
            if _is_empty_row_node(node):
                return
            _record_node_title(node)
            for ch in children:
                if aggregate_row_subpages and is_aggregatable_row_subpage(ch, max_blocks=row_subpage_max_blocks):
                    continue
                _walk(ch)
            return

        _record_node_title(node)
        for ch in children:
            _walk(ch)

    _walk(root_node)
    return {
        "version": TITLE_RULES_VERSION,
        "title_prefix": title_prefix,
        "total_counted_nodes": total_counted,
        "counts": counts,
        "db_titles_by_id": db_titles_by_id,
    }


def save_title_counts(path: str, payload: Dict[str, Any]) -> bool:
    return _atomic_write_json(path, payload, compact=True)


def load_title_counts(path: str) -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def aggregate_title_counts_by_space(
    space_entries: List[Dict[str, Any]],
    threshold: int = DEFAULT_DUPLICATE_TITLE_THRESHOLD,
) -> Dict[str, Any]:
    """
    複数グループ（スペース別）のタイトル集計結果を合算し、
    threshold 件以上の重複タイトルを確定ルール辞書にまとめる。
    """
    eff_threshold = max(2, int(threshold or DEFAULT_DUPLICATE_TITLE_THRESHOLD))
    merged_by_space: Dict[str, Dict[str, int]] = {}
    groups_by_space: Dict[str, List[str]] = {}
    total_nodes_by_space: Dict[str, int] = {}

    for entry in space_entries:
        if not isinstance(entry, dict):
            continue
        space_key = str(entry.get("space_key") or "__DEFAULT__").strip() or "__DEFAULT__"
        gid = str(entry.get("group_id") or "").strip()
        if gid:
            groups_by_space.setdefault(space_key, []).append(gid)

        raw_counts = entry.get("counts") or {}
        if not isinstance(raw_counts, dict):
            continue
        db_by_id = entry.get("db_titles_by_id") or {}
        excluded_db_ids: Set[str] = {
            (normalize_notion_id(x) or str(x))
            for x in (entry.get("excluded_db_ids") or ())
            if x
        }

        subtract_titles: Dict[str, int] = {}
        if excluded_db_ids and isinstance(db_by_id, dict):
            for ex_id in excluded_db_ids:
                t_val = db_by_id.get(ex_id)
                if t_val:
                    subtract_titles[t_val] = subtract_titles.get(t_val, 0) + 1

        space_counts = merged_by_space.setdefault(space_key, {})
        space_total = total_nodes_by_space.get(space_key, 0)
        for t_raw, cnt_raw in raw_counts.items():
            try:
                cnt = int(cnt_raw)
            except (TypeError, ValueError):
                continue
            adj = cnt - subtract_titles.get(t_raw, 0)
            if adj <= 0:
                continue
            space_counts[t_raw] = space_counts.get(t_raw, 0) + adj
            space_total += adj
        total_nodes_by_space[space_key] = space_total

    spaces_payload: Dict[str, Any] = {}
    for space_key, scounts in sorted(merged_by_space.items()):
        flagged = {
            t: c
            for t, c in sorted(scounts.items(), key=lambda kv: (-kv[1], kv[0]))
            if c >= eff_threshold
        }
        spaces_payload[space_key] = {
            "group_ids": groups_by_space.get(space_key, []),
            "total_nodes": total_nodes_by_space.get(space_key, 0),
            "unique_titles": len(scounts),
            "flagged_titles_count": len(flagged),
            "flagged_nodes_count": sum(flagged.values()),
            "duplicate_titles": flagged,
        }

    return {
        "version": TITLE_RULES_VERSION,
        "threshold": eff_threshold,
        "spaces": spaces_payload,
    }


def save_title_rules(path: str, payload: Dict[str, Any]) -> bool:
    return _atomic_write_json(path, payload, compact=False)


def load_title_rules(path: str) -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def extract_flagged_titles_for_space(
    rules_payload: Optional[Dict[str, Any]],
    space_key: Optional[str] = None,
) -> Set[str]:
    """確定ルール JSON から指定スペース向けの ID suffix 確定対象タイトル集合を取り出す。"""
    if not isinstance(rules_payload, dict):
        return set()
    flagged: Set[str] = set()

    spaces = rules_payload.get("spaces")
    if isinstance(spaces, dict):
        target_keys = []
        if space_key and space_key in spaces:
            target_keys = [space_key]
        elif not space_key:
            target_keys = list(spaces.keys())
        elif "__DEFAULT__" in spaces:
            target_keys = ["__DEFAULT__"]
        for sk in target_keys:
            sp_info = spaces.get(sk)
            if isinstance(sp_info, dict):
                dups = sp_info.get("duplicate_titles")
                if isinstance(dups, dict):
                    flagged.update(str(k) for k in dups.keys() if k)
                elif isinstance(dups, list):
                    flagged.update(str(k) for k in dups if k)

    direct_dups = rules_payload.get("duplicate_titles")
    if isinstance(direct_dups, dict):
        flagged.update(str(k) for k in direct_dups.keys() if k)
    elif isinstance(direct_dups, list):
        flagged.update(str(k) for k in direct_dups if k)

    return flagged
