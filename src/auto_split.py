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


def _format_duration_sec(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}s"
    mins, rem_sec = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m{rem_sec:02d}s"
    hours, rem_min = divmod(mins, 60)
    return f"{hours}h{rem_min:02d}m"


def extract_root_tree_name(root_node: Optional[PageNode], max_titles: int = 3) -> str:
    """PageNode ルートから表示用のルートツリー名を取り出す。"""
    if root_node is None:
        return ""
    if getattr(root_node, "_is_virtual_container", False):
        titles = [
            str(getattr(c, "title", "") or getattr(c, "id", "")).strip()
            for c in (getattr(root_node, "children", None) or [])
            if str(getattr(c, "title", "") or getattr(c, "id", "")).strip()
        ]
        if not titles:
            return ""
        label = ", ".join(titles[:max_titles])
        if len(titles) > max_titles:
            label += f" 他{len(titles) - max_titles}件"
        return label
    return str(getattr(root_node, "title", "") or getattr(root_node, "id", "")).strip()


def format_batch_root_label(
    titles: Optional[List[str]],
    root_tree_name: str = "",
    max_titles: int = 3,
) -> str:
    """バッチのルートツリー表示名（全体ルート名 + バッチ代表タイトル）を整形する。"""
    cleaned = [str(t or "").strip() for t in (titles or []) if str(t or "").strip()]
    batch_label = ", ".join(cleaned[:max_titles])
    if len(cleaned) > max_titles:
        batch_label += f" 他{len(cleaned) - max_titles}件"
    root = str(root_tree_name or "").strip()
    if root and batch_label:
        if batch_label == root or batch_label.startswith(f"{root} ("):
            return batch_label
        return f"{root} / {batch_label}"
    return root or batch_label


