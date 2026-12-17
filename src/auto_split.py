"""
大規模Notionツリーを 1,000〜3,000 ページ規模のサブツリーバッチへ自動分割し、
進捗を永続化しながら順次実行・レジュームするためのプランナー。
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Dict, List, Optional, Set

from src.extractor import (
    PageNode,
    count_migratable_nodes,
    normalize_notion_id,
    subtree_contains_database,
)


def count_subtree_nodes(
    node: PageNode,
    db_mode_overrides: Optional[Dict[str, str]] = None,
    individual_db_child_threshold: int = 0,
    aggregate_row_subpages: bool = True,
    row_subpage_max_blocks: int = 50,
) -> int:
    """Confluence上で実際に移行対象となるノード数（ダッシュボード母数準拠）を返す。"""
    if node is None:
        return 0
    return count_migratable_nodes(
        node,
        individual_db_child_threshold=individual_db_child_threshold,
        db_mode_overrides=db_mode_overrides,
        aggregate_row_subpages=aggregate_row_subpages,
        row_subpage_max_blocks=row_subpage_max_blocks,
    )


def _is_kept_leaf_page(ch: PageNode) -> bool:
    """migrate.py --exclude-child-subtrees 時に親バッチに残る葉ページか判定する。"""
    return (
        getattr(ch, "node_type", "") == "page"
        and not getattr(ch, "children", None)
        and not subtree_contains_database(ch)
    )


def plan_subtree_batches(
    root_node: PageNode,
    min_pages: int = 1000,
    max_pages: int = 3000,
    db_mode_overrides: Optional[Dict[str, str]] = None,
    individual_db_child_threshold: int = 0,
    aggregate_row_subpages: bool = True,
    row_subpage_max_blocks: int = 50,
) -> List[Dict[str, Any]]:
    """
    PageNode ツリーを min_pages〜max_pages のバッチ一覧へ分割する。
    - データベース内部は分割しない（DB単位を維持）。
    - max_pages を超えるページは親本体(+葉ページ)を `--exclude-child-subtrees` バッチとして先に配置し、
      非葉子ノードのうち分解不要な兄弟を先にまとめてビンパッキングしてから、巨大子ページを再帰分解する。
    - 同じ parent_notion_id を持つ兄弟ユニットは max_pages 以下になる範囲で1バッチにまとめる。
    """
    min_p = max(1, int(min_pages))
    max_p = max(min_p, int(max_pages))

    size_cache: Dict[int, int] = {}

    def _size(n: PageNode) -> int:
        key = id(n)
        if key not in size_cache:
            size_cache[key] = count_subtree_nodes(
                n,
                db_mode_overrides=db_mode_overrides,
                individual_db_child_threshold=individual_db_child_threshold,
                aggregate_row_subpages=aggregate_row_subpages,
                row_subpage_max_blocks=row_subpage_max_blocks,
            )
        return size_cache[key]

    raw_units: List[Dict[str, Any]] = []

    def _decompose(n: PageNode, parent_nid: Optional[str]) -> None:
        sz = _size(n)
        if sz == 0:
            return
        children = list(getattr(n, "children", None) or [])
        if getattr(n, "node_type", "") != "page" or not children or sz <= max_p:
            raw_units.append({
                "subtree_ids": [n.id],
                "exclude_child_subtrees": False,
                "parent_notion_id": parent_nid,
                "estimated_pages": sz,
                "titles": [str(getattr(n, "title", "") or n.id)],
                "_pinned": False,
            })
            return

        kept_leaf_count = 0
        pruned_children: List[PageNode] = []
        for ch in children:
            if _is_kept_leaf_page(ch):
                kept_leaf_count += 1
            else:
                pruned_children.append(ch)

        if not pruned_children:
            raw_units.append({
                "subtree_ids": [n.id],
                "exclude_child_subtrees": False,
                "parent_notion_id": parent_nid,
                "estimated_pages": sz,
                "titles": [str(getattr(n, "title", "") or n.id)],
                "_pinned": False,
            })
            return

        raw_units.append({
            "subtree_ids": [n.id],
            "exclude_child_subtrees": True,
            "parent_notion_id": parent_nid,
            "estimated_pages": 1 + kept_leaf_count,
            "titles": [f"{getattr(n, 'title', '') or n.id} (本体+葉ページ)"],
            "_pinned": True,
        })

        # 同じ親配下の「分解不要な兄弟」を先に並べて連続ビンパッキングしやすくし、
        # その後に「max_p 超で再帰分解が必要な巨大子ページ」を展開する
        compact_children: List[PageNode] = []
        large_page_children: List[PageNode] = []
        for ch in pruned_children:
            ch_sz = _size(ch)
            if ch_sz == 0:
                continue
            if getattr(ch, "node_type", "") == "page" and getattr(ch, "children", None) and ch_sz > max_p:
                large_page_children.append(ch)
            else:
                compact_children.append(ch)

        for ch in compact_children:
            _decompose(ch, parent_nid=n.id)
        for ch in large_page_children:
            _decompose(ch, parent_nid=n.id)

    if getattr(root_node, "_is_virtual_container", False):
        top_children = list(getattr(root_node, "children", None) or [])
        compact_top = [
            c for c in top_children
            if _size(c) > 0 and not (getattr(c, "node_type", "") == "page" and getattr(c, "children", None) and _size(c) > max_p)
        ]
        large_top = [
            c for c in top_children
            if getattr(c, "node_type", "") == "page" and getattr(c, "children", None) and _size(c) > max_p
        ]
        for sub in compact_top:
            _decompose(sub, parent_nid=None)
        for sub in large_top:
            _decompose(sub, parent_nid=None)
    else:
        _decompose(root_node, parent_nid=None)

    # 同一 parent_notion_id の非pinned連続ユニットを min_p〜max_p 目標でビンパッキング
    batches: List[Dict[str, Any]] = []
    cur_batch: Optional[Dict[str, Any]] = None

    def _flush_cur() -> None:
        nonlocal cur_batch
        if cur_batch is not None:
            cur_batch.pop("_pinned", None)
            batches.append(cur_batch)
            cur_batch = None

    for unit in raw_units:
        if unit.get("_pinned"):
            _flush_cur()
            u_copy = dict(unit)
            u_copy.pop("_pinned", None)
            batches.append(u_copy)
            continue

        if cur_batch is None:
            cur_batch = dict(unit)
            cur_batch["subtree_ids"] = list(unit["subtree_ids"])
            cur_batch["titles"] = list(unit["titles"])
            continue

        same_parent = cur_batch["parent_notion_id"] == unit["parent_notion_id"]
        combined_pages = cur_batch["estimated_pages"] + unit["estimated_pages"]
        # 同一親配下で max_p 以下ならまとめる（特に cur_batch < min_p の小バッチ散乱を防止）
        if same_parent and combined_pages <= max_p:
            cur_batch["subtree_ids"].extend(unit["subtree_ids"])
            cur_batch["titles"].extend(unit["titles"])
            cur_batch["estimated_pages"] = combined_pages
        else:
            _flush_cur()
            cur_batch = dict(unit)
            cur_batch["subtree_ids"] = list(unit["subtree_ids"])
            cur_batch["titles"] = list(unit["titles"])

    _flush_cur()

    for idx, b in enumerate(batches, start=1):
        b["index"] = idx
        b["status"] = "pending"
        b["started_at"] = None
        b["finished_at"] = None
        b["elapsed_sec"] = 0.0
        b["migrated_count"] = 0
        b["errors_count"] = 0
        b["warnings"] = []

    return batches


def find_cross_batch_consolidations(
    root_node: PageNode,
    batches: List[Dict[str, Any]],
    db_consolidations: Optional[Dict[str, str]],
) -> List[Dict[str, Any]]:
    """db_triage.csv の consolidate ペア（コピー元DBと統合先DB）が別バッチへ分断されていないか検知する。"""
    if not db_consolidations or not root_node or not batches:
        return []

    node_by_norm: Dict[str, PageNode] = {}

    def _index(n: PageNode) -> None:
        if not getattr(n, "_is_virtual_container", False):
            nid = normalize_notion_id(getattr(n, "id", "") or "") or str(getattr(n, "id", "") or "")
            if nid:
                node_by_norm[nid] = n
        for c in getattr(n, "children", None) or []:
            _index(c)

    _index(root_node)

    node_to_batch: Dict[str, int] = {}

    def _collect_batch_nodes(n: PageNode, batch_idx: int, exclude_children: bool) -> None:
        nid = normalize_notion_id(getattr(n, "id", "") or "") or str(getattr(n, "id", "") or "")
        if nid:
            node_to_batch[nid] = batch_idx
        for c in getattr(n, "children", None) or []:
            if exclude_children and not _is_kept_leaf_page(c):
                continue
            _collect_batch_nodes(c, batch_idx, False)

    for b in batches:
        b_idx = int(b.get("index") or 0)
        excl = bool(b.get("exclude_child_subtrees"))
        for sid in b.get("subtree_ids") or []:
            norm_sid = normalize_notion_id(sid) or str(sid)
            start_node = node_by_norm.get(norm_sid)
            if start_node is not None:
                _collect_batch_nodes(start_node, b_idx, excl)

    cross_pairs: List[Dict[str, Any]] = []
    for copy_id, target_id in db_consolidations.items():
        c_norm = normalize_notion_id(copy_id) or str(copy_id)
        t_norm = normalize_notion_id(target_id) or str(target_id)
        if c_norm not in node_by_norm and t_norm not in node_by_norm:
            continue
        c_batch = node_to_batch.get(c_norm)
        t_batch = node_to_batch.get(t_norm)
        if c_batch != t_batch:
            c_node = node_by_norm.get(c_norm)
            t_node = node_by_norm.get(t_norm)
            cross_pairs.append({
                "copy_id": copy_id,
                "copy_title": getattr(c_node, "title", copy_id) if c_node else copy_id,
                "copy_batch": c_batch,
                "target_id": target_id,
                "target_title": getattr(t_node, "title", target_id) if t_node else target_id,
                "target_batch": t_batch,
            })
    return cross_pairs


def get_split_progress_path(runs_dir: str, env: str, group_id: str, phase: str) -> str:
    return os.path.join(runs_dir, f"auto_split_progress_{env}_{group_id}_{phase}.json")


def get_batch_checkpoint_path(base_checkpoint_path: str, phase: str, batch_index: int) -> str:
    """バッチごとに独立したチェックポイントファイルパスを返す。"""
    base_dir = os.path.dirname(os.path.abspath(base_checkpoint_path))
    stem = os.path.splitext(os.path.basename(base_checkpoint_path))[0]
    return os.path.join(base_dir, f"{stem}_{phase}_batch{batch_index:03d}.json")


def load_split_progress(path: str) -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("batches"), list):
            return data
    except Exception:
        return None
    return None


def save_split_progress(path: str, data: Dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".auto_split_", suffix=".tmp", dir=parent or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def resolve_batch_parent_confluence_id(
    parent_notion_id: Optional[str],
    registry_nodes: Dict[str, Any],
) -> Optional[str]:
    """親ノードの Notion ID から、先行バッチで作成済みの Confluence ID を解決する。"""
    if not parent_notion_id or not registry_nodes:
        return None
    norm = normalize_notion_id(parent_notion_id) or parent_notion_id
    for k in (parent_notion_id, norm):
        info = registry_nodes.get(k)
        if isinstance(info, dict) and info.get("confluence_id"):
            return str(info["confluence_id"])
    for k, info in registry_nodes.items():
        if isinstance(info, dict) and info.get("confluence_id"):
            if (normalize_notion_id(info.get("notion_id") or k) or k) == norm:
                return str(info["confluence_id"])
    return None


def reorder_split_parent_siblings(
    root_node: PageNode,
    batches: List[Dict[str, Any]],
    registry_nodes: Dict[str, Any],
    confluence_client: Any,
    max_consecutive_failures: int = 3,
) -> Dict[str, int]:
    """
    自動分割で複数バッチに分かれた親ノード直下の兄弟ページ並び順をベストエフォートで調整する。
    大きなサブツリー移動でConfluence側エラーが返ってもリトライ・深追いせずスキップする。
    """
    stats = {"parents": 0, "moved": 0, "failed": 0}
    if not root_node or not batches or not registry_nodes or confluence_client is None:
        return stats

    # 分割が発生した親ノード（exclude_child_subtrees=True で先行作成された親、および複数バッチに跨るルート）を特定
    split_parent_ids: List[Optional[str]] = []
    seen_parents: Set[Optional[str]] = set()
    for b in batches:
        if b.get("exclude_child_subtrees"):
            for sid in b.get("subtree_ids") or []:
                norm_sid = normalize_notion_id(sid) or str(sid)
                if norm_sid not in seen_parents:
                    seen_parents.add(norm_sid)
                    split_parent_ids.append(norm_sid)
    top_level_batches = [b for b in batches if b.get("parent_notion_id") is None and not b.get("exclude_child_subtrees")]
    if len(top_level_batches) > 1 and getattr(root_node, "_is_virtual_container", False):
        if None not in seen_parents:
            seen_parents.add(None)
            split_parent_ids.append(None)

    if not split_parent_ids:
        return stats

    node_by_norm: Dict[str, PageNode] = {}

    def _index(n: PageNode) -> None:
        if not getattr(n, "_is_virtual_container", False):
            nid = normalize_notion_id(getattr(n, "id", "") or "") or str(getattr(n, "id", "") or "")
            if nid:
                node_by_norm[nid] = n
        for c in getattr(n, "children", None) or []:
            _index(c)

    _index(root_node)

    def _resolve_child_cid(child: PageNode) -> Optional[str]:
        raw_id = str(getattr(child, "id", "") or "")
        norm_id = normalize_notion_id(raw_id) or raw_id
        for key in (f"{raw_id}__wrapper", f"{norm_id}__wrapper"):
            winfo = registry_nodes.get(key)
            if isinstance(winfo, dict) and winfo.get("confluence_id"):
                return str(winfo["confluence_id"])
        for key in (raw_id, norm_id):
            info = registry_nodes.get(key)
            if isinstance(info, dict):
                if info.get("wrapper_page_id"):
                    return str(info["wrapper_page_id"])
                if info.get("confluence_id"):
                    return str(info["confluence_id"])
        return None

    for p_key in split_parent_ids:
        p_node = root_node if p_key is None else node_by_norm.get(p_key)
        if p_node is None:
            continue
        valid_cids: List[str] = []
        seen_cids: Set[str] = set()
        for ch in getattr(p_node, "children", None) or []:
            cid = _resolve_child_cid(ch)
            if cid and cid not in seen_cids:
                seen_cids.add(cid)
                valid_cids.append(cid)
        if len(valid_cids) <= 1:
            continue

        stats["parents"] += 1
        consecutive_failures = 0
        for i in range(1, len(valid_cids)):
            prev_cid = valid_cids[i - 1]
            curr_cid = valid_cids[i]
            try:
                ok = bool(confluence_client.move_page_position(curr_cid, "after", prev_cid))
            except Exception:
                ok = False
            if ok:
                stats["moved"] += 1
                consecutive_failures = 0
            else:
                stats["failed"] += 1
                consecutive_failures += 1
                if max_consecutive_failures > 0 and consecutive_failures >= max_consecutive_failures:
                    break

    return stats
