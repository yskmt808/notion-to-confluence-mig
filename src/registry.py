"""
複数回実行（分割移行）を跨ぐリンク・DBビュー連結および未解決参照の事後自動更新のための
双方向移行レジストリ管理モジュール (SPECIFICATION.md 7.2)。
"""

from __future__ import annotations

import atexit
import datetime
import errno
import gc
import json
import logging
import os
import re
import tempfile
import urllib.parse
from typing import Any, Dict, List, Optional, Set, Tuple

from src.atomic_io import atomic_write_text

logger = logging.getLogger(__name__)

_SPACE_KEY_URL_RE = re.compile(r"/spaces/([^/?#]+)")


def extract_space_key_from_url(url: Optional[str]) -> str:
    """Confluence URL (/spaces/<KEY>/...) からスペースキーを抽出して返す。"""
    if not url or not isinstance(url, str):
        return ""
    m = _SPACE_KEY_URL_RE.search(url)
    if not m:
        return ""
    return urllib.parse.unquote(m.group(1)).strip()


class RegistryLockError(RuntimeError):
    """別のアクティブプロセスが同一レジストリファイルをロックしている場合に送出される例外。"""


def _is_pid_alive(pid: int) -> bool:
    """指定PIDのプロセスが現在生存しているかを判定する。"""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as e:
        if getattr(e, "errno", None) == errno.ESRCH:
            return False
        if getattr(e, "errno", None) == errno.EPERM:
            return True
        return True
    return True


class RegistryLock:
    """同一レジストリファイルへの複数プロセス同時書き込みを防止する排他ロックファイル管理。"""

    _HELD_LOCKS: Dict[str, "RegistryLock"] = {}

    def __init__(self, registry_path: str):
        self.registry_path = os.path.abspath(registry_path)
        self.lock_path = f"{self.registry_path}.lock"
        self._acquired = False

    @classmethod
    def release_all_held(cls) -> None:
        for lock_obj in list(cls._HELD_LOCKS.values()):
            try:
                lock_obj.release()
            except Exception:
                pass

    def acquire(self) -> None:
        if self._acquired:
            return
        if self.lock_path in RegistryLock._HELD_LOCKS:
            return
        parent = os.path.dirname(self.lock_path)
        if parent:
            os.makedirs(parent, exist_ok=True)

        payload = {
            "pid": os.getpid(),
            "started_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "registry_path": self.registry_path,
        }

        for _ in range(2):
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(payload, f, ensure_ascii=False)
                except Exception:
                    try:
                        os.remove(self.lock_path)
                    except Exception:
                        pass
                    raise
                self._acquired = True
                RegistryLock._HELD_LOCKS[self.lock_path] = self
                atexit.register(self.release)
                return
            except FileExistsError:
                holder_pid: Optional[int] = None
                holder_started = ""
                try:
                    with open(self.lock_path, "r", encoding="utf-8") as lf:
                        ldata = json.load(lf)
                    if isinstance(ldata, dict):
                        raw_pid = ldata.get("pid")
                        if raw_pid is not None:
                            holder_pid = int(raw_pid)
                        holder_started = str(ldata.get("started_at") or "")
                except Exception:
                    holder_pid = None

                if holder_pid is not None and not _is_pid_alive(holder_pid):
                    logger.warning(
                        f"Removing stale registry lock file [{self.lock_path}] from dead PID {holder_pid}."
                    )
                    try:
                        os.remove(self.lock_path)
                        continue
                    except Exception:
                        pass

                pid_desc = f"PID={holder_pid}" if holder_pid is not None else "PID=不明"
                time_desc = f", 開始時刻={holder_started}" if holder_started else ""
                raise RegistryLockError(
                    f"レジストリファイル [{self.registry_path}] は別のプロセス ({pid_desc}{time_desc}) によってロックされています "
                    f"(ロックファイル: {self.lock_path})。並列実行する場合はプロセスごとに別々の --registry ファイルを指定してください。"
                )

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        RegistryLock._HELD_LOCKS.pop(self.lock_path, None)
        try:
            if os.path.exists(self.lock_path):
                with open(self.lock_path, "r", encoding="utf-8") as lf:
                    ldata = json.load(lf)
                if isinstance(ldata, dict) and int(ldata.get("pid") or -1) == os.getpid():
                    os.remove(self.lock_path)
        except FileNotFoundError:
            pass
        except Exception:
            try:
                os.remove(self.lock_path)
            except Exception:
                pass

    def __enter__(self) -> "RegistryLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()


