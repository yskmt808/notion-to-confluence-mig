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
import time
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
    delete_interval_sec: Optional[float] = None,
    skip_confluence_delete: bool = False,
) -> Dict[str, Any]:
    """
    指定環境・グループの移行を取り消す（デフォルトは DRY-RUN）。
    - phase="final": 最終移行演習で付与した Notion コールアウト/DB説明のみ取り消し、Confluence側の差分転送結果は維持する
    - phase="all": 当該グループの全フェーズ（pre + final）で作成した Confluence ノード・Notion コールアウト・レジストリ登録・スナップショットを取り消し
    - skip_confluence_delete=True: Confluence 側のページ/DB削除と参照差し戻しAPIをスキップし、ローカル状態（レジストリ・チェックポイント・auto-split進捗・スナップショット・groups.csv）のみ取り消す（テストスペース作り直し向け）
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
        if apply:
            print("🏷️ Notion 側移行済みマーカーを確認中...", flush=True)
        marker = NotionMigrationMarker(
            notion_token=notion_token or "",
            ledger_path=paths["notion_marked"],
        )
        notion_summary = marker.unmark_group(group_id, dry_run=(not apply))

    # 3. Confluence 削除実行（apply=True かつ skip_confluence_delete=False 時のみ）
    conf_deleted: List[Dict[str, Any]] = []
    conf_failed: List[Dict[str, Any]] = []
    if skip_confluence_delete and conf_targets:
        print(
            f"⏭️ --skip-confluence-delete 指定のため Confluence 削除をスキップします "
            f"(対象={len(conf_targets)} 件, ローカル状態のみ整理)",
            flush=True,
        )
    elif apply and conf_targets:
        if confluence_client is None:
            raise ValueError("apply=True で Confluence ノードを削除するには confluence_client が必要です。")
        if delete_interval_sec is not None:
            cur_interval = max(0.0, float(delete_interval_sec))
        else:
            is_mock_client = (
                "unittest.mock" in type(confluence_client).__module__
                or "unittest.mock" in type(getattr(confluence_client, "delete_page", None)).__module__
            )
            cur_interval = 0.0 if is_mock_client else 0.25
        total_targets = len(conf_targets)
        t_del_start = time.monotonic()
        last_progress_ts = t_del_start
        print(
            f"🗑️ Confluence ノード削除を開始します (全 {total_targets} 件, リクエスト間隔={cur_interval:.2f}s)...",
            flush=True,
        )
        for idx, item in enumerate(conf_targets, start=1):
            if idx > 1 and cur_interval > 0:
                time.sleep(cur_interval)
            cid = item["confluence_id"]
            ntype = item["node_type"]
            title = str(item.get("title") or "")
            try:
                if hasattr(confluence_client, "last_delete_status"):
                    confluence_client.last_delete_status = None
                if ntype == "database":
                    ok = bool(confluence_client.delete_database(cid))
                else:
                    ok = bool(confluence_client.delete_page(cid))
            except Exception as e:
                logger.warning(f"Rollback delete failed for {ntype} {cid} ({title}): {e}")
                ok = False
            last_status = getattr(confluence_client, "last_delete_status", None)
            if ok:
                conf_deleted.append(item)
            elif last_status == 404:
                # 親ページ削除に伴う子ページの自動アーカイブ／削除や、再作成済み旧DB等で既に404のものは正常終了扱い
                logger.info(f"Rollback skip already-deleted/archived {ntype} {cid} ({title})")
                conf_deleted.append(item)
            else:
                conf_failed.append(item)
                if last_status == 429 and delete_interval_sec is None:
                    cur_interval = min(1.5, max(0.5, cur_interval * 1.5))

            now_ts = time.monotonic()
            if idx == total_targets or idx % 10 == 0 or (now_ts - last_progress_ts) >= 3.0:
                last_progress_ts = now_ts
                pct = (idx / total_targets) * 100.0
                elapsed = now_ts - t_del_start
                print(
                    f"   ⏳ 削除進捗: {idx}/{total_targets} ({pct:.1f}%) | "
                    f"成功={len(conf_deleted)}, 失敗={len(conf_failed)} | "
                    f"経過={elapsed:.1f}s | [{ntype}] {title[:35]} ({cid})",
                    flush=True,
                )
        print(
            f"✅ Confluence ノード削除完了: 成功={len(conf_deleted)}/{total_targets}, "
            f"失敗={len(conf_failed)} (所要={time.monotonic() - t_del_start:.1f}s)",
            flush=True,
        )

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
            print(
                f"🔗 他グループの参照差し戻し・レジストリ更新を実行中 (レジストリ削除対象={registry_removed_count} 件)...",
                flush=True,
            )
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            registry_backup_path = f"{paths['registry']}.bak_{ts}"
            shutil.copy2(paths["registry"], registry_backup_path)
            ref_res = revert_resolved_references_in_registry(
                reg_data=reg,
                rollback_nids=rolled_back_notion_ids,
                deleted_conf_ids=seen_conf_ids,
                confluence_client=(None if skip_confluence_delete else confluence_client),
                default_space_key=(group.get("confluence_space_key") or ""),
                deleted_titles=deleted_titles,
                deleted_urls=deleted_urls,
                dry_run=False,
            )
            reverted_references = ref_res["reverted_references"]
            save_registry_file(paths["registry"], reg)
            print(f"✅ 参照差し戻し・レジストリ更新完了: 参照差し戻し={reverted_references} 件", flush=True)

    removed_files: List[str] = []
    if apply:
        if phase == "all":
            if os.path.exists(paths["checkpoint"]):
                os.remove(paths["checkpoint"])
                removed_files.append(paths["checkpoint"])
            if os.path.exists(paths["snapshot"]):
                os.remove(paths["snapshot"])
                removed_files.append(paths["snapshot"])
            if skip_confluence_delete:
                import glob as _glob
                cp_dir = os.path.dirname(os.path.abspath(paths["checkpoint"])) if paths.get("checkpoint") else ""
                if cp_dir and os.path.isdir(cp_dir):
                    for pat in (f"{group_id}_checkpoint*.json", f"{group_id}_retry_*.json"):
                        for p in sorted(_glob.glob(os.path.join(cp_dir, pat))):
                            if p not in removed_files and os.path.isfile(p):
                                os.remove(p)
                                removed_files.append(p)
                runs_dir = paths.get("runs_dir") or ""
                if runs_dir and os.path.isdir(runs_dir):
                    for p in sorted(_glob.glob(os.path.join(runs_dir, f"auto_split_progress_{env}_{group_id}_*.json"))):
                        if p not in removed_files and os.path.isfile(p):
                            os.remove(p)
                            removed_files.append(p)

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
        "skip_confluence_delete": bool(skip_confluence_delete),
        "notion_unmark": notion_summary,
        "registry_removed_count": registry_removed_count,
        "registry_backup_path": registry_backup_path,
        "reverted_references": reverted_references,
        "removed_files": removed_files,
    }
