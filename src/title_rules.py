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
UNTITLED_TITLE_KEYS = frozenset({
    "無題",
    "untitled",
    "untitled page",
    "untitled database",
})
_NODE_TYPE_RANK = {
    "database": 0,
    "page": 1,
    "database_row": 2,
}


def is_untitled_title_key(title_key: Optional[str]) -> bool:
    """無題・Untitled 系の特別重複タイトル（代表へ素のタイトルを残さない対象）かを返す。"""
    norm = str(title_key or "").strip().lower()
    return norm in UNTITLED_TITLE_KEYS


def _compute_descendant_counts(root_node: Any) -> Dict[int, int]:
    """各ノード配下の非仮想子孫ノード数を O(N) の反復走査で算出する。"""
    counts: Dict[int, int] = {}
    if root_node is None:
        return counts
    stack: List[tuple] = [(root_node, False)]
    while stack:
        cur, visited = stack.pop()
        if cur is None:
            continue
        if visited:
            total = 0
            for ch in (getattr(cur, "children", None) or []):
                if ch is None:
                    continue
                if getattr(ch, "_is_virtual_container", False):
                    total += counts.get(id(ch), 0)
                else:
                    total += 1 + counts.get(id(ch), 0)
            counts[id(cur)] = total
        else:
            stack.append((cur, True))
            for ch in (getattr(cur, "children", None) or []):
                if ch is not None:
                    stack.append((ch, False))
    return counts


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
    ベースタイトル別の出現回数・DB ID→タイトルマップ・上位候補（depth/種別/子孫数）を返す。
    """
    counts: Dict[str, int] = {}
    db_titles_by_id: Dict[str, str] = {}
    title_candidates: Dict[str, List[Dict[str, Any]]] = {}
    total_counted = 0
    desc_counts = _compute_descendant_counts(root_node)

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

    def _cand_sort_key(c: Dict[str, Any]) -> tuple:
        return (
            int(c.get("depth", 999999)),
            _NODE_TYPE_RANK.get(str(c.get("node_type") or "page"), 9),
            -int(c.get("descendant_count", 0)),
            str(c.get("notion_id") or ""),
        )

    def _record_node_title(node: Any, depth: int, ancestor_titles: List[str]) -> str:
        nonlocal total_counted
        ntype = str(getattr(node, "node_type", "page") or "page")
        is_db = ntype == "database"
        default_t = "Untitled Database" if is_db else "Untitled"
        key = normalize_title_key(getattr(node, "title", None), title_prefix=title_prefix, default=default_t)
        counts[key] = counts.get(key, 0) + 1
        total_counted += 1

        raw_nid = str(getattr(node, "id", "") or "").strip()
        norm_nid = normalize_notion_id(raw_nid) or raw_nid
        if norm_nid and not is_untitled_title_key(key):
            cand = {
                "notion_id": norm_nid,
                "title": key,
                "depth": int(depth),
                "node_type": ntype,
                "descendant_count": int(desc_counts.get(id(node), 0)),
                "path": " / ".join([*ancestor_titles, key]),
            }
            bucket = title_candidates.setdefault(key, [])
            bucket.append(cand)
            bucket.sort(key=_cand_sort_key)
            # 非DB (page/database_row) 候補は db_triage 除外対象にならないため、最良の非DB候補まで残して打ち切る
            trimmed: List[Dict[str, Any]] = []
            for item in bucket:
                trimmed.append(item)
                if item.get("node_type") != "database" or len(trimmed) >= 6:
                    break
            title_candidates[key] = trimmed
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

    def _walk(node: Any, depth: int, ancestor_titles: List[str]) -> None:
        if node is None:
            return
        if getattr(node, "_is_virtual_container", False):
            for ch in (getattr(node, "children", None) or []):
                _walk(ch, depth, ancestor_titles)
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
            db_key = _record_node_title(node, depth, ancestor_titles)
            if norm_nid:
                db_titles_by_id[norm_nid] = db_key
            next_anc = [*ancestor_titles, db_key]

            if mode == "individual":
                for ch in children:
                    if getattr(ch, "node_type", "") == "database_row" and _is_empty_row_node(ch):
                        continue
                    _walk(ch, depth + 1, next_anc)
            else:
                # aggregated / csv_only の各行自体は単独ページを作成しないため、配下の子サブツリーのみ辿る
                for ch in children:
                    if getattr(ch, "node_type", "") == "database_row":
                        row_t = normalize_title_key(getattr(ch, "title", None), title_prefix=title_prefix, default="Untitled")
                        row_anc = [*next_anc, row_t]
                        for sub in (getattr(ch, "children", None) or []):
                            _walk(sub, depth + 2, row_anc)
                    else:
                        _walk(ch, depth + 1, next_anc)
            return

        if ntype == "database_row":
            if _is_empty_row_node(node):
                return
            row_key = _record_node_title(node, depth, ancestor_titles)
            next_anc = [*ancestor_titles, row_key]
            for ch in children:
                if aggregate_row_subpages and is_aggregatable_row_subpage(ch, max_blocks=row_subpage_max_blocks):
                    continue
                _walk(ch, depth + 1, next_anc)
            return

        page_key = _record_node_title(node, depth, ancestor_titles)
        next_anc = [*ancestor_titles, page_key]
        for ch in children:
            _walk(ch, depth + 1, next_anc)

    _walk(root_node, 0, [])
    return {
        "version": TITLE_RULES_VERSION,
        "title_prefix": title_prefix,
        "total_counted_nodes": total_counted,
        "counts": counts,
        "db_titles_by_id": db_titles_by_id,
        "title_candidates": title_candidates,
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
    candidates_by_space: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}

    for group_order, entry in enumerate(space_entries):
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

        raw_cands = entry.get("title_candidates") or {}
        if isinstance(raw_cands, dict):
            sp_cands = candidates_by_space.setdefault(space_key, {})
            for t_key, c_list in raw_cands.items():
                if not isinstance(c_list, list) or is_untitled_title_key(t_key):
                    continue
                for c in c_list:
                    if not isinstance(c, dict):
                        continue
                    nid = normalize_notion_id(c.get("notion_id") or "") or str(c.get("notion_id") or "").strip()
                    if not nid or nid in excluded_db_ids:
                        continue
                    sp_cands.setdefault(str(t_key), []).append({
                        "notion_id": nid,
                        "title": str(c.get("title") or t_key),
                        "depth": int(c.get("depth", 999999)),
                        "node_type": str(c.get("node_type") or "page"),
                        "descendant_count": int(c.get("descendant_count", 0)),
                        "group_id": gid,
                        "group_order": group_order,
                        "path": str(c.get("path") or t_key),
                    })

    spaces_payload: Dict[str, Any] = {}
    for space_key, scounts in sorted(merged_by_space.items()):
        sp_cands = candidates_by_space.get(space_key, {})

        def _has_shallow_candidate(t_key: str) -> bool:
            if is_untitled_title_key(t_key):
                return False
            return any(int(c.get("depth", 999999)) <= 1 for c in (sp_cands.get(t_key) or []))

        # depth <= 1 (ルートおよび直下ページ＝ルートページ内のリンク) と衝突するタイトルは、
        # 閾値未満でも flagged に含めて上位側をサフィックス無しで保持し、下位側に 8 桁 Notion ID サフィックスを付与する
        root_collision_titles = [
            t
            for t, c in sorted(scounts.items(), key=lambda kv: (-kv[1], kv[0]))
            if c >= 2 and c < eff_threshold and _has_shallow_candidate(t)
        ]

        flagged = {
            t: c
            for t, c in sorted(scounts.items(), key=lambda kv: (-kv[1], kv[0]))
            if c >= eff_threshold or (c >= 2 and _has_shallow_candidate(t))
        }
        keep_unsuffixed: Dict[str, Dict[str, Any]] = {}
        for t_key in flagged.keys():
            if is_untitled_title_key(t_key):
                continue
            cands = sp_cands.get(t_key) or []
            if not cands:
                continue
            best = min(
                cands,
                key=lambda c: (
                    int(c.get("depth", 999999)),
                    _NODE_TYPE_RANK.get(str(c.get("node_type") or "page"), 9),
                    -int(c.get("descendant_count", 0)),
                    int(c.get("group_order", 999999)),
                    str(c.get("notion_id") or ""),
                ),
            )
            keep_unsuffixed[t_key] = {
                "notion_id": best["notion_id"],
                "title": t_key,
                "depth": best["depth"],
                "node_type": best["node_type"],
                "descendant_count": best["descendant_count"],
                "group_id": best.get("group_id", ""),
                "path": best.get("path") or t_key,
            }

        spaces_payload[space_key] = {
            "group_ids": groups_by_space.get(space_key, []),
            "total_nodes": total_nodes_by_space.get(space_key, 0),
            "unique_titles": len(scounts),
            "flagged_titles_count": len(flagged),
            "flagged_nodes_count": sum(flagged.values()),
            "root_collision_count": len(root_collision_titles),
            "root_collision_titles": root_collision_titles,
            "keep_unsuffixed_count": len(keep_unsuffixed),
            "duplicate_titles": flagged,
            "keep_unsuffixed": keep_unsuffixed,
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


def extract_keep_unsuffixed_ids_for_space(
    rules_payload: Optional[Dict[str, Any]],
    space_key: Optional[str] = None,
) -> Set[str]:
    """確定ルール JSON から、サフィックス無しタイトルを維持する最上位代表ノードの ID 集合を取り出す。"""
    if not isinstance(rules_payload, dict):
        return set()
    keep_ids: Set[str] = set()

    def _add_raw_id(raw_id: Any) -> None:
        s = str(raw_id or "").strip()
        if not s:
            return
        keep_ids.add(s)
        norm = normalize_notion_id(s)
        if norm:
            keep_ids.add(norm)

    def _collect_block(container: Any) -> None:
        if not isinstance(container, dict):
            return
        ku = container.get("keep_unsuffixed")
        if isinstance(ku, dict):
            for val in ku.values():
                if isinstance(val, dict):
                    _add_raw_id(val.get("notion_id") or val.get("id"))
                elif isinstance(val, str):
                    _add_raw_id(val)
        elif isinstance(ku, list):
            for item in ku:
                if isinstance(item, dict):
                    _add_raw_id(item.get("notion_id") or item.get("id"))
                else:
                    _add_raw_id(item)
        ku_list = container.get("keep_unsuffixed_ids")
        if isinstance(ku_list, list):
            for item in ku_list:
                _add_raw_id(item)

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
            _collect_block(spaces.get(sk))

    _collect_block(rules_payload)
    return keep_ids