def normalize_notion_id(raw_id: Optional[str]) -> str:
    """Notion UUID をハイフンなし32桁小文字hexへ正規化する。"""
    if not raw_id:
        return ""
    return str(raw_id).replace("-", "").strip().lower()


def empty_registry() -> Dict[str, Any]:
    """空のレジストリデータ構造を返す。"""
    return {
        "version": 1,
        "updated_at": "",
        "nodes": {},
        "unresolved_references": [],
        "resolved_references": [],
    }


def _normalize_node_entry(nid: str, info: Dict[str, Any], default_space_key: str = "") -> Dict[str, Any]:
    norm_id = normalize_notion_id(info.get("notion_id") or nid)
    title = str(info.get("title") or "")
    raw_title = str(info.get("raw_title") or title)
    conf_id = str(info.get("confluence_id")) if info.get("confluence_id") is not None else ""
    url_val = str(info.get("url") or info.get("web_url") or "")
    resolved_space = (
        str(info.get("space_key") or "").strip()
        or extract_space_key_from_url(url_val)
        or extract_space_key_from_url(info.get("aggregated_detail_page_url"))
        or str(default_space_key or "").strip()
    )
    entry: Dict[str, Any] = {
        "notion_id": norm_id or str(nid),
        "raw_title": raw_title,
        "title": title,
        "confluence_id": conf_id,
        "space_key": resolved_space,
        "url": url_val,
        "node_type": str(info.get("node_type") or "page"),
    }
    if isinstance(info.get("views"), dict):
        entry["views"] = dict(info["views"])
    if isinstance(info.get("views_info"), list):
        entry["views_info"] = list(info["views_info"])
    if info.get("aggregated_page_title"):
        entry["aggregated_page_title"] = info["aggregated_page_title"]
    if info.get("aggregated_anchor"):
        entry["aggregated_anchor"] = info["aggregated_anchor"]
    for extra_k in (
        "wrapper_page_id",
        "aggregated_detail_page_id",
        "aggregated_detail_page_title",
        "aggregated_detail_page_url",
    ):
        if info.get(extra_k):
            entry[extra_k] = str(info[extra_k])
    return entry


def load_registry_file(path: str, default_space_key: str = "") -> Dict[str, Any]:
    """レジストリJSONまたは migration_result.json を読み込み、正規化済みレジストリ辞書を返す。"""
    reg = empty_registry()
    if not path or not os.path.exists(path):
        return reg

    was_gc = gc.isenabled()
    if was_gc:
        gc.disable()
    try:
        with open(path, "r", encoding="utf-8", buffering=1024 * 1024) as f:
            data = json.load(f)
    finally:
        if was_gc:
            gc.enable()

    if not isinstance(data, dict):
        return reg

    space_key = str(data.get("space_key") or default_space_key or "")
    raw_nodes = data.get("nodes")
    if not isinstance(raw_nodes, dict):
        raw_nodes = data.get("mapping") if isinstance(data.get("mapping"), dict) else data

    if isinstance(raw_nodes, dict):
        for nid, ninfo in raw_nodes.items():
            if not isinstance(ninfo, dict):
                continue
            if ninfo.get("confluence_id") is None and not ninfo.get("url"):
                continue
            entry = _normalize_node_entry(str(nid), ninfo, default_space_key=space_key)
            key = entry["notion_id"] or str(nid)
            reg["nodes"][key] = entry

    if isinstance(data.get("unresolved_references"), list):
        reg["unresolved_references"] = [
            dict(item) for item in data["unresolved_references"] if isinstance(item, dict)
        ]
    if isinstance(data.get("resolved_references"), list):
        reg["resolved_references"] = [
            dict(item) for item in data["resolved_references"] if isinstance(item, dict)
        ]
    if data.get("updated_at"):
        reg["updated_at"] = str(data["updated_at"])
    return reg


