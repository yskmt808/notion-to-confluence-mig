"""
移行処理のチェックポイント保存・レジューム（Resume from Checkpoint）マネージャー。
各ノードのPass 1（作成）およびPass 2（リンク解決）の完了状態を逐次アトミックに永続化し、
障害や手動中断からの安全な再開を実現します。
"""

import os
import json
import time
import errno
import random
import tempfile
import logging
import threading
from datetime import datetime
from typing import Dict, Any, Optional, List, Set, Tuple
import src.logger_util
from src.timezone_util import get_local_timezone

logger = logging.getLogger(__name__)

DEFAULT_CHECKPOINT_PATH = "migration_checkpoint.json"


class CheckpointWriteError(RuntimeError):
    """チェックポイントファイルへのアトミック書き込みが恒久的に失敗した場合の例外。"""
    pass


def _is_retryable_write_error(exc: BaseException) -> bool:
    """Windows Defender / クラウド同期 (WinError 5, 32) や一時的ファイルロック競合か判定する。"""
    if isinstance(exc, PermissionError):
        return True
    winerr = getattr(exc, "winerror", None)
    if winerr in (5, 32):
        return True
    err_no = getattr(exc, "errno", None)
    if err_no in (errno.EACCES, errno.EPERM, errno.EBUSY):
        return True
    return False


