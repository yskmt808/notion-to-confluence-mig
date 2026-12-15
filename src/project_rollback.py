"""
本番移行演習・テスト移行の取り消し（Rollback）エンジン。
- Notion 側へ追記した移行済みコールアウトブロックの削除（DELETE /v1/blocks/{block_id}）
- Confluence 側へ作成したページ／DBの深さ優先（子→親）削除
- レジストリバックアップ＋当該グループ分エントリ除去・チェックポイント／スナップショット・groups.csv 状態の復元
デフォルトは DRY-RUN とし、apply=True 指定時のみ破壊的変更を実行する。
"""

from __future__ import annotations

import datetime
import logging
import os
import shutil
from typing import Any, Dict, List, Optional, Set

from src.extractor import normalize_notion_id
from src.notion_marker import NotionMigrationMarker
from src.project_manager import (
    get_env_paths,
    get_group,
    list_group_manifests,
    update_group_fields,
)
from src.registry import load_registry_file, save_registry_file
from src.rollback import revert_resolved_references_in_registry

logger = logging.getLogger(__name__)


def rollback_group(
    project_dir: str,
    env: str,
    group_id: str,
    phase: str = "all",
    apply: bool = False,
    confluence_client: Optional[Any] = None,
    notion_token: Optional[str] = None,
) -> Dict[str, Any]:
    """
    指定環境・グループの移行を取り消す（デフォルトは DRY-RUN）。
    - phase="final": 最終移行演習で付与した Notion コールアウト/DB説明のみ取り消し、Confluence側の差分転送結果は維持する
    - phase="all": 当該グループの全フェーズ（pre + final）で作成した Confluence ノード・Notion コールアウト・レジストリ登録・スナップショットを取り消し
    """
    group = get_group(project_dir, group_id)
    paths = get_env_paths(project_dir, env, group_id)
    manifests = list_group_manifests(project_dir, env, group_id, phase=phase)

    # 1. Confluence 削除対象ノードの収集（phase="all" のみ。phase="final" は差分転送を維持するため削除しない）
    seen_conf_ids: Set[str] = set()
    conf_targets: List[Dict[str, Any]] = []
    rolled_back_notion_ids: Set[str] = set()

    if phase != "final":
        for m in reversed(manifests):
            for node in reversed(m.get("created_nodes") or []):
                cid = str(node.get("confluence_id") or "").strip()
                nid = normalize_notion_id(node.get("notion_id") or "")
                if nid:
                    rolled_back_notion_ids.add(nid)
                if cid and cid not in seen_conf_ids:
                    seen_conf_ids.add(cid)
                    conf_targets.append({
                        "confluence_id": cid,
                        "notion_id": nid,
                        "title": str(node.get("title") or ""),
                        "node_type": str(node.get("node_type") or "page"),
                        "url": str(node.get("url") or ""),
                    })

    # 2. Notion コールアウト取り消し計画（/実行）
    notion_summary: Dict[str, Any] = {"planned": 0, "deleted": 0, "failed": 0, "items": []}
    if os.path.exists(paths["notion_marked"]):
        marker = NotionMigrationMarker(
            notion_token=notion_token or "",
            ledger_path=paths["notion_marked"],
        )
        notion_summary = marker.unmark_group(group_id, dry_run=(not apply))

    # 3. Confluence 削除実行（apply=True 時のみ）
    conf_deleted: List[Dict[str, Any]] = []
    conf_failed: List[Dict[str, Any]] = []
    if apply and conf_targets:
        if confluence_client is None:
            raise ValueError("apply=True で Confluence ノードを削除するには confluence_client が必要です。")
        for item in conf_targets:
            cid = item["confluence_id"]
            ntype = item["node_type"]
            try:
                if hasattr(confluence_client, "last_delete_status"):
                    confluence_client.last_delete_status = None
                if ntype == "database":
                    ok = bool(confluence_client.delete_database(cid))
                else:
                    ok = bool(confluence_client.delete_page(cid))
            except Exception as e:
                logger.warning(f"Rollback delete failed for {ntype} {cid} ({item['title']}): {e}")
                ok = False
            if ok:
                conf_deleted.append(item)
            elif getattr(confluence_client, "last_delete_status", None) == 404:
                # 親ページ削除に伴う子ページの自動アーカイブ／削除や、再作成済み旧DB等で既に404のものは正常終了扱い
                logger.info(f"Rollback skip already-deleted/archived {ntype} {cid} ({item['title']})")
                conf_deleted.append(item)
            else:
                conf_failed.append(item)

    # 4. 残存ページ参照の未展開差し戻し（phase="all"）＋レジストリ・チェックポイント・スナップショット・groups.csv の復元
    registry_backup_path: Optional[str] = None
    registry_removed_count = 0
    reverted_references = 0
    if os.path.exists(paths["registry"]) and (rolled_back_notion_ids or seen_conf_ids):
        reg = load_registry_file(paths["registry"])
        nodes_map = reg.get("nodes") or {}
        to_remove = [
            k for k in list(nodes_map.keys())
            if (normalize_notion_id(k) or k) in rolled_back_notion_ids
            or str((nodes_map.get(k) or {}).get("confluence_id") or "") in seen_conf_ids
        ]
        registry_removed_count = len(to_remove)
        deleted_titles = {str(t.get("title") or "") for t in conf_targets if t.get("title")}
        deleted_urls = {str(t.get("url") or "") for t in conf_targets if t.get("url")}
        if apply:
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            registry_backup_path = f"{paths['registry']}.bak_{ts}"
            shutil.copy2(paths["registry"], registry_backup_path)
            ref_res = revert_resolved_references_in_registry(
                reg_data=reg,
                rollback_nids=rolled_back_notion_ids,
                deleted_conf_ids=seen_conf_ids,
                confluence_client=confluence_client,
                default_space_key=(group.get("confluence_space_key") or ""),
                deleted_titles=deleted_titles,
                deleted_urls=deleted_urls,
                dry_run=False,
            )
            reverted_references = ref_res["reverted_references"]
            save_registry_file(paths["registry"], reg)

    removed_files: List[str] = []
    if apply:
        if phase == "all":
            if os.path.exists(paths["checkpoint"]):
                os.remove(paths["checkpoint"])
                removed_files.append(paths["checkpoint"])
            if os.path.exists(paths["snapshot"]):
                os.remove(paths["snapshot"])
                removed_files.append(paths["snapshot"])

        cur_status = group.get("phase_status") or "planned"
        if phase == "final" and cur_status == "finalized":
            next_status = "pre_transferred"
        elif phase == "all":
            next_status = "ready" if group.get("last_test_at") else "planned"
        else:
            next_status = cur_status
        update_group_fields(project_dir, group_id, {"phase_status": next_status})

    return {
        "dry_run": not apply,
        "group_id": group_id,
        "env": env,
        "phase": phase,
        "manifests_matched": len(manifests),
        "confluence_planned": len(conf_targets),
        "confluence_deleted": len(conf_deleted),
        "confluence_failed": conf_failed,
        "notion_unmark": notion_summary,
        "registry_removed_count": registry_removed_count,
        "registry_backup_path": registry_backup_path,
        "reverted_references": reverted_references,
        "removed_files": removed_files,
    }