def load_external_registry_maps(
    paths: List[str], default_space_key: str = ""
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """複数のレジストリ/結果ファイルを読み込み、(external_migration_map, unresolved_references) を返す。"""
    ext_map: Dict[str, Dict[str, Any]] = {}
    unresolved: List[Dict[str, Any]] = []
    seen_ref_ids = set()

    for p in paths:
        if not p:
            continue
        if not os.path.exists(p):
            logger.warning(f"Registry / link-registry file not found: {p}")
            continue
        try:
            reg = load_registry_file(p, default_space_key=default_space_key)
            for nid, entry in reg["nodes"].items():
                norm_id = normalize_notion_id(nid)
                ext_map[nid] = entry
                if norm_id and norm_id != nid:
                    ext_map[norm_id] = entry
            for ref in reg["unresolved_references"]:
                ref_id = ref.get("id") or ref.get("marker_id")
                if ref_id and ref_id in seen_ref_ids:
                    continue
                if ref_id:
                    seen_ref_ids.add(ref_id)
                unresolved.append(ref)
        except Exception as e:
            logger.warning(f"Failed to load registry file {p}: {e}")

    return ext_map, unresolved


def save_registry_file(path: str, registry_data: Dict[str, Any]) -> None:
    """レジストリJSONを親ディレクトリ作成・アトミック書き込みで保存する。"""
    if not path:
        return
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)

    payload = {
        "version": 1,
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "nodes": registry_data.get("nodes", {}),
        "unresolved_references": registry_data.get("unresolved_references", []),
        "resolved_references": registry_data.get("resolved_references", []),
    }

    was_gc = gc.isenabled()
    if was_gc:
        gc.disable()
    try:
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    finally:
        if was_gc:
            gc.enable()

    atomic_write_text(
        path,
        serialized,
        prefix=".registry_",
        suffix=".tmp",
        encoding="utf-8",
        chmod_mode=0o600,
    )


def merge_nodes_into_registry(
    registry_data: Dict[str, Any],
    migration_map: Dict[str, Dict[str, Any]],
    space_key: str = "",
    raw_titles_by_id: Optional[Dict[str, str]] = None,
    external_updates: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """今回の移行結果および外部DBビュー更新をレジストリの nodes へマージする。"""
    nodes = registry_data.setdefault("nodes", {})
    raw_map = raw_titles_by_id or {}

    def _merge_one(nid: str, info: Dict[str, Any]) -> None:
        if not isinstance(info, dict) or not info.get("confluence_id"):
            return
        norm_id = normalize_notion_id(nid)
        key = norm_id or str(nid)
        raw_t = info.get("raw_title") or raw_map.get(nid) or raw_map.get(norm_id) or info.get("title") or ""
        merged = dict(info)
        merged["raw_title"] = raw_t
        if not merged.get("space_key"):
            inferred_sk = extract_space_key_from_url(
                merged.get("url") or merged.get("web_url") or merged.get("aggregated_detail_page_url")
            )
            if inferred_sk:
                merged["space_key"] = inferred_sk
            elif space_key:
                merged["space_key"] = space_key
        nodes[key] = _normalize_node_entry(key, merged, default_space_key=space_key)

    if external_updates:
        for nid, info in external_updates.items():
            _merge_one(nid, info)
    for nid, info in migration_map.items():
        _merge_one(nid, info)

    return registry_data