class MigrationCheckpoint:
    """移行進捗のチェックポイント状態を管理するクラス。"""

    def __init__(
        self,
        checkpoint_path: str = DEFAULT_CHECKPOINT_PATH,
        save_interval_sec: float = 0.0,
        max_pending_changes: int = 50,
        max_retries: int = 5,
        retry_base_delay: float = 0.1,
    ):
        self.checkpoint_path = checkpoint_path
        self.save_interval_sec = max(0.0, float(save_interval_sec))
        self.max_pending_changes = max(1, int(max_pending_changes))
        self.max_retries = max(0, int(max_retries))
        self.retry_base_delay = max(0.0, float(retry_base_delay))
        self._last_saved_time: float = 0.0
        self._pending_changes: int = 0
        self.write_failed: bool = False
        self._lock = threading.RLock()
        local_tz = get_local_timezone()
        self.session_id: str = datetime.now(local_tz).strftime("%Y%m%d_%H%M%S")
        self.started_at: str = datetime.now(local_tz).isoformat()
        self.last_updated_at: str = self.started_at
        self.status: str = "IN_PROGRESS"  # "IN_PROGRESS", "INTERRUPTED", "COMPLETED"
        self.source_info: Dict[str, Any] = {}
        self.space_key: str = ""
        self.parent_id: Optional[str] = None
        self.nodes: Dict[str, Dict[str, Any]] = {}
        self.remote_resolution_cache: Dict[str, Any] = {"misses": [], "resolved": {}}

    def load(self) -> bool:
        """既存のチェックポイントファイルが存在する場合に読み込む。成功時 True を返す。"""
        with self._lock:
            if not os.path.exists(self.checkpoint_path):
                return False
            try:
                with open(self.checkpoint_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.session_id = data.get("session_id", self.session_id)
                self.started_at = data.get("started_at", self.started_at)
                self.last_updated_at = data.get("last_updated_at", self.last_updated_at)
                self.status = data.get("status", "IN_PROGRESS")
                self.source_info = data.get("source_info", {})
                self.space_key = data.get("space_key", "")
                self.parent_id = data.get("parent_id")
                self.nodes = data.get("nodes", {})
                raw_rrc = data.get("remote_resolution_cache")
                if isinstance(raw_rrc, dict):
                    self.remote_resolution_cache = {
                        "misses": list(raw_rrc.get("misses") or []),
                        "resolved": dict(raw_rrc.get("resolved") or {}),
                    }
                else:
                    self.remote_resolution_cache = {"misses": [], "resolved": {}}
                logger.info(f"Loaded migration checkpoint from [{self.checkpoint_path}]: {len(self.nodes)} nodes recorded (Status: {self.status})")
                return True
            except Exception as e:
                logger.warning(f"Could not load checkpoint from [{self.checkpoint_path}]: {e}")
                return False

    def save(self, force: bool = False):
        """現在のチェックポイント状態を一時ファイル経由で安全（アトミック）に保存する。
        一時的なロック競合（PermissionError / WinError 5, 32 等）は WARNING ログで指数バックオフリトライし、
        全リトライ上限を超過した恒久書込障害時は ERROR ログを出力して CheckpointWriteError を送出する。
        """
        acquired_immediately = self._lock.acquire(blocking=False)
        if not acquired_immediately:
            logger.notice(f"Checkpoint lock contention detected: thread {threading.get_ident()} waiting for lock on {self.checkpoint_path}...")
            self._lock.acquire()

        tmp_path: Optional[str] = None
        try:
            now = time.time()
            if not force and self.save_interval_sec > 0.0:
                if (now - self._last_saved_time < self.save_interval_sec) and (self._pending_changes < self.max_pending_changes):
                    self._pending_changes += 1
                    return

            self.last_updated_at = datetime.now(get_local_timezone()).isoformat()
            data = {
                "version": "1.0",
                "session_id": self.session_id,
                "started_at": self.started_at,
                "last_updated_at": self.last_updated_at,
                "status": self.status,
                "space_key": self.space_key,
                "parent_id": self.parent_id,
                "source_info": self.source_info,
                "stats": {
                    "total_recorded_nodes": len(self.nodes),
                    "shell_created": sum(
                        1 for n in self.nodes.values() if n.get("shell_created") and not n.get("pass1_done")
                    ),
                    "pass1_completed": sum(1 for n in self.nodes.values() if n.get("pass1_done")),
                    "pass2_completed": sum(1 for n in self.nodes.values() if n.get("pass2_done")),
                    "databases_pending_indexing": sum(1 for n in self.nodes.values() if n.get("pending_row_views")),
                },
                "nodes": self.nodes,
                "remote_resolution_cache": self.remote_resolution_cache,
            }

            abs_cp_path = os.path.abspath(self.checkpoint_path)
            parent_dir = os.path.dirname(abs_cp_path) or "."
            base_name = os.path.basename(abs_cp_path) or "migration_checkpoint.json"

            for attempt in range(self.max_retries + 1):
                try:
                    if tmp_path is None:
                        os.makedirs(parent_dir, exist_ok=True)
                        with tempfile.NamedTemporaryFile(
                            mode="w",
                            encoding="utf-8",
                            dir=parent_dir,
                            prefix=f".{base_name}.",
                            suffix=".tmp",
                            delete=False,
                        ) as f:
                            tmp_path = f.name
                            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
                            f.flush()
                        if os.name != "nt":
                            try:
                                os.chmod(tmp_path, 0o600)
                            except Exception:
                                pass

                    os.replace(tmp_path, self.checkpoint_path)
                    tmp_path = None
                    self._last_saved_time = time.time()
                    self._pending_changes = 0
                    self.write_failed = False
                    return
                except Exception as e:
                    was_missing_tmp = isinstance(e, FileNotFoundError) and tmp_path is not None and not os.path.exists(tmp_path)
                    if was_missing_tmp:
                        tmp_path = None
                    retryable = _is_retryable_write_error(e) or was_missing_tmp
                    if retryable and attempt < self.max_retries:
                        delay = self.retry_base_delay * (2 ** attempt) + random.uniform(0.0, self.retry_base_delay * 0.5)
                        logger.warning(
                            f"Checkpoint write contention on [{self.checkpoint_path}] "
                            f"(attempt {attempt + 1}/{self.max_retries + 1}), retrying in {delay:.2f}s: {e}"
                        )
                        if delay > 0:
                            time.sleep(delay)
                        continue

                    self._last_saved_time = time.time()
                    self.write_failed = True
                    logger.error(
                        f"Failed to write checkpoint atomically to [{self.checkpoint_path}] "
                        f"after {attempt + 1} attempt(s): {e}"
                    )
                    raise CheckpointWriteError(
                        f"Failed to write checkpoint atomically to [{self.checkpoint_path}]: {e}"
                    ) from e
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            self._lock.release()

    def flush(self):
        """保留中のチェックポイント変更を即座にディスクへ書き出す。"""
        with self._lock:
            self.save(force=True)

    def unmark_pass1(self, node_id: str):
        """ノードのPass 1完了状態を取り消し、未完了状態に戻す（エラーロールバック用）。"""
        with self._lock:
            if node_id in self.nodes:
                self.nodes[node_id]["pass1_done"] = False
                self.nodes[node_id].pop("shell_created", None)
                self.nodes[node_id].pop("confluence_id", None)
                self.save(force=True)
                logger.notice(f"Unmarked Pass 1 for node [{node_id}] in checkpoint.")

    def remove_node(self, node_id: str):
        """ノードをチェックポイント記録から完全に削除する。"""
        with self._lock:
            if node_id in self.nodes:
                self.nodes.pop(node_id, None)
                self.save(force=True)
                logger.notice(f"Removed node [{node_id}] from checkpoint.")

    def is_pass1_done(self, node_id: str) -> bool:
        """指定ノードがPass 1（Confluenceページ/DB作成）を完了しているか判定。"""
        with self._lock:
            node_entry = self.nodes.get(node_id)
            return bool(node_entry and node_entry.get("pass1_done") and node_entry.get("confluence_id"))

    def is_shell_created(self, node_id: str) -> bool:
        """指定ノードが空ページ（シェル）作成のみ完了し、中身更新が未完了か判定。"""
        with self._lock:
            node_entry = self.nodes.get(node_id)
            return bool(
                node_entry
                and node_entry.get("shell_created")
                and not node_entry.get("pass1_done")
                and node_entry.get("confluence_id")
            )

    def record_shell_created(
        self,
        node_id: str,
        confluence_id: str,
        title: str,
        url: str,
        node_type: str,
    ):
        """ノードの先行ページ枠（シェル）作成のみ完了したことを記録し保存する。"""
        with self._lock:
            existing = dict(self.nodes.get(node_id, {}))
            existing.update({
                "notion_id": node_id,
                "confluence_id": str(confluence_id),
                "title": title,
                "url": url,
                "node_type": node_type,
                "shell_created": True,
                "pass1_done": False,
                "shell_timestamp": datetime.now(get_local_timezone()).isoformat(),
            })
            self.nodes[node_id] = existing
            self.save()

    def is_pass2_done(self, node_id: str) -> bool:
        """指定ノードがPass 2（リンク解決・更新）を完了しているか判定。"""
        with self._lock:
            node_entry = self.nodes.get(node_id)
            return bool(node_entry and node_entry.get("pass2_done"))

    def record_pass1(
        self,
        node_id: str,
        confluence_id: str,
        title: str,
        url: str,
        node_type: str,
        views: Optional[Dict[str, str]] = None,
        views_info: Optional[list] = None,
        pending_row_views: Optional[List[str]] = None,
    ):
        """ノードのPass 1完了を記録し保存する。"""
        with self._lock:
            existing = dict(self.nodes.get(node_id, {}))
            existing.update({
                "notion_id": node_id,
                "confluence_id": str(confluence_id),
                "title": title,
                "url": url,
                "node_type": node_type,
                "pass1_done": True,
                "pass1_timestamp": datetime.now(get_local_timezone()).isoformat(),
            })
            if views:
                existing["views"] = views
            if views_info:
                existing["views_info"] = views_info
            if pending_row_views is not None:
                existing["pending_row_views"] = pending_row_views
            self.nodes[node_id] = existing
            self.save()

    def record_pass2(self, node_id: str):
        """ノードのPass 2完了を記録し保存する。"""
        with self._lock:
            if node_id in self.nodes:
                self.nodes[node_id]["pass2_done"] = True
                self.nodes[node_id]["pass2_timestamp"] = datetime.now(get_local_timezone()).isoformat()
                self.save()

    def record_pending_row_views(self, node_id: str, pending_child_ids: List[str]):
        """データベースノードに対する未完了の行ビュー解決子ページIDリストを記録する。"""
        with self._lock:
            if node_id in self.nodes:
                self.nodes[node_id]["pending_row_views"] = pending_child_ids
                self.save()

    def get_pending_row_views(self, node_id: str) -> List[str]:
        """指定データベースノードの未完了行ビュー子ページIDリストを取得する。"""
        with self._lock:
            node_entry = self.nodes.get(node_id, {})
            return list(node_entry.get("pending_row_views", []))

    def get_databases_with_pending_row_views(self) -> Dict[str, Dict[str, Any]]:
        """行ビュー解決が未完了の全データベースノード情報を返す。"""
        with self._lock:
            results = {}
            for nid, item in self.nodes.items():
                if item.get("node_type") == "database" and item.get("pending_row_views"):
                    results[nid] = item
            return results

    def mark_row_views_resolved(self, node_id: str, resolved_child_ids: List[str]):
        """解決済みの行ビュー子ページIDをリストから除去し、全て完了した場合は空にする。"""
        with self._lock:
            if node_id in self.nodes:
                current_pending = set(self.nodes[node_id].get("pending_row_views", []))
                current_pending.difference_update(resolved_child_ids)
                self.nodes[node_id]["pending_row_views"] = sorted(list(current_pending))
                self.save()

    def get_node_info(self, node_id: str) -> Optional[Dict[str, Any]]:
        """記録されているノード情報のスナップショットを返す。"""
        with self._lock:
            entry = self.nodes.get(node_id)
            return dict(entry) if isinstance(entry, dict) else entry

    def get_migration_map(self) -> Dict[str, Dict[str, Any]]:
        """ConfluenceImporterで利用可能な migration_map 形式の辞書を生成して返す。"""
        with self._lock:
            result = {}
            for nid, item in self.nodes.items():
                if item.get("pass1_done") and item.get("confluence_id"):
                    entry = {
                        "confluence_id": item["confluence_id"],
                        "title": item["title"],
                        "url": item["url"],
                        "node_type": item["node_type"],
                    }
                    if "views" in item:
                        entry["views"] = item["views"]
                    if "views_info" in item:
                        entry["views_info"] = item["views_info"]
                    if "pending_row_views" in item:
                        entry["pending_row_views"] = item["pending_row_views"]
                    result[nid] = entry
            return result

    def get_shell_created_map(self) -> Dict[str, Dict[str, Any]]:
        """Pass 1 未完了のまま shell_created 済みのノード（タイトル・Confluence ID予約用）を返す。"""
        with self._lock:
            result = {}
            for nid, item in self.nodes.items():
                if not item.get("pass1_done") and item.get("shell_created") and item.get("confluence_id"):
                    result[nid] = {
                        "confluence_id": item["confluence_id"],
                        "title": item.get("title", ""),
                        "url": item.get("url", ""),
                        "node_type": item.get("node_type", "page"),
                    }
            return result

    def get_remote_resolution_cache(self) -> Tuple[Set[Tuple[str, str]], Dict[str, Dict[str, Any]]]:
        """前回の外部参照解決で判明した miss キー集合とリモート解決済みノードマップを返す。"""
        with self._lock:
            misses: Set[Tuple[str, str]] = set()
            for item in self.remote_resolution_cache.get("misses") or []:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    misses.add((str(item[0]), str(item[1])))
            resolved = {
                str(k): dict(v)
                for k, v in (self.remote_resolution_cache.get("resolved") or {}).items()
                if isinstance(v, dict)
            }
            return misses, resolved

    def set_remote_resolution_cache(
        self,
        misses: Set[Tuple[str, str]],
        resolved: Dict[str, Dict[str, Any]],
        force_save: bool = False,
    ) -> None:
        """外部参照解決の miss キー集合とリモート解決済みノードマップをチェックポイントに保存する。"""
        with self._lock:
            self.remote_resolution_cache = {
                "misses": sorted([list(x) for x in misses if isinstance(x, tuple) and len(x) == 2]),
                "resolved": {str(k): dict(v) for k, v in resolved.items() if isinstance(v, dict)},
            }
            if force_save:
                self.save(force=True)

    def mark_interrupted(self):
        """中断状態を明示的に保存する。"""
        with self._lock:
            self.status = "INTERRUPTED"
            self.save(force=True)
            logger.info(f"Checkpoint status set to INTERRUPTED ({len(self.nodes)} nodes saved).")

    def mark_completed(self):
        """完了状態を明示的に保存する。"""
        with self._lock:
            self.status = "COMPLETED"
            self.save(force=True)
            logger.info(f"Checkpoint status set to COMPLETED ({len(self.nodes)} nodes saved).")

    def remove_checkpoint(self):
        """完了後などにチェックポイントファイルをクリーンアップする。"""
        with self._lock:
            if os.path.exists(self.checkpoint_path):
                try:
                    os.remove(self.checkpoint_path)
                    logger.info(f"Removed completed checkpoint file: {self.checkpoint_path}")
                except Exception as e:
                    logger.warning(f"Could not remove checkpoint file: {e}")