def read_batch_checkpoint_summary(checkpoint_path: str) -> Optional[Dict[str, Any]]:
    """バッチ固有チェックポイントJSONから進捗サマリーを安全に読み取る。"""
    if not checkpoint_path or not os.path.exists(checkpoint_path):
        return None
    try:
        with open(checkpoint_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        stats = data.get("stats") if isinstance(data.get("stats"), dict) else None
        if stats is not None:
            total_recorded = int(stats.get("total_recorded_nodes") or 0)
            pass1_completed = int(stats.get("pass1_completed") or 0)
            pass2_completed = int(stats.get("pass2_completed") or 0)
            shell_created = int(stats.get("shell_created") or 0)
        else:
            nodes = data.get("nodes") if isinstance(data.get("nodes"), dict) else {}
            total_recorded = len(nodes)
            pass1_completed = sum(1 for n in nodes.values() if isinstance(n, dict) and n.get("pass1_done"))
            pass2_completed = sum(1 for n in nodes.values() if isinstance(n, dict) and n.get("pass2_done"))
            shell_created = sum(
                1 for n in nodes.values()
                if isinstance(n, dict) and n.get("shell_created") and not n.get("pass1_done")
            )
        return {
            "path": checkpoint_path,
            "status": str(data.get("status") or ""),
            "last_updated_at": str(data.get("last_updated_at") or ""),
            "total_recorded_nodes": total_recorded,
            "pass1_completed": pass1_completed,
            "pass2_completed": pass2_completed,
            "shell_created": shell_created,
        }
    except Exception:
        return None


def summarize_split_progress(
    progress_data: Dict[str, Any],
    base_checkpoint_path: Optional[str] = None,
    progress_path: str = "",
) -> Dict[str, Any]:
    """auto_split_progress JSON と実行中/失敗バッチのチェックポイントを集計して状態辞書を返す。"""
    batches = list(progress_data.get("batches") or [])
    phase = str(progress_data.get("phase") or "pre")
    counts = {"completed": 0, "running": 0, "failed": 0, "pending": 0}
    completed_est_pages = 0
    total_migrated = 0
    total_elapsed = 0.0
    total_errors = 0
    total_est_from_batches = 0
    enriched_batches: List[Dict[str, Any]] = []

    for b in batches:
        status = str(b.get("status") or "pending")
        if status not in counts:
            counts[status] = 0
        counts[status] += 1

        est = int(b.get("estimated_pages") or 0)
        total_est_from_batches += est
        if status == "completed":
            completed_est_pages += est
        total_migrated += int(b.get("migrated_count") or 0)
        total_elapsed += float(b.get("elapsed_sec") or 0.0)
        total_errors += int(b.get("errors_count") or 0)

        item = dict(b)
        item["checkpoint"] = None
        if base_checkpoint_path and status in ("running", "failed") and b.get("index") is not None:
            cp_path = get_batch_checkpoint_path(base_checkpoint_path, phase, int(b["index"]))
            item["checkpoint"] = read_batch_checkpoint_summary(cp_path)
        enriched_batches.append(item)

    total_batches = len(batches)
    total_pages = int(progress_data.get("total_pages") or total_est_from_batches)
    if total_batches > 0 and counts["completed"] == total_batches:
        overall_status = "completed"
    elif counts["failed"] > 0:
        overall_status = "failed"
    elif counts["running"] > 0:
        overall_status = "running"
    else:
        overall_status = "pending"

    root_tree_name = str(progress_data.get("root_tree_name") or "").strip()
    if not root_tree_name and batches:
        first_titles = batches[0].get("titles") or []
        if first_titles:
            root_tree_name = str(first_titles[0]).replace(" (本体+葉ページ)", "").strip()

    return {
        "env": str(progress_data.get("env") or ""),
        "group_id": str(progress_data.get("group_id") or ""),
        "phase": phase,
        "overall_status": overall_status,
        "root_tree_name": root_tree_name,
        "progress_path": progress_path,
        "created_at": str(progress_data.get("created_at") or ""),
        "min_pages": int(progress_data.get("min_pages") or 0),
        "max_pages": int(progress_data.get("max_pages") or 0),
        "total_batches": total_batches,
        "total_pages": total_pages,
        "counts": counts,
        "completed_estimated_pages": completed_est_pages,
        "total_migrated_count": total_migrated,
        "total_elapsed_sec": round(total_elapsed, 2),
        "total_errors": total_errors,
        "batches": enriched_batches,
    }


def format_split_status_report(summary: Dict[str, Any], *, show_all: bool = False) -> str:
    """summarize_split_progress の結果を人間が読みやすいテキスト表へ整形する。"""
    counts = summary.get("counts") or {}
    total_batches = int(summary.get("total_batches") or 0)
    total_pages = int(summary.get("total_pages") or 0)
    comp_est = int(summary.get("completed_estimated_pages") or 0)
    pct = (comp_est / total_pages * 100.0) if total_pages > 0 else (100.0 if total_batches > 0 and counts.get("completed", 0) == total_batches else 0.0)

    status_icon = {
        "completed": "✅ completed",
        "running": "⏳ running",
        "failed": "❌ failed",
        "pending": "🕒 pending",
    }.get(summary.get("overall_status", ""), summary.get("overall_status", "unknown"))

    lines = [
        f"🧩 auto-split ジョブ状態 [{summary.get('env')}/{summary.get('group_id')}/{summary.get('phase')}]: {status_icon}",
    ]
    if summary.get("root_tree_name"):
        lines.append(f"   ルートツリー : {summary['root_tree_name']}")
    if summary.get("progress_path"):
        lines.append(f"   進捗ファイル : {summary['progress_path']}")
    lines.append(
        f"   バッチ進捗   : 完了 {counts.get('completed', 0)}/{total_batches} "
        f"(実行中 {counts.get('running', 0)}, 失敗 {counts.get('failed', 0)}, 未着手 {counts.get('pending', 0)})"
    )
    lines.append(
        f"   ページ進捗   : 完了推定 {comp_est}/{total_pages} ({pct:.1f}%) | "
        f"実績移行 {summary.get('total_migrated_count', 0)} 件 | "
        f"経過 {_format_duration_sec(float(summary.get('total_elapsed_sec') or 0.0))} | "
        f"エラー {summary.get('total_errors', 0)} 件"
    )

    batches = list(summary.get("batches") or [])
    active_batches = [b for b in batches if b.get("status") in ("running", "failed")]
    if active_batches:
        lines.append("   --- 実行中 / 失敗バッチ ---")
        for b in active_batches:
            b_title = ", ".join(b.get("titles") or [])
            if len(b_title) > 70:
                b_title = b_title[:67] + "..."
            lines.append(
                f"   • Job {b.get('index')}/{total_batches} [{b.get('status')}] "
                f"推定 {b.get('estimated_pages', 0)}件 | {b_title}"
            )
            cp = b.get("checkpoint")
            if isinstance(cp, dict):
                upd = f" | 更新: {cp['last_updated_at']}" if cp.get("last_updated_at") else ""
                lines.append(
                    f"     CP({cp.get('status') or 'UNKNOWN'}): "
                    f"Pass1={cp.get('pass1_completed', 0)} / Pass2={cp.get('pass2_completed', 0)} / "
                    f"記録={cp.get('total_recorded_nodes', 0)}{upd}"
                )

    if batches:
        lines.append("   --- バッチ一覧 ---")
        visible_indices: Set[int] = set()
        if show_all or total_batches <= 15:
            visible_indices = {i for i in range(total_batches)}
        else:
            for i, b in enumerate(batches):
                if b.get("status") in ("running", "failed"):
                    for j in range(max(0, i - 1), min(total_batches, i + 2)):
                        visible_indices.add(j)
            visible_indices.add(0)
            visible_indices.add(total_batches - 1)

        prev_i = -1
        for i, b in enumerate(batches):
            if i not in visible_indices:
                continue
            if prev_i >= 0 and i - prev_i > 1:
                lines.append(f"   ... ({i - prev_i - 1} バッチ省略。全件表示は --all)")
            prev_i = i
            st = str(b.get("status") or "pending")
            b_title = ", ".join(b.get("titles") or [])
            if len(b_title) > 55:
                b_title = b_title[:52] + "..."
            dur = _format_duration_sec(float(b.get("elapsed_sec") or 0.0)) if b.get("elapsed_sec") else "-"
            mig = f"{b.get('migrated_count', 0)}" if st == "completed" else "-"
            cp = b.get("checkpoint")
            cp_tag = f" [P1:{cp.get('pass1_completed', 0)} P2:{cp.get('pass2_completed', 0)}]" if isinstance(cp, dict) else ""
            lines.append(
                f"   Job {b.get('index', i + 1):>3}/{total_batches:<3} [{st:<9}] "
                f"推定:{b.get('estimated_pages', 0):>5} 移行:{mig:>5} 時間:{dur:>7}{cp_tag} | {b_title}"
            )

    return "\n".join(lines)
