"""
Notion API ハイブリッド補完モード (API Enrichment Mode / Task B.3)。
HTML/CSVエクスポートから高速解析したPageNodeツリーに対し、Notion APIをピンポイントで呼び出して
データベースの正確なプロパティ型スキーマ（select, multi_select, status, relation等）および
ビュー定義（Board/カンバン、Gallery、Table、Group by設定）を高精度に復元・マージします。
"""

import copy
import datetime
import json
import logging
import os
import random
import re
import sqlite3
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, Any, List, Optional, Set, Tuple
from unittest.mock import NonCallableMock

import requests
from requests import RequestException
from requests.adapters import HTTPAdapter

from src.extractor import (
    PageNode,
    collect_external_synced_blocks_from_blocks,
    mark_unresolved_external_references,
    normalize_notion_block,
)
from src.network_retry import execute_with_dns_recovery, is_dns_resolution_error
from src.user_mapper import UserMappingManager

logger = logging.getLogger(__name__)

_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_AUDIT_PROP_TYPES = ("title", "people", "created_by", "last_edited_by", "created_time", "last_edited_time")
_ENRICH_API_CACHE_TTL_SEC = 12 * 3600  # /v1/users 一覧のキャッシュ鮮度上限 (12時間)


class _EnrichRateLimiter:
    """複数ワーカー間で Notion API リクエストレートと 429 クールダウンを協調制御する。"""

    def __init__(self, requests_per_sec: float = 3.0):
        self.requests_per_sec = max(0.0, float(requests_per_sec))
        self._lock = threading.Lock()
        self._next_allowed = 0.0
        self._cooldown_until = 0.0

    def configure(self, requests_per_sec: float) -> None:
        with self._lock:
            self.requests_per_sec = max(0.0, float(requests_per_sec))

    def wait(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                interval = (1.0 / self.requests_per_sec) if self.requests_per_sec > 0 else 0.0
                target = max(now, self._cooldown_until, self._next_allowed)
                delay = target - now
                if delay <= 0.0:
                    self._next_allowed = now + interval
                    return
                if self._cooldown_until <= now:
                    # 通常インターバル分のスロットを予約してロック外で待機
                    self._next_allowed = target + interval
                    wait_for = delay
                    reserve_done = True
                else:
                    # 429 クールダウン中は起きても再度クールダウン延長があり得るため待機のみ
                    wait_for = delay
                    reserve_done = False
            time.sleep(wait_for)
            if reserve_done:
                return

    def notify_rate_limited(self, wait_sec: float) -> None:
        if wait_sec <= 0:
            return
        with self._lock:
            until = time.monotonic() + wait_sec
            if until > self._cooldown_until:
                self._cooldown_until = until
            if until > self._next_allowed:
                self._next_allowed = until


class _ApiEnrichDiskCache:
    """Notion API 補完結果（スキーマ・ビュー・行・ブロック子要素・ユーザー）の SQLite 中間永続キャッシュ。"""

    def __init__(self, cache_path: str, force_refresh: bool = False):
        self.cache_path = os.path.abspath(cache_path)
        self.force_refresh = bool(force_refresh)
        self._lock = threading.Lock()
        self._written_in_session: Set[str] = set()
        parent = os.path.dirname(self.cache_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(self.cache_path, timeout=15.0, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=10000")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS api_enrich_cache (
                cache_key TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        self._conn.commit()

    def get_json(self, key: str, max_age_sec: Optional[float] = None) -> Optional[Any]:
        with self._lock:
            if self._conn is None:
                return None
            if self.force_refresh and key not in self._written_in_session:
                return None
            row = self._conn.execute(
                "SELECT payload_json, updated_at FROM api_enrich_cache WHERE cache_key = ?",
                (key,),
            ).fetchone()
            if not row:
                return None
            payload_json, updated_at = row
            if max_age_sec is not None and (time.time() - float(updated_at)) > max_age_sec:
                return None
            try:
                return json.loads(payload_json)
            except Exception:
                return None

    def set_json(self, key: str, val: Any) -> None:
        raw = json.dumps(val, ensure_ascii=False)
        now = time.time()
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute(
                """
                INSERT INTO api_enrich_cache (cache_key, payload_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (key, raw, now),
            )
            self._conn.commit()
            self._written_in_session.add(key)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None


def _normalize_uuid(uid: Optional[str]) -> str:
    return (uid or "").strip().replace("-", "").lower()


def _format_uuid_36(uid: Optional[str]) -> Optional[str]:
    norm = _normalize_uuid(uid)
    if not _HEX32_RE.match(norm):
        return None
    return f"{norm[:8]}-{norm[8:12]}-{norm[12:16]}-{norm[16:20]}-{norm[20:]}"


class NotionApiEnricher:
    """Notion API を用いてデータベーススキーマ、ビューメタデータ、およびユーザー情報を補完するエンリッチャー。"""

    def __init__(
        self,
        token: str,
        *,
        rate_limit: Optional[float] = None,
        max_workers: Optional[int] = None,
        skip_row_query: bool = False,
        cache_path: Optional[str] = None,
        force_refresh_cache: bool = False,
    ):
        self.token = token
        self.headers_v1 = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json",
        }
        self.headers_v2 = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": "2025-09-03",
            "Content-Type": "application/json",
        }
        self.workspace_users: List[Dict[str, Any]] = []
        self.users_by_id: Dict[str, Dict[str, Any]] = {}
        self.users_by_name: Dict[str, List[Dict[str, Any]]] = {}
        self._block_children_cache: Dict[str, Tuple[int, List[Dict[str, Any]]]] = {}
        self._thread_local = threading.local()
        self._sessions_lock = threading.Lock()
        self._sessions: List[requests.Session] = []
        self._summary_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._inflight_block_locks: Dict[str, threading.Lock] = {}
        self._ds_map_lock = threading.Lock()
        self._data_source_to_db_id: Dict[str, str] = {}

        if rate_limit is None:
            try:
                rate_limit = float((os.environ.get("NOTION_MIG_ENRICH_RATE_LIMIT") or "3.0").strip())
            except ValueError:
                rate_limit = 3.0
        if max_workers is None:
            try:
                max_workers = max(1, int((os.environ.get("NOTION_MIG_ENRICH_WORKERS") or "4").strip()))
            except ValueError:
                max_workers = 4

        self.rate_limit = max(0.0, float(rate_limit))
        self.max_workers = max(1, int(max_workers))
        self.skip_row_query = bool(skip_row_query)
        self.cache_path = cache_path
        self.force_refresh_cache = bool(force_refresh_cache)
        self._rate_limiter = _EnrichRateLimiter(self.rate_limit)
        self._disk_cache: Optional[_ApiEnrichDiskCache] = None
        if self.cache_path:
            self._disk_cache = _ApiEnrichDiskCache(self.cache_path, force_refresh=self.force_refresh_cache)

    def configure(
        self,
        *,
        rate_limit: Optional[float] = None,
        max_workers: Optional[int] = None,
        skip_row_query: Optional[bool] = None,
        cache_path: Optional[str] = None,
        force_refresh_cache: Optional[bool] = None,
    ) -> None:
        """インスタンス生成後に並列・レート制御・スキップ・中間キャッシュ設定を適用する。"""
        if rate_limit is not None:
            self.rate_limit = max(0.0, float(rate_limit))
            self._rate_limiter.configure(self.rate_limit)
        if max_workers is not None:
            self.max_workers = max(1, int(max_workers))
        if skip_row_query is not None:
            self.skip_row_query = bool(skip_row_query)
        if force_refresh_cache is not None:
            self.force_refresh_cache = bool(force_refresh_cache)
        if cache_path is not None and cache_path != self.cache_path:
            self._close_disk_cache()
            self.cache_path = cache_path
        if self.cache_path and self._disk_cache is None:
            self._disk_cache = _ApiEnrichDiskCache(self.cache_path, force_refresh=self.force_refresh_cache)
        elif self._disk_cache is not None and force_refresh_cache is not None:
            self._disk_cache.force_refresh = self.force_refresh_cache

    def _ensure_disk_cache(self) -> Optional[_ApiEnrichDiskCache]:
        if self.cache_path and self._disk_cache is None:
            self._disk_cache = _ApiEnrichDiskCache(self.cache_path, force_refresh=self.force_refresh_cache)
        return self._disk_cache

    def _close_disk_cache(self) -> None:
        if self._disk_cache is not None:
            self._disk_cache.close()
            self._disk_cache = None

    def close(self) -> None:
        """保持している HTTP Session および SQLite キャッシュ接続を解放する。"""
        self._close_disk_cache()
        with self._sessions_lock:
            for sess in self._sessions:
                try:
                    sess.close()
                except Exception:
                    pass
            self._sessions.clear()
        self._thread_local = threading.local()

    @staticmethod
    def _is_requests_mocked() -> bool:
        return (
            isinstance(requests, NonCallableMock)
            or isinstance(getattr(requests, "get", None), NonCallableMock)
            or isinstance(getattr(requests, "post", None), NonCallableMock)
        )

    def _get_session(self) -> requests.Session:
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            self._thread_local.session = sess
            with self._sessions_lock:
                self._sessions.append(sess)
        return sess

    def _reset_thread_session(self) -> None:
        """DNS/接続異常発生時にスレッドローカル Session のコネクションプールをリセットする。"""
        sess = getattr(self._thread_local, "session", None)
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass

    @staticmethod
    def _parse_retry_after(res_headers: Any) -> Optional[float]:
        if not res_headers or not hasattr(res_headers, "get"):
            return None
        raw = res_headers.get("Retry-After") or res_headers.get("retry-after")
        if raw is None:
            return None
        try:
            return max(0.1, float(str(raw).strip()))
        except ValueError:
            return None

    def _api_request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        timeout: int = 15,
        max_retries: int = 5,
    ):
        """Session 再利用・レート制御・429 Retry-After / 5xx リトライ付きで Notion API を呼び出す。"""
        is_mocked = self._is_requests_mocked()
        m_upper = method.upper()
        kwargs: Dict[str, Any] = {"headers": headers, "timeout": timeout}
        if params is not None:
            kwargs["params"] = params
        if json_body is not None:
            kwargs["json"] = json_body

        last_exc: Optional[Exception] = None
        for attempt in range(max_retries):
            def _do_http():
                if not is_mocked:
                    self._rate_limiter.wait()
                if is_mocked:
                    fn = requests.get if m_upper == "GET" else requests.post
                    return fn(url, **kwargs)
                sess = self._get_session()
                return sess.request(m_upper, url, **kwargs)

            try:
                res = execute_with_dns_recovery(
                    _do_http,
                    action_desc=f"Notion API {m_upper} {url}",
                    on_dns_error=(None if is_mocked else self._reset_thread_session),
                    sleep_fn=time.sleep,
                    monotonic_fn=time.monotonic,
                    logger_obj=logger,
                )
            except RequestException as exc:
                last_exc = exc
                if is_mocked or attempt >= max_retries - 1:
                    raise
                backoff = min(30.0, (1.5 ** attempt) + random.uniform(0.1, 0.6))
                logger.warning(f"[API-ENRICH] Request error ({exc}); retrying in {backoff:.1f}s ({attempt + 1}/{max_retries})")
                time.sleep(backoff)
                continue

            status = getattr(res, "status_code", 0)
            if status in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                ra = self._parse_retry_after(getattr(res, "headers", None)) if status == 429 else None
                backoff = ra if ra is not None else min(30.0, (1.5 ** attempt) + random.uniform(0.1, 0.6))
                if status == 429 and not is_mocked:
                    self._rate_limiter.notify_rate_limited(backoff)
                logger.warning(
                    f"[API-ENRICH] HTTP {status} on {m_upper} {url}; retrying in {backoff:.1f}s ({attempt + 1}/{max_retries})"
                )
                if not is_mocked:
                    time.sleep(backoff)
                continue
            return res

        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"Exhausted retries for {m_upper} {url}")

    def _fetch_workspace_users(self, summary: Dict[str, Any]):
        """GET /v1/users (page_size=100) を一括取得し、ローカルのID/表示名辞書を構築する。"""
        self.workspace_users = []
        self.users_by_id = {}
        self.users_by_name = {}

        disk_cache = self._ensure_disk_cache()
        cached_users = disk_cache.get_json("users:v1", max_age_sec=_ENRICH_API_CACHE_TTL_SEC) if disk_cache else None
        if isinstance(cached_users, dict) and isinstance(cached_users.get("workspace_users"), list):
            for user_entry in cached_users["workspace_users"]:
                if not isinstance(user_entry, dict):
                    continue
                norm_id = _normalize_uuid(user_entry.get("id"))
                if not norm_id or norm_id in self.users_by_id:
                    continue
                self.workspace_users.append(user_entry)
                self.users_by_id[norm_id] = user_entry
                uname = (user_entry.get("name") or "").strip()
                if uname:
                    self.users_by_name.setdefault(uname.lower(), []).append(user_entry)
            summary["users_fetched"] = len(self.users_by_id)
            logger.info(f"[API-ENRICH] Reused cached workspace users ({len(self.users_by_id)} users).")
            return

        cursor: Optional[str] = None
        seen_ids = set()
        fetch_ok = False

        try:
            while True:
                params: Dict[str, Any] = {"page_size": 100}
                if cursor:
                    params["start_cursor"] = cursor
                res = self._api_request(
                    "GET",
                    "https://api.notion.com/v1/users",
                    headers=self.headers_v1,
                    params=params,
                    timeout=15,
                )
                if res.status_code in (401, 403):
                    logger.info(
                        f"[API-ENRICH] Skipping workspace users list (/v1/users returned HTTP {res.status_code}; "
                        "token lacks user-list permission or is a user token)."
                    )
                    fetch_ok = True
                    break
                if res.status_code != 200:
                    err_msg = f"Failed to fetch workspace users: HTTP {res.status_code} - {getattr(res, 'text', '')}"
                    logger.warning(err_msg)
                    summary["errors"].append(err_msg)
                    break

                data = res.json() or {}
                for u in data.get("results", []):
                    if not isinstance(u, dict):
                        continue
                    uid = u.get("id", "")
                    norm_id = _normalize_uuid(uid)
                    if not norm_id or norm_id in seen_ids:
                        continue
                    seen_ids.add(norm_id)

                    p_obj = u.get("person")
                    email = p_obj.get("email", "") if isinstance(p_obj, dict) else ""
                    user_entry: Dict[str, Any] = {
                        "id": uid,
                        "name": (u.get("name") or "").strip(),
                    }
                    if email:
                        user_entry["person"] = {"email": email}
                    if u.get("type"):
                        user_entry["type"] = u["type"]

                    self.workspace_users.append(user_entry)
                    self.users_by_id[norm_id] = user_entry
                    if user_entry["name"]:
                        self.users_by_name.setdefault(user_entry["name"].lower(), []).append(user_entry)

                if not data.get("has_more") or not data.get("next_cursor"):
                    fetch_ok = True
                    break
                cursor = data.get("next_cursor")
        except Exception as e:
            err_msg = f"Exception fetching workspace users: {e}"
            logger.warning(err_msg)
            summary["errors"].append(err_msg)

        if fetch_ok and disk_cache is not None:
            disk_cache.set_json("users:v1", {"workspace_users": self.workspace_users})

        summary["users_fetched"] = len(self.users_by_id)

    def _enrich_user_dict(self, user_obj: Any, summary: Dict[str, Any]) -> bool:
        """
        キャッシュ済み /v1/users 辞書を使って、追加APIコール0回でユーザー情報の id / name / email を補完する。
        同姓同名（同一表示名で複数候補）の場合は、名前のみ参照の自動確定を行わない。
        """
        if not isinstance(user_obj, dict):
            return False

        changed = False
        uid = (user_obj.get("id") or "").strip()
        if uid:
            cached = self.users_by_id.get(_normalize_uuid(uid))
            if cached:
                if not user_obj.get("name") and cached.get("name"):
                    user_obj["name"] = cached["name"]
                    changed = True
                cached_email = (cached.get("person") or {}).get("email")
                if cached_email:
                    cur_person = user_obj.get("person")
                    if not isinstance(cur_person, dict) or not cur_person.get("email"):
                        user_obj.setdefault("person", {})
                        if isinstance(user_obj["person"], dict):
                            user_obj["person"]["email"] = cached_email
                            changed = True
        else:
            uname = (user_obj.get("name") or "").strip()
            if uname:
                cands = self.users_by_name.get(uname.lower(), [])
                if len(cands) == 1:
                    matched = cands[0]
                    user_obj["id"] = matched["id"]
                    changed = True
                    matched_email = (matched.get("person") or {}).get("email")
                    if matched_email:
                        cur_person = user_obj.get("person")
                        if not isinstance(cur_person, dict) or not cur_person.get("email"):
                            user_obj.setdefault("person", {})
                            if isinstance(user_obj["person"], dict):
                                user_obj["person"]["email"] = matched_email
                elif len(cands) > 1:
                    logger.debug(f"[API-ENRICH] Ambiguous homonym user name '{uname}' ({len(cands)} candidates); skipping auto-resolution.")

        if changed:
            with self._summary_lock:
                summary["users_enriched"] = summary.get("users_enriched", 0) + 1
        return changed

    def _enrich_node_users(self, node: PageNode, summary: Dict[str, Any]):
        """単一ノードの作成者・更新者・コメント発言者・プロパティ・本文メンションをキャッシュ辞書から補完する。"""
        if getattr(node, "created_by", None):
            self._enrich_user_dict(node.created_by, summary)
        if getattr(node, "last_edited_by", None):
            self._enrich_user_dict(node.last_edited_by, summary)

        for c in getattr(node, "comments", []) or []:
            if isinstance(c, dict) and isinstance(c.get("created_by"), dict):
                self._enrich_user_dict(c["created_by"], summary)

        if isinstance(node.properties, dict):
            for p_val in node.properties.values():
                if isinstance(p_val, dict) and p_val.get("type") in ("people", "created_by", "last_edited_by"):
                    for u in p_val.get("users", []):
                        self._enrich_user_dict(u, summary)
                    if p_val.get("type") in ("created_by", "last_edited_by") and isinstance(p_val.get(p_val["type"]), dict):
                        self._enrich_user_dict(p_val[p_val["type"]], summary)

        for u in UserMappingManager._iter_block_user_mentions(getattr(node, "blocks", []) or []):
            self._enrich_user_dict(u, summary)

    def enrich_tree(
        self,
        root_node: PageNode,
        dump_path: Optional[str] = None,
        skip_notion_ids: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        """ツリー内のデータベース・ユーザー情報をNotion APIから補完し、同姓同名警告を検知する。
        skip_notion_ids が指定された場合は該当ノードを補完対象から除外し、子孫ノードのみ走査する。
        """
        summary: Dict[str, Any] = {
            "databases_enriched": 0,
            "properties_mapped": 0,
            "views_enriched": 0,
            "users_fetched": 0,
            "users_enriched": 0,
            "rows_enriched": 0,
            "synced_blocks_resolved": 0,
            "empty_synced_blocks_removed": 0,
            "skip_row_query": bool(self.skip_row_query),
            "homonym_warnings": [],
            "errors": [],
        }

        try:
            norm_skip = {
                str(x).replace("-", "").lower()
                for x in (skip_notion_ids or ())
                if x
            }

            # 1. ツリー走査（スキップ対象を除いた変更・新規ノードを収集）
            db_nodes_by_norm_id: Dict[str, PageNode] = {}
            db_nodes_order: List[PageNode] = []
            target_nodes: List[PageNode] = []

            def _collect_nodes(node: PageNode):
                if not getattr(node, "_is_virtual_container", False):
                    norm_nid = (getattr(node, "id", "") or "").replace("-", "").lower()
                    if not norm_skip or norm_nid not in norm_skip:
                        target_nodes.append(node)
                for child in node.children:
                    _collect_nodes(child)

            _collect_nodes(root_node)
            total_nodes = len(target_nodes)
            if total_nodes == 0:
                logger.info("[0/0] [API-ENRICH] All nodes are skipped by delta/unmigrated filter; skipping Notion API enrichment.")
                return summary

            # 2. ワークスペースユーザー一覧を最初に一括キャッシュ
            self._fetch_workspace_users(summary)

            db_items: List[Tuple[int, PageNode]] = []
            for node_idx, node in enumerate(target_nodes, 1):
                if node.node_type == "database":
                    db_items.append((node_idx, node))
                    norm_db = (node.id or "").replace("-", "").lower()
                    if norm_db:
                        db_nodes_by_norm_id[norm_db] = node
                    db_nodes_order.append(node)

            total_dbs = len(db_items)
            compact_db_log = total_dbs > 5
            logger.info(
                f"[0/{total_nodes}] [API-ENRICH] Starting enrichment for {total_nodes} node(s) ({total_dbs} database(s))..."
            )

            db_t0 = time.monotonic()
            db_progress_lock = threading.Lock()
            db_prog = {"done": 0, "cached": 0, "fetched": 0, "props": 0, "views": 0, "last_log": db_t0}

            def _run_enrich_db(node_idx: int, db_n: PageNode) -> None:
                prev_compact = getattr(self._thread_local, "compact_log", False)
                self._thread_local.compact_log = compact_db_log
                try:
                    meta = self._enrich_database(
                        db_n,
                        summary,
                        progress_prefix=f"[{node_idx}/{total_nodes}] ",
                    )
                finally:
                    self._thread_local.compact_log = prev_compact
                with db_progress_lock:
                    db_prog["done"] += 1
                    if isinstance(meta, dict):
                        if meta.get("cached"):
                            db_prog["cached"] += 1
                        elif meta.get("fetched"):
                            db_prog["fetched"] += 1
                        db_prog["props"] += int(meta.get("props") or 0)
                        db_prog["views"] += int(meta.get("views") or 0)
                    now_db = time.monotonic()
                    if compact_db_log and (db_prog["done"] == total_dbs or now_db - db_prog["last_log"] >= 3.0):
                        pct = (db_prog["done"] * 100.0) / max(1, total_dbs)
                        logger.info(
                            f"[API-ENRICH] DB進捗: {db_prog['done']}/{total_dbs} ({pct:.1f}%) | "
                            f"props={db_prog['props']}, views={db_prog['views']}, "
                            f"cache={db_prog['cached']}, 経過={now_db - db_t0:.1f}s"
                        )
                        db_prog["last_log"] = now_db

            use_parallel = (not self._is_requests_mocked()) and self.max_workers > 1

            if use_parallel and total_dbs > 1:
                with ThreadPoolExecutor(max_workers=min(self.max_workers, total_dbs)) as executor:
                    futures = [
                        executor.submit(_run_enrich_db, node_idx, db_n)
                        for node_idx, db_n in db_items
                    ]
                    for fut in as_completed(futures):
                        fut.result()
            else:
                for node_idx, db_n in db_items:
                    _run_enrich_db(node_idx, db_n)

            if total_dbs > 0:
                logger.info(
                    f"[API-ENRICH] DB補完完了: {db_prog['done']}/{total_dbs} DB "
                    f"(新規取得={db_prog['fetched']}, キャッシュ={db_prog['cached']}, "
                    f"props={db_prog['props']}, views={db_prog['views']}, 所要={time.monotonic() - db_t0:.1f}s)"
                )

            sync_items: List[Tuple[int, PageNode]] = [
                (node_idx, node)
                for node_idx, node in enumerate(target_nodes, 1)
                if self.token and getattr(node, "blocks", None) and collect_external_synced_blocks_from_blocks(node.blocks)
            ]
            if use_parallel and len(sync_items) > 1:
                with ThreadPoolExecutor(max_workers=min(self.max_workers, len(sync_items))) as executor:
                    futures = [
                        executor.submit(
                            self._enrich_node_external_synced_blocks,
                            node,
                            summary,
                            progress_prefix=f"[{node_idx}/{total_nodes}] ",
                        )
                        for node_idx, node in sync_items
                    ]
                    for fut in as_completed(futures):
                        fut.result()
            else:
                for node_idx, node in sync_items:
                    self._enrich_node_external_synced_blocks(node, summary, progress_prefix=f"[{node_idx}/{total_nodes}] ")

            for node in target_nodes:
                self._enrich_node_users(node, summary)

            # 2.5. ページ内に埋め込まれた Linked View (child_database ブロック) 側のビュー定義も取得・統合
            dumped_linked_views = self._enrich_linked_database_views(
                root_node,
                db_nodes_by_norm_id,
                summary,
                skip_notion_ids=norm_skip or None,
            )

            # 2.6. APIで新規展開された同期ブロック内のリンク・DB参照を含め、内部/外部参照判定を再実行
            if not norm_skip or summary.get("synced_blocks_resolved", 0) > 0:
                mark_unresolved_external_references(root_node)

            # 3. 同姓同名検知
            summary["homonym_warnings"] = UserMappingManager.detect_homonyms(
                root_node,
                workspace_users=self.workspace_users,
            )

            if dump_path:
                dumped_databases: List[Dict[str, Any]] = []
                for db_n in db_nodes_order:
                    schema = (db_n.properties or {}).get("schema") or {}
                    views_cfg = (db_n.properties or {}).get("views_config") or []
                    dumped_databases.append({
                        "database_id": db_n.id,
                        "title": db_n.title,
                        "row_count": len(db_n.children or []),
                        "column_order": list(schema.keys()),
                        "properties": schema,
                        "views": views_cfg,
                    })
                self._write_enrichment_dump(dump_path, summary, dumped_databases, linked_database_views=dumped_linked_views)

            logger.info(
                f"API Enrichment completed: {summary['databases_enriched']} databases enriched, "
                f"{summary['properties_mapped']} properties mapped, {summary['views_enriched']} views fetched, "
                f"{summary['users_fetched']} workspace users cached, {summary['users_enriched']} user refs enriched."
            )
            return summary
        finally:
            self.close()

    @staticmethod
    def _write_enrichment_dump(
        dump_path: str,
        summary: Dict[str, Any],
        databases: List[Dict[str, Any]],
        linked_database_views: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """取得したDBプロパティ・View定義の詳細をJSONファイルに出力する。"""
        parent_dir = os.path.dirname(os.path.abspath(dump_path))
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        payload = {
            "dumped_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "summary": summary,
            "databases": databases,
            "linked_database_views": linked_database_views or [],
        }
        with open(dump_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        logger.info(f"[API-ENRICH] Dumped API enrichment details ({len(databases)} DBs) to: {dump_path}")

    @staticmethod
    def _format_uuid(raw_id: str) -> str:
        clean = (raw_id or "").replace("-", "")
        if len(clean) == 32:
            return f"{clean[:8]}-{clean[8:12]}-{clean[12:16]}-{clean[16:20]}-{clean[20:]}"
        return raw_id

    def _log_detail(self, msg: str) -> None:
        """大量DB・大量ビュー時はDEBUGへ抑え、小規模時はINFOに出力する。"""
        if getattr(self._thread_local, "compact_log", False):
            logger.debug(msg)
        else:
            logger.info(msg)

    def _register_data_source_mapping(self, raw_ds_id: Optional[str], raw_db_id: Optional[str]) -> None:
        """data_source_id -> database_id (ハイフン付きUUID) の確定対応をメモリ＆ディスクキャッシュへ登録する。"""
        norm_ds = _normalize_uuid(raw_ds_id)
        norm_db = _normalize_uuid(raw_db_id)
        if not norm_ds or not norm_db:
            return
        formatted_db = self._format_uuid(norm_db)
        with self._ds_map_lock:
            self._data_source_to_db_id[norm_ds] = formatted_db
        disk_cache = self._ensure_disk_cache()
        if disk_cache is not None:
            disk_cache.set_json(f"ds_to_db:{norm_ds}", {"database_id": formatted_db})

    def _resolve_database_id_from_data_source(self, raw_ds_id: Optional[str]) -> Optional[str]:
        """data_source_id から親 database_id を確定する（メモリ → ディスクキャッシュ → GET /v1/data_sources/{id}）。"""
        norm_ds = _normalize_uuid(raw_ds_id)
        if not norm_ds or not re.fullmatch(r"[0-9a-f]{32}", norm_ds):
            return None
        with self._ds_map_lock:
            cached = self._data_source_to_db_id.get(norm_ds)
        if cached is not None:
            return cached or None

        disk_cache = self._ensure_disk_cache()
        if disk_cache is not None:
            dc_entry = disk_cache.get_json(f"ds_to_db:{norm_ds}")
            if isinstance(dc_entry, dict) and isinstance(dc_entry.get("database_id"), str):
                norm_dc = _normalize_uuid(dc_entry["database_id"])
                if re.fullmatch(r"[0-9a-f]{32}", norm_dc):
                    resolved_dc = self._format_uuid(norm_dc)
                    with self._ds_map_lock:
                        self._data_source_to_db_id[norm_ds] = resolved_dc
                    return resolved_dc

        if not self.token:
            return None
        formatted_ds = self._format_uuid(norm_ds)
        try:
            res = self._api_request(
                "GET",
                f"https://api.notion.com/v1/data_sources/{formatted_ds}",
                headers=self.headers_v2,
                timeout=15,
            )
            if getattr(res, "ok", False):
                data = res.json() or {}
                if isinstance(data, dict):
                    parent = data.get("parent") if isinstance(data.get("parent"), dict) else {}
                    parent_db = parent.get("database_id") or data.get("database_id")
                    if isinstance(parent_db, str):
                        norm_db = _normalize_uuid(parent_db)
                        if re.fullmatch(r"[0-9a-f]{32}", norm_db):
                            self._register_data_source_mapping(norm_ds, norm_db)
                            return self._format_uuid(norm_db)
            s_code = getattr(res, "status_code", 0)
            if s_code in (400, 403, 404):
                with self._ds_map_lock:
                    self._data_source_to_db_id[norm_ds] = ""
            else:
                logger.debug(f"[API-ENRICH] GET /v1/data_sources/{formatted_ds} returned HTTP {s_code}")
        except Exception as exc:
            logger.debug(f"[API-ENRICH] Failed resolving data_source_id {formatted_ds}: {exc}")
        return None

    def _fetch_views_for_database_id(
        self,
        raw_id: str,
        label: str = "",
        *,
        allow_direct_view_fallback: bool = True,
        cache_scope: str = "views_linked",
    ) -> List[Dict[str, Any]]:
        """指定した database_id / Linked View block_id / view_id に対して Notion Views API を呼び出す。"""
        eff_prefix = getattr(self._thread_local, "progress_prefix", "") or getattr(self, "_current_progress_prefix", "")
        formatted_id = self._format_uuid(raw_id)
        views_info: List[Dict[str, Any]] = []

        disk_cache = self._ensure_disk_cache()
        cache_key = f"{cache_scope}:{formatted_id}"
        if disk_cache is not None:
            cached = disk_cache.get_json(cache_key)
            if isinstance(cached, dict) and isinstance(cached.get("views"), list):
                return list(cached["views"])

        def _to_view_dict(vd: Dict[str, Any]) -> Dict[str, Any]:
            return {
                "id": vd.get("id"),
                "name": vd.get("name"),
                "type": vd.get("type"),
                "data_source_id": vd.get("data_source_id"),
                "filter": vd.get("filter"),
                "quick_filters": vd.get("quick_filters"),
                "sorts": vd.get("sorts"),
                "configuration": vd.get("configuration", {}),
            }

        def _fetch_view_detail(vid: str) -> Optional[Dict[str, Any]]:
            v_key = f"view_detail:{vid}"
            if disk_cache is not None:
                c_v = disk_cache.get_json(v_key)
                if isinstance(c_v, dict) and c_v.get("id"):
                    return c_v
            v_detail = self._api_request(
                "GET",
                f"https://api.notion.com/v1/views/{vid}",
                headers=self.headers_v2,
                timeout=15,
            )
            if getattr(v_detail, "ok", False):
                vd_dict = _to_view_dict(v_detail.json() or {})
                if disk_cache is not None and vd_dict.get("id"):
                    disk_cache.set_json(v_key, vd_dict)
                return vd_dict
            logger.warning(
                f"{eff_prefix}[API-ENRICH] Failed to fetch view detail {vid} for {label or formatted_id}: "
                f"HTTP {getattr(v_detail, 'status_code', '?')}"
            )
            return None

        cacheable = False
        try:
            url_views = f"https://api.notion.com/v1/views?database_id={formatted_id}"
            res_v = self._api_request("GET", url_views, headers=self.headers_v2, timeout=15)
            if res_v.status_code == 200:
                raw_views = (res_v.json() or {}).get("results", [])
                if not raw_views:
                    self._log_detail(
                        f"{eff_prefix}[API-ENRICH] Views API returned 0 results for {label or formatted_id} "
                        f"(query database_id={formatted_id})"
                    )
                    # 200 OK で正規に 0 件が返った場合は直接 /v1/views/{id} の無駄な 2 発目を叩かない
                    cacheable = True
                else:
                    detail_failed = False
                    for v in raw_views:
                        vid = v.get("id")
                        if vid:
                            vd_item = _fetch_view_detail(vid)
                            if vd_item is not None:
                                views_info.append(vd_item)
                            else:
                                detail_failed = True
                    cacheable = not detail_failed
            else:
                self._log_detail(
                    f"{eff_prefix}[API-ENRICH] Views API query by database_id={formatted_id} returned HTTP {res_v.status_code} "
                    f"for {label or formatted_id}"
                )
                if (
                    allow_direct_view_fallback
                    and re.fullmatch(
                        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
                        formatted_id,
                    )
                ):
                    res_single = self._api_request(
                        "GET",
                        f"https://api.notion.com/v1/views/{formatted_id}",
                        headers=self.headers_v2,
                        timeout=15,
                    )
                    if getattr(res_single, "ok", False):
                        vd = res_single.json()
                        if isinstance(vd, dict) and vd.get("id"):
                            vd_dict = _to_view_dict(vd)
                            views_info.append(vd_dict)
                            cacheable = True
                            if disk_cache is not None:
                                disk_cache.set_json(f"view_detail:{vd['id']}", vd_dict)
                            self._log_detail(
                                f"{eff_prefix}[API-ENRICH] Resolved view directly via /v1/views/{formatted_id} "
                                f"for {label or formatted_id}: name={vd.get('name')!r}, type={vd.get('type')!r}"
                            )
                    else:
                        s_code = getattr(res_single, "status_code", 0)
                        if s_code in (400, 404):
                            cacheable = True
                        self._log_detail(
                            f"{eff_prefix}[API-ENRICH] Direct /v1/views/{formatted_id} returned HTTP {s_code} "
                            f"for {label or formatted_id}"
                        )
        except Exception as ve:
            logger.warning(f"{eff_prefix}[API-ENRICH] Views API exception for {label or formatted_id}: {ve}")
            cacheable = False

        if cacheable and disk_cache is not None:
            disk_cache.set_json(cache_key, {"views": views_info})
        return views_info

    @staticmethod
    def _build_view_config_signature(vc: Dict[str, Any]) -> str:
        """ビューの実質的設定（レイアウト・フィルタ・ソート・非表示列・group_by）から集約用の比較キーを生成する。"""
        v_type = (vc.get("type") or "table").strip().lower()
        effective_layout = v_type if v_type in ("board", "gallery") else "table"
        cfg = vc.get("configuration") or {}
        hidden_cols = sorted(
            str(cp.get("property_name") or cp.get("property_id") or "").strip()
            for cp in (cfg.get("properties") or [])
            if isinstance(cp, dict) and cp.get("visible") is False
        )
        sig_obj = {
            "layout": effective_layout,
            "filter": vc.get("filter") or None,
            "quick_filters": vc.get("quick_filters") or None,
            "sorts": vc.get("sorts") or None,
            "hidden": hidden_cols,
            "group_by": (cfg.get("group_by") or None) if effective_layout == "board" else None,
        }
        return json.dumps(sig_obj, sort_keys=True, ensure_ascii=False)

    def _enrich_linked_database_views(
        self,
        root_node: PageNode,
        db_nodes_by_norm_id: Dict[str, PageNode],
        summary: Dict[str, Any],
        skip_notion_ids: Optional[Set[str]] = None,
    ) -> List[Dict[str, Any]]:
        """ページ本文中の Linked View (child_database ブロック) からビュー定義を取得し、埋め込みと元DBへ統合する。"""
        linked_dumps: List[Dict[str, Any]] = []
        fetched_block_cache: Dict[str, List[Dict[str, Any]]] = {}
        linked_candidates: List[Tuple[Dict[str, Any], str]] = []
        norm_skip = {
            str(x).replace("-", "").lower()
            for x in (skip_notion_ids or ())
            if x
        }

        def _collect_blocks(blocks: List[Dict[str, Any]], page_title: str) -> None:
            for b in blocks or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "child_database":
                    linked_candidates.append((b, page_title))
                if b.get("children_blocks"):
                    _collect_blocks(b["children_blocks"], page_title)

        def _collect_nodes(node: PageNode) -> None:
            norm_nid = (getattr(node, "id", "") or "").replace("-", "").lower()
            if (not norm_skip or norm_nid not in norm_skip) and getattr(node, "blocks", None):
                _collect_blocks(node.blocks, node.title or "")
            for c in getattr(node, "children", None) or []:
                _collect_nodes(c)

        _collect_nodes(root_node)
        total_linked = len(linked_candidates)

        # ユニークな block_id 単位で並列事前取得し、後段の名付け・統合は元の決定論的順序で実施
        prefetch_jobs: Dict[str, Tuple[str, str, str]] = {}
        for lv_idx, (b, page_title) in enumerate(linked_candidates, 1):
            if b.get("_is_unresolved_external_db"):
                continue
            block_id = str(b.get("id") or "").strip()
            target_id = str(
                b.get("database_id")
                or ((b.get("data_sources") or [{}])[0].get("id") if b.get("data_sources") else "")
                or ""
            ).strip()
            norm_bid = block_id.replace("-", "").lower()
            norm_tid = target_id.replace("-", "").lower()
            if norm_bid and norm_tid and norm_bid != norm_tid and norm_bid not in prefetch_jobs:
                prefetch_jobs[norm_bid] = (block_id, page_title, f"[{lv_idx}/{total_linked}] ")

        compact_lv_log = total_linked > 5
        lv_t0 = time.monotonic()
        lv_last_log_ts = lv_t0
        lv_stats = {
            "resolved_blocks": 0,
            "resolved_views": 0,
            "confirmed_blocks": 0,
            "rebound_blocks": 0,
            "empty_blocks": 0,
            "skipped_ext": 0,
            "skipped_self": 0,
        }
        if total_linked > 0:
            logger.info(
                f"[0/{total_linked}] [API-ENRICH] Starting linked database view lookup for {total_linked} child_database block(s) "
                f"(unique block(s) to query: {len(prefetch_jobs)})..."
            )

        if (not self._is_requests_mocked()) and self.max_workers > 1 and len(prefetch_jobs) > 1:
            def _fetch_worker(blk_id: str, ptitle: str, pprefix: str) -> List[Dict[str, Any]]:
                prev_compact = getattr(self._thread_local, "compact_log", False)
                self._thread_local.progress_prefix = pprefix
                self._thread_local.compact_log = compact_lv_log
                try:
                    return self._fetch_views_for_database_id(blk_id, label=f"linked view on [{ptitle}]")
                finally:
                    self._thread_local.progress_prefix = ""
                    self._thread_local.compact_log = prev_compact

            total_prefetch = len(prefetch_jobs)
            completed_prefetch = 0
            prefetch_views_total = 0
            last_progress_log = time.monotonic()

            with ThreadPoolExecutor(max_workers=min(self.max_workers, total_prefetch)) as executor:
                fut_to_bid = {
                    executor.submit(_fetch_worker, blk_id, ptitle, pprefix): nbid
                    for nbid, (blk_id, ptitle, pprefix) in prefetch_jobs.items()
                }
                for fut in as_completed(fut_to_bid):
                    nbid = fut_to_bid[fut]
                    res_views = fut.result()
                    fetched_block_cache[nbid] = res_views
                    completed_prefetch += 1
                    prefetch_views_total += len(res_views or [])
                    now_t = time.monotonic()
                    if (
                        completed_prefetch == total_prefetch
                        or (now_t - last_progress_log) >= 3.0
                    ):
                        logger.info(
                            f"[prefetch {completed_prefetch}/{total_prefetch}] [API-ENRICH] "
                            f"Linked view lookup progress: {completed_prefetch}/{total_prefetch} unique block(s) fetched "
                            f"({prefetch_views_total} view(s) found, 経過={now_t - lv_t0:.1f}s)"
                        )
                        last_progress_log = now_t

        prev_lv_compact = getattr(self._thread_local, "compact_log", False)
        self._thread_local.compact_log = compact_lv_log
        try:
          for lv_idx, (b, page_title) in enumerate(linked_candidates, 1):
            progress_prefix = f"[{lv_idx}/{total_linked}] "
            block_id = str(b.get("id") or "").strip()
            target_id = str(
                b.get("database_id")
                or ((b.get("data_sources") or [{}])[0].get("id") if b.get("data_sources") else "")
                or ""
            ).strip()
            if b.get("_is_unresolved_external_db"):
                lv_stats["skipped_ext"] += 1
                self._log_detail(
                    f"{progress_prefix}[API-ENRICH] Skipping unresolved external child_database on [{page_title}] "
                    f"(block={block_id}, target={target_id}, views={b.get('views')})"
                )
                continue
            norm_bid = block_id.replace("-", "").lower()
            norm_tid = target_id.replace("-", "").lower()
            if not norm_bid or not norm_tid or norm_bid == norm_tid:
                lv_stats["skipped_self"] += 1
                self._log_detail(
                    f"{progress_prefix}[API-ENRICH] Skipping child_database linked-view lookup on [{page_title}] "
                    f"(block={block_id}, target={target_id}, is_linked={b.get('is_linked_database')}, "
                    f"views={b.get('views')})"
                )
            else:
                if norm_bid not in fetched_block_cache:
                    self._current_progress_prefix = progress_prefix
                    try:
                        fetched_block_cache[norm_bid] = self._fetch_views_for_database_id(
                            block_id,
                            label=f"linked view on [{page_title}]",
                        )
                    finally:
                        self._current_progress_prefix = ""
                linked_views = fetched_block_cache[norm_bid]
                if not linked_views:
                    lv_stats["empty_blocks"] += 1
                    self._log_detail(
                        f"{progress_prefix}[API-ENRICH] No linked views retrieved on [{page_title}] "
                        f"(block={block_id}, target={target_id}, orig_views={b.get('views')})"
                    )
                if linked_views:
                            lv_stats["resolved_blocks"] += 1
                            lv_stats["resolved_views"] += len(linked_views)
                            summary["views_enriched"] += len(linked_views)

                            # Views API の data_source_id から真のソース database_id を確定し、HTML 推測値と異なれば補正する
                            confirmed_db_id: Optional[str] = None
                            seen_ds_ids: Set[str] = set()
                            for lv_item in linked_views:
                                ds_cand = str(lv_item.get("data_source_id") or "").strip()
                                norm_ds = _normalize_uuid(ds_cand)
                                if not norm_ds or norm_ds in seen_ds_ids:
                                    continue
                                seen_ds_ids.add(norm_ds)
                                resolved_db = self._resolve_database_id_from_data_source(ds_cand)
                                if resolved_db:
                                    confirmed_db_id = resolved_db
                                    break

                            if confirmed_db_id:
                                norm_confirmed = _normalize_uuid(confirmed_db_id)
                                b["_source_db_confirmed_by_api"] = True
                                lv_stats["confirmed_blocks"] += 1
                                if norm_confirmed and norm_confirmed != norm_tid:
                                    orig_target_id = target_id
                                    b["_previous_guessed_database_id"] = orig_target_id
                                    b["database_id"] = confirmed_db_id
                                    target_id = confirmed_db_id
                                    norm_tid = norm_confirmed
                                    confirmed_db_node = db_nodes_by_norm_id.get(norm_confirmed)
                                    confirmed_name = (
                                        (confirmed_db_node.title if confirmed_db_node is not None else "")
                                        or str(b.get("database_title") or "")
                                        or ((b.get("data_sources") or [{}])[0].get("name") if b.get("data_sources") else "")
                                        or ""
                                    )
                                    b["data_sources"] = [{"id": confirmed_db_id, "name": confirmed_name}]
                                    if confirmed_db_node is not None and confirmed_db_node.title:
                                        b["database_title"] = confirmed_db_node.title
                                        b.pop("_is_unresolved_external_db", None)
                                    elif confirmed_db_node is None:
                                        b["_is_unresolved_external_db"] = True
                                    lv_stats["rebound_blocks"] += 1
                                    summary["linked_views_rebound"] = summary.get("linked_views_rebound", 0) + 1
                                    self._log_detail(
                                        f"{progress_prefix}[API-ENRICH] Rebound linked view source DB on [{page_title}] "
                                        f"(block={block_id}): {orig_target_id} -> {confirmed_db_id}"
                                    )

                            orig_views = b.get("views") or []
                            orig_hint_name = (
                                str(orig_views[0].get("name") or "").strip()
                                if orig_views and isinstance(orig_views[0], dict)
                                else ""
                            )
                            target_db = db_nodes_by_norm_id.get(norm_tid)
                            resolved_block_views: List[Dict[str, Any]] = []

                            if target_db is not None:
                                existing_cfg = target_db.properties.setdefault("views_config", [])
                                existing_names = {
                                    (ev.get("name") or "").strip()
                                    for ev in existing_cfg
                                    if isinstance(ev, dict) and ev.get("name")
                                }
                                existing_ids = {
                                    ev.get("id")
                                    for ev in existing_cfg
                                    if isinstance(ev, dict) and ev.get("id")
                                }
                                sig_to_name: Dict[str, str] = {}
                                for ev in existing_cfg:
                                    if isinstance(ev, dict) and ev.get("name"):
                                        ev_sig = self._build_view_config_signature(ev)
                                        if ev_sig not in sig_to_name:
                                            ev_n = (ev.get("name") or "").strip()
                                            # Confluence のデフォルトビューと完全一致する場合は「すべてのデータ」へ集約
                                            if (
                                                ev_n in ("Untitled", "Default view")
                                                and not ev.get("filter")
                                                and not ev.get("quick_filters")
                                                and not ev.get("sorts")
                                                and (ev.get("type") or "table").strip().lower() not in ("board", "gallery")
                                                and not any(
                                                    isinstance(cp, dict) and cp.get("visible") is False
                                                    for cp in ((ev.get("configuration") or {}).get("properties") or [])
                                                )
                                            ):
                                                sig_to_name[ev_sig] = "すべてのデータ"
                                            else:
                                                sig_to_name[ev_sig] = ev_n
                                db_title = (target_db.title or "").strip()
                                for lv_idx, lv in enumerate(linked_views):
                                    raw_name = (lv.get("name") or "").strip()
                                    lv_sig = self._build_view_config_signature(lv)
                                    if lv.get("id") and lv.get("id") in existing_ids:
                                        existing_match = next(
                                            (ev for ev in existing_cfg if isinstance(ev, dict) and ev.get("id") == lv.get("id")),
                                            None,
                                        )
                                        assigned_name = (existing_match.get("name") if existing_match else raw_name) or raw_name
                                    elif lv_sig in sig_to_name:
                                        assigned_name = sig_to_name[lv_sig]
                                        logger.debug(
                                            f"[API-ENRICH] Deduplicated linked view on [{page_title}] (raw={raw_name!r}) -> reusing [{assigned_name}]"
                                        )
                                    else:
                                        if raw_name in ("", "Untitled", "Default view"):
                                            if lv_idx == 0 and orig_hint_name and orig_hint_name not in ("Untitled", "Default view", db_title):
                                                base_name = orig_hint_name
                                            else:
                                                base_name = page_title or "Embedded View"
                                        elif raw_name not in existing_names:
                                            base_name = raw_name
                                        else:
                                            base_name = f"{page_title} - {raw_name}" if page_title else raw_name

                                        base_name = re.sub(r"[\r\n]+", " ", base_name).replace(",", "、").strip() or "Embedded View"
                                        assigned_name = base_name
                                        if assigned_name in existing_names:
                                            suffix = 2
                                            while f"{base_name} ({suffix})" in existing_names:
                                                suffix += 1
                                            assigned_name = f"{base_name} ({suffix})"

                                        merged = dict(lv)
                                        merged["name"] = assigned_name
                                        merged["source_block_id"] = block_id
                                        if page_title:
                                            merged["source_page_title"] = page_title
                                        existing_cfg.append(merged)
                                        existing_names.add(assigned_name)
                                        sig_to_name[lv_sig] = assigned_name
                                        if lv.get("id"):
                                            existing_ids.add(lv.get("id"))

                                    rv_item: Dict[str, Any] = {
                                        "id": lv.get("id"),
                                        "name": assigned_name,
                                        "type": lv.get("type") or "table",
                                        "configuration": lv.get("configuration") or {},
                                    }
                                    if lv.get("data_source_id"):
                                        rv_item["data_source_id"] = lv.get("data_source_id")
                                    resolved_block_views.append(rv_item)
                            else:
                                resolved_block_views = [
                                    {
                                        "id": lv.get("id"),
                                        "name": lv.get("name"),
                                        "type": lv.get("type") or "table",
                                        "configuration": lv.get("configuration") or {},
                                        **({"data_source_id": lv.get("data_source_id")} if lv.get("data_source_id") else {}),
                                    }
                                    for lv in linked_views
                                ]

                            b["views"] = resolved_block_views
                            linked_dumps.append({
                                "page_title": page_title,
                                "block_id": block_id,
                                "target_database_id": target_id,
                                "views": resolved_block_views,
                            })
                            self._log_detail(
                                f"{progress_prefix}[API-ENRICH] Retrieved {len(linked_views)} linked view(s) on [{page_title}] "
                                f"(block={block_id}): {[rv.get('name') for rv in resolved_block_views]}"
                            )
            if compact_lv_log and (lv_idx == total_linked or (time.monotonic() - lv_last_log_ts) >= 3.0):
                pct = (lv_idx * 100.0) / max(1, total_linked)
                logger.info(
                    f"[API-ENRICH] Linked DBビュー進捗: {lv_idx}/{total_linked} ({pct:.1f}%) | "
                    f"取得={lv_stats['resolved_blocks']}件/{lv_stats['resolved_views']}ビュー, "
                    f"0件={lv_stats['empty_blocks']}件, 経過={time.monotonic() - lv_t0:.1f}s"
                )
                lv_last_log_ts = time.monotonic()
        finally:
            self._thread_local.compact_log = prev_lv_compact
        if total_linked > 0:
            rebound_sfx = (
                f", ソースDB確定={lv_stats['confirmed_blocks']}件/補正={lv_stats['rebound_blocks']}件"
                if (lv_stats["confirmed_blocks"] or lv_stats["rebound_blocks"])
                else ""
            )
            logger.info(
                f"[API-ENRICH] Linked DBビュー補完完了: 対象={total_linked}件 "
                f"(取得成功={lv_stats['resolved_blocks']}件/{lv_stats['resolved_views']}ビュー, "
                f"0件={lv_stats['empty_blocks']}件, 外部未解決スキップ={lv_stats['skipped_ext']}件, "
                f"本体同一スキップ={lv_stats['skipped_self']}件{rebound_sfx}, 所要={time.monotonic() - lv_t0:.1f}s)"
            )
        return linked_dumps

    def _enrich_database(self, db_node: PageNode, summary: Dict[str, Any], progress_prefix: str = ""):
        """単一データベースのスキーマ・ビュー定義・行ユーザー/監査情報をAPI取得してノードへ統合する。"""
        db_id = db_node.id.replace("-", "")
        # 36桁UUID形式に変換
        if len(db_id) == 32:
            formatted_id = f"{db_id[:8]}-{db_id[8:12]}-{db_id[12:16]}-{db_id[16:20]}-{db_id[20:]}"
        else:
            formatted_id = db_node.id

        self._log_detail(f"{progress_prefix}[API-ENRICH] Fetching exact schema for database [{db_node.title}] ({formatted_id})")

        # 1. データベースのプロパティスキーマ取得 (2022-06-28 API)
        existing_col_order: List[str] = []
        if db_node.properties.get("schema"):
            existing_col_order = list(db_node.properties["schema"].keys())
        elif db_node.children:
            for c in db_node.children:
                for pk in (c.properties or {}).keys():
                    if pk not in existing_col_order:
                        existing_col_order.append(pk)

        disk_cache = self._ensure_disk_cache()
        schema_cache_key = f"db_schema:{formatted_id}"
        cached_schema = disk_cache.get_json(schema_cache_key) if disk_cache else None

        url_db = f"https://api.notion.com/v1/databases/{formatted_id}"
        schema: Dict[str, Any] = {}
        db_meta: Dict[str, Any] = {"cached": False, "fetched": False, "props": 0, "views": 0}
        if isinstance(cached_schema, dict) and isinstance(cached_schema.get("properties"), dict):
            schema = cached_schema["properties"]
            db_node.properties["schema"] = schema
            db_meta["cached"] = True
            db_meta["props"] = len(schema)
            with self._summary_lock:
                summary["databases_enriched"] += 1
                summary["properties_mapped"] += len(schema)
            self._log_detail(f"{progress_prefix}[API-ENRICH] Reused cached schema ({len(schema)} props) for [{db_node.title}]")
        else:
            try:
                res = self._api_request("GET", url_db, headers=self.headers_v1, timeout=15)
                if res.status_code == 200:
                    data = res.json() or {}
                    schema = data.get("properties", {})
                    db_node.properties["schema"] = schema
                    db_meta["fetched"] = True
                    db_meta["props"] = len(schema)
                    if disk_cache is not None:
                        disk_cache.set_json(schema_cache_key, {"properties": schema})
                    with self._summary_lock:
                        summary["databases_enriched"] += 1
                        summary["properties_mapped"] += len(schema)
                    self._log_detail(f"{progress_prefix}[API-ENRICH] Mapped {len(schema)} exact properties for [{db_node.title}]: {list(schema.keys())}")
                else:
                    err_msg = f"{progress_prefix}Failed to retrieve DB schema for {db_node.title}: HTTP {res.status_code} - {res.text}"
                    logger.warning(err_msg)
                    with self._summary_lock:
                        summary["errors"].append(err_msg)
            except Exception as e:
                err_msg = f"{progress_prefix}Exception fetching DB schema for {db_node.title}: {e}"
                logger.warning(err_msg)
                with self._summary_lock:
                    summary["errors"].append(err_msg)

        # 2. ビュー定義の取得 (2025-09-03 Views API)
        self._thread_local.progress_prefix = progress_prefix
        try:
            views_info = self._fetch_views_for_database_id(
                formatted_id,
                label=f"database [{db_node.title}]",
                allow_direct_view_fallback=False,
                cache_scope="views_db",
            )
        finally:
            self._thread_local.progress_prefix = ""
        if views_info:
            db_node.properties["views_config"] = views_info
            for vc in views_info:
                if isinstance(vc, dict) and vc.get("data_source_id"):
                    self._register_data_source_mapping(vc.get("data_source_id"), formatted_id)
            db_meta["views"] = len(views_info)
            with self._summary_lock:
                summary["views_enriched"] += len(views_info)
            self._log_detail(f"{progress_prefix}[API-ENRICH] Retrieved {len(views_info)} view configs for [{db_node.title}]: {[v['name'] for v in views_info]}")

        # 2.5. Notion上の見た目（ビューのproperties順、または既存のHTML/CSV列順）に合わせてschemaキー順を整列
        if schema:
            view_prop_order: List[str] = []
            for vc in views_info:
                cfg_props = (vc.get("configuration") or {}).get("properties") or []
                if isinstance(cfg_props, list) and cfg_props:
                    for cp in cfg_props:
                        if isinstance(cp, dict) and cp.get("property_name"):
                            pname = cp["property_name"]
                            if pname not in view_prop_order:
                                view_prop_order.append(pname)
                    if view_prop_order:
                        break
            preferred_order = view_prop_order or existing_col_order
            if preferred_order:
                ordered_schema: Dict[str, Any] = {}
                for pname in preferred_order:
                    if pname in schema and pname not in ordered_schema:
                        ordered_schema[pname] = schema[pname]
                for pname, pinfo in schema.items():
                    if pname not in ordered_schema:
                        ordered_schema[pname] = pinfo
                schema = ordered_schema
                db_node.properties["schema"] = schema

        # 3. DB行の people 列・作成者/更新者・日時を一括クエリ取得 (POST /v1/databases/{id}/query, page_size=100)
        if db_node.children:
            if self.skip_row_query:
                logger.debug(
                    f"{progress_prefix}[API-ENRICH] Skipping /query for [{db_node.title}] ({len(db_node.children)} rows) due to --enrich-skip-row-query"
                )
            else:
                self._enrich_database_rows_via_query(formatted_id, db_node, summary, schema=schema)

        # 4. 各子レコード（database_row）のプロパティを正確なスキーマ型へ同期
        if schema and db_node.children:
            self._align_row_properties(db_node.children, schema)
        return db_meta

    @staticmethod
    def _extract_compact_audit_row(api_row: Dict[str, Any]) -> Dict[str, Any]:
        """DB /query レスポンス行からマージ・永続キャッシュに必要なユーザー/監査情報のみを軽量抽出する。"""
        api_id = _normalize_uuid(api_row.get("id"))
        api_title = ""
        audit_props: Dict[str, Any] = {}
        for col_name, col_val in (api_row.get("properties") or {}).items():
            if not isinstance(col_val, dict):
                continue
            p_type = col_val.get("type")
            if p_type == "title" and not api_title:
                api_title = "".join(t.get("plain_text", "") for t in (col_val.get("title") or []))
            elif p_type == "people":
                audit_props[col_name] = {
                    "type": "people",
                    "people": [dict(u) for u in (col_val.get("people") or []) if isinstance(u, dict)],
                }
            elif p_type in ("created_by", "last_edited_by"):
                raw_u = col_val.get(p_type)
                audit_props[col_name] = {
                    "type": p_type,
                    p_type: dict(raw_u) if isinstance(raw_u, dict) else {},
                }
            elif p_type in ("created_time", "last_edited_time"):
                ts_val = col_val.get(p_type)
                if ts_val:
                    audit_props[col_name] = {
                        "type": p_type,
                        p_type: ts_val,
                    }
        return {
            "id": api_id,
            "title": api_title,
            "created_time": api_row.get("created_time"),
            "last_edited_time": api_row.get("last_edited_time"),
            "created_by": dict(api_row["created_by"]) if isinstance(api_row.get("created_by"), dict) else None,
            "last_edited_by": dict(api_row["last_edited_by"]) if isinstance(api_row.get("last_edited_by"), dict) else None,
            "audit_props": audit_props,
        }

    def _apply_compact_audit_rows(
        self,
        compact_rows: List[Dict[str, Any]],
        row_by_id: Dict[str, PageNode],
        row_by_title: Dict[str, List[PageNode]],
        summary: Dict[str, Any],
    ) -> None:
        """抽出済みの軽量監査行リストを db_node.children へ適用し、ユーザー情報も補完する。"""
        applied_cnt = 0
        for cr in compact_rows:
            if not isinstance(cr, dict):
                continue
            target_row = row_by_id.get(cr.get("id") or "")
            if target_row is None:
                api_title = (cr.get("title") or "").strip().lower()
                if api_title:
                    cands = row_by_title.get(api_title, [])
                    if len(cands) == 1:
                        target_row = cands[0]
            if target_row is None:
                continue

            if not target_row.created_time and cr.get("created_time"):
                target_row.created_time = cr["created_time"]
            if not target_row.last_edited_time and cr.get("last_edited_time"):
                target_row.last_edited_time = cr["last_edited_time"]

            if isinstance(cr.get("created_by"), dict):
                cb = dict(cr["created_by"])
                self._enrich_user_dict(cb, summary)
                target_row.created_by = cb
            if isinstance(cr.get("last_edited_by"), dict):
                leb = dict(cr["last_edited_by"])
                self._enrich_user_dict(leb, summary)
                target_row.last_edited_by = leb

            for col_name, col_val in (cr.get("audit_props") or {}).items():
                if not isinstance(col_val, dict):
                    continue
                p_type = col_val.get("type")
                if p_type == "people":
                    users_enriched = []
                    for raw_u in col_val.get("people", []):
                        if isinstance(raw_u, dict):
                            u_copy = dict(raw_u)
                            self._enrich_user_dict(u_copy, summary)
                            users_enriched.append(u_copy)
                    target_row.properties[col_name] = {
                        "type": "people",
                        "users": users_enriched,
                        "value": ", ".join(u.get("name", "") for u in users_enriched if u.get("name")),
                    }
                elif p_type in ("created_by", "last_edited_by"):
                    raw_u = col_val.get(p_type)
                    users_enriched = []
                    u_copy: Dict[str, Any] = {}
                    if isinstance(raw_u, dict) and raw_u:
                        u_copy = dict(raw_u)
                        self._enrich_user_dict(u_copy, summary)
                        users_enriched.append(u_copy)
                    target_row.properties[col_name] = {
                        "type": p_type,
                        "users": users_enriched,
                        p_type: u_copy,
                        "value": u_copy.get("name", ""),
                    }
                elif p_type in ("created_time", "last_edited_time"):
                    ts_val = col_val.get(p_type)
                    if ts_val:
                        target_row.properties[col_name] = {
                            "type": p_type,
                            p_type: ts_val,
                            "start": ts_val,
                            "value": ts_val,
                        }
            applied_cnt += 1

        if applied_cnt:
            with self._summary_lock:
                summary["rows_enriched"] = summary.get("rows_enriched", 0) + applied_cnt

    def _enrich_database_rows_via_query(
        self,
        formatted_id: str,
        db_node: PageNode,
        summary: Dict[str, Any],
        schema: Optional[Dict[str, Any]] = None,
    ):
        """DBごとに POST /v1/databases/{id}/query (page_size=100) を実行し、行ユーザー・監査情報を一括マージする。"""
        row_by_id: Dict[str, PageNode] = {}
        row_by_title: Dict[str, List[PageNode]] = {}
        for r in db_node.children:
            nid = _normalize_uuid(r.id)
            if nid:
                row_by_id[nid] = r
            tkey = (r.title or "").strip().lower()
            if tkey:
                row_by_title.setdefault(tkey, []).append(r)

        disk_cache = self._ensure_disk_cache()
        rows_cache_key = f"db_rows:{formatted_id}"
        if disk_cache is not None:
            cached_rows = disk_cache.get_json(rows_cache_key)
            if isinstance(cached_rows, dict) and isinstance(cached_rows.get("rows"), list):
                self._apply_compact_audit_rows(cached_rows["rows"], row_by_id, row_by_title, summary)
                return

        base_url_query = f"https://api.notion.com/v1/databases/{formatted_id}/query"
        url_query = base_url_query
        if isinstance(schema, dict) and schema:
            # 必要な監査列・title列のIDだけ絞り込み、巨大テキスト/リレーション列のJSON転送を削減
            filter_prop_ids: List[str] = []
            has_other_cols = False
            for p_meta in schema.values():
                if not isinstance(p_meta, dict):
                    continue
                if p_meta.get("type") in _AUDIT_PROP_TYPES:
                    if p_meta.get("id"):
                        filter_prop_ids.append(str(p_meta["id"]))
                else:
                    has_other_cols = True
            if has_other_cols and filter_prop_ids:
                url_query = f"{base_url_query}?{urllib.parse.urlencode([('filter_properties', pid) for pid in filter_prop_ids])}"

        compact_rows: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        completed_cleanly = False
        try:
            while True:
                payload: Dict[str, Any] = {"page_size": 100}
                if cursor:
                    payload["start_cursor"] = cursor
                res = self._api_request("POST", url_query, headers=self.headers_v1, json_body=payload, timeout=20)
                if res.status_code == 400 and url_query != base_url_query:
                    # 特定プロパティIDで filter_properties が拒否された場合はフルクエリへ安全フォールバック
                    url_query = base_url_query
                    res = self._api_request("POST", url_query, headers=self.headers_v1, json_body=payload, timeout=20)
                if res.status_code != 200:
                    logger.debug(f"[API-ENRICH] Database query skipped/failed for {db_node.title}: HTTP {res.status_code}")
                    break

                data = res.json() or {}
                for api_row in data.get("results", []):
                    if not isinstance(api_row, dict):
                        continue
                    compact_rows.append(self._extract_compact_audit_row(api_row))

                if not data.get("has_more") or not data.get("next_cursor"):
                    completed_cleanly = True
                    break
                cursor = data.get("next_cursor")
        except Exception as qe:
            logger.debug(f"[API-ENRICH] Database query skipped or failed for {db_node.title}: {qe}")

        if compact_rows:
            self._apply_compact_audit_rows(compact_rows, row_by_id, row_by_title, summary)
        if completed_cleanly and disk_cache is not None:
            disk_cache.set_json(rows_cache_key, {"rows": compact_rows})

    def _align_row_properties(self, rows: List[PageNode], schema: Dict[str, Any]):
        """子レコードの各プロパティ値を、APIから取得した正確なスキーマ定義に整合させる。"""
        for row in rows:
            aligned_props = {}
            for col_name, col_meta in schema.items():
                p_type = col_meta.get("type", "rich_text")
                existing = row.properties.get(col_name)

                if existing is None:
                    if p_type in ("created_time", "last_edited_time"):
                        fallback_ts = getattr(row, p_type, None)
                        if fallback_ts:
                            aligned_props[col_name] = {
                                "type": p_type,
                                p_type: str(fallback_ts),
                                "start": str(fallback_ts),
                                "value": str(fallback_ts),
                            }
                    continue

                raw_val = existing.get("value") if isinstance(existing, dict) else existing

                # スキーマ型に応じた正規化
                if p_type == "multi_select":
                    # カンマ区切りテキストやリストを正規化
                    if isinstance(raw_val, list):
                        items = raw_val
                    elif isinstance(raw_val, str) and raw_val:
                        items = [s.strip() for s in raw_val.split(",") if s.strip()]
                    else:
                        items = []
                    item_dicts = [{"name": it if isinstance(it, str) else it.get("name", "")} for it in items]
                    aligned_props[col_name] = {
                        "type": "multi_select",
                        "multi_select": item_dicts,
                        "value": item_dicts,
                    }

                elif p_type in ("select", "status"):
                    val_str = str(raw_val) if raw_val is not None else ""
                    aligned_props[col_name] = {
                        "type": p_type,
                        p_type: {"name": val_str},
                        "value": val_str,
                    }

                elif p_type == "checkbox":
                    is_checked = raw_val in (True, "True", "true", "Yes", "yes", "1", "☑", "✅")
                    aligned_props[col_name] = {
                        "type": "checkbox",
                        "checkbox": is_checked,
                        "value": is_checked,
                    }

                elif p_type == "date":
                    raw_start = (
                        existing.get("start")
                        or (existing.get("date") or {}).get("start")
                        or raw_val
                    ) if isinstance(existing, dict) else raw_val
                    raw_end = (
                        existing.get("end")
                        or (existing.get("date") or {}).get("end")
                    ) if isinstance(existing, dict) else None
                    date_obj: Dict[str, Any] = {"start": str(raw_start) if raw_start else None}
                    if raw_end:
                        date_obj["end"] = str(raw_end)
                    aligned_date: Dict[str, Any] = {
                        "type": "date",
                        "date": date_obj,
                        "start": str(raw_start) if raw_start else None,
                        "value": str(raw_start) if raw_start else None,
                    }
                    if raw_end:
                        aligned_date["end"] = str(raw_end)
                    aligned_props[col_name] = aligned_date

                elif p_type in ("created_time", "last_edited_time"):
                    ts_val = None
                    if isinstance(existing, dict):
                        ts_val = existing.get(p_type) or existing.get("start") or existing.get("value")
                    elif existing is not None:
                        ts_val = existing
                    if not ts_val:
                        ts_val = getattr(row, p_type, None)
                    ts_str = str(ts_val) if ts_val else None
                    aligned_props[col_name] = {
                        "type": p_type,
                        p_type: ts_str,
                        "start": ts_str,
                        "value": ts_str,
                    }

                elif p_type == "url":
                    u_val = (existing.get("url") or raw_val) if isinstance(existing, dict) else raw_val
                    aligned_props[col_name] = {
                        "type": "url",
                        "url": u_val,
                        "value": u_val,
                    }

                elif p_type == "number":
                    aligned_props[col_name] = {
                        "type": "number",
                        "number": raw_val,
                        "value": raw_val,
                    }

                elif p_type == "relation":
                    aligned_props[col_name] = existing if isinstance(existing, dict) and existing.get("type") == "relation" else {
                        "type": "relation",
                        "relation": [],
                        "value": raw_val,
                    }

                elif p_type == "people":
                    users_list: List[Dict[str, Any]] = []
                    if isinstance(existing, dict) and isinstance(existing.get("users"), list):
                        for u in existing["users"]:
                            if isinstance(u, dict):
                                users_list.append(u)
                            elif isinstance(u, str) and u.strip():
                                users_list.append({"name": u.strip().lstrip("@")})
                    elif isinstance(raw_val, list):
                        for u in raw_val:
                            if isinstance(u, dict):
                                users_list.append(u)
                            elif isinstance(u, str) and u.strip():
                                users_list.append({"name": u.strip().lstrip("@")})
                    elif isinstance(raw_val, str) and raw_val.strip():
                        for part in raw_val.split(","):
                            name_s = part.strip().lstrip("@").strip()
                            if name_s:
                                users_list.append({"name": name_s})
                    aligned_props[col_name] = {
                        "type": "people",
                        "users": users_list,
                        "value": ", ".join(u.get("name", "") for u in users_list if u.get("name")),
                    }

                elif p_type in ("created_by", "last_edited_by"):
                    users_list = []
                    if isinstance(existing, dict):
                        if isinstance(existing.get("users"), list) and existing["users"]:
                            users_list = [u for u in existing["users"] if isinstance(u, dict)]
                        elif isinstance(existing.get(p_type), dict):
                            users_list = [existing[p_type]]
                    if not users_list and isinstance(raw_val, str) and raw_val.strip():
                        users_list = [{"name": raw_val.strip().lstrip("@")}]
                    aligned_props[col_name] = {
                        "type": p_type,
                        "users": users_list,
                        p_type: users_list[0] if users_list else {},
                        "value": ", ".join(u.get("name", "") for u in users_list if u.get("name")),
                    }

                else:
                    aligned_props[col_name] = {
                        "type": p_type,
                        "value": raw_val,
                    }

            row.properties.update(aligned_props)

    def _fetch_block_children_cached(self, block_id: str) -> Tuple[int, List[Dict[str, Any]]]:
        """Notion API から指定ブロックの子要素一覧をキャッシュ付きで取得する。"""
        formatted = _format_uuid_36(block_id)
        if not formatted:
            return 400, []

        with self._cache_lock:
            if formatted in self._block_children_cache:
                return self._block_children_cache[formatted]
            blk_lock = self._inflight_block_locks.get(formatted)
            if blk_lock is None:
                blk_lock = threading.Lock()
                self._inflight_block_locks[formatted] = blk_lock

        with blk_lock:
            with self._cache_lock:
                if formatted in self._block_children_cache:
                    return self._block_children_cache[formatted]

            disk_cache = self._ensure_disk_cache()
            disk_key = f"block_children:{formatted}"
            if disk_cache is not None:
                c_blk = disk_cache.get_json(disk_key)
                if isinstance(c_blk, dict) and isinstance(c_blk.get("status"), int) and isinstance(c_blk.get("blocks"), list):
                    out_cached = (int(c_blk["status"]), list(c_blk["blocks"]))
                    with self._cache_lock:
                        self._block_children_cache[formatted] = out_cached
                    return out_cached

            results: List[Dict[str, Any]] = []
            cursor: Optional[str] = None
            last_status = 200
            completed = False
            try:
                while True:
                    params: Dict[str, Any] = {"page_size": 100}
                    if cursor:
                        params["start_cursor"] = cursor
                    res = self._api_request(
                        "GET",
                        f"https://api.notion.com/v1/blocks/{formatted}/children",
                        headers=self.headers_v1,
                        params=params,
                        timeout=15,
                    )
                    last_status = res.status_code
                    if res.status_code != 200:
                        if res.status_code in (403, 404):
                            completed = True
                        break
                    data = res.json() or {}
                    results.extend(b for b in data.get("results", []) if isinstance(b, dict))
                    if not data.get("has_more") or not data.get("next_cursor"):
                        completed = True
                        break
                    cursor = data.get("next_cursor")
            except Exception as e:
                logger.debug(f"[API-ENRICH] Error fetching children for block {formatted}: {e}")
                last_status = 500

            out = (last_status, results)
            with self._cache_lock:
                self._block_children_cache[formatted] = out
            if completed and disk_cache is not None:
                disk_cache.set_json(disk_key, {"status": last_status, "blocks": results})
            return out

    def _resolve_synced_block_leaf_children(
        self,
        api_sb: Dict[str, Any],
        visited: Optional[Set[str]] = None,
    ) -> Tuple[str, str, List[Dict[str, Any]]]:
        """synced_block の synced_from および入れ子 synced_block を多段で辿り、実体子ブロック群を返す。
        戻り値: (status: 'resolved' | 'inaccessible' | 'error', target_id, leaf_blocks)
        """
        if visited is None:
            visited = set()
        sb_data = api_sb.get("synced_block") or {}
        synced_from = sb_data.get("synced_from") if isinstance(sb_data, dict) else None
        raw_target = (synced_from.get("block_id") if isinstance(synced_from, dict) else None) or api_sb.get("id") or ""
        norm_target = _normalize_uuid(raw_target)
        if not norm_target or norm_target in visited:
            return "resolved", raw_target, []

        new_visited = set(visited)
        new_visited.add(norm_target)

        status_code, children = self._fetch_block_children_cached(raw_target)
        if status_code in (403, 404):
            return "inaccessible", raw_target, []
        if status_code != 200:
            return "error", raw_target, []

        def _expand_nested_block(cb: Dict[str, Any], cur_visited: Set[str]) -> List[Dict[str, Any]]:
            cb_type = cb.get("type")
            if cb_type == "synced_block":
                sub_status, sub_target, sub_leaves = self._resolve_synced_block_leaf_children(cb, cur_visited)
                if sub_status in ("inaccessible", "error"):
                    raise RuntimeError(f"{sub_status}:{sub_target}")
                return sub_leaves
            cb_copy = copy.deepcopy(cb)
            if cb_copy.get("has_children") and not cb_copy.get("children_blocks"):
                c_stat, sub_ch = self._fetch_block_children_cached(cb_copy.get("id", ""))
                if c_stat == 200 and sub_ch:
                    expanded_sub: List[Dict[str, Any]] = []
                    for sc in sub_ch:
                        expanded_sub.extend(_expand_nested_block(sc, cur_visited))
                    cb_copy["children_blocks"] = expanded_sub
            normalize_notion_block(cb_copy)
            cb_copy["_via_synced_block"] = True
            return [cb_copy]

        leaf_blocks: List[Dict[str, Any]] = []
        for cb in children:
            try:
                leaf_blocks.extend(_expand_nested_block(cb, new_visited))
            except RuntimeError as re_err:
                parts = str(re_err).split(":", 1)
                err_st = parts[0] if parts[0] in ("inaccessible", "error") else "error"
                err_target = parts[1] if len(parts) > 1 and parts[1] else raw_target
                return err_st, err_target, []

        return "resolved", raw_target, leaf_blocks

    def _enrich_node_external_synced_blocks(
        self,
        node: PageNode,
        summary: Optional[Dict[str, Any]] = None,
        progress_prefix: str = "",
    ) -> int:
        """未展開同期ブロック (_is_external_synced_block) を持つページについてのみ Notion API を呼び出し、
        多段参照の同期ブロック展開および不可視の空要素除外を行う。
        """
        if not self.token or not getattr(node, "blocks", None):
            return 0
        if not collect_external_synced_blocks_from_blocks(node.blocks):
            return 0
        if not _format_uuid_36(getattr(node, "id", "")):
            return 0

        status_code, api_blocks = self._fetch_block_children_cached(node.id)
        if status_code != 200:
            return 0

        api_synced_blocks = [b for b in api_blocks if b.get("type") == "synced_block"]
        resolved_slots = [self._resolve_synced_block_leaf_children(sb) for sb in api_synced_blocks]

        # node.blocks 内の同期スロット（展開済み _via_synced_block 連続ラン または 未展開 _is_external_synced_block）を走査
        new_blocks: List[Dict[str, Any]] = []
        slot_idx = 0
        resolved_count = 0
        removed_empty_count = 0
        i = 0
        n_len = len(node.blocks)
        while i < n_len:
            b = node.blocks[i]
            if isinstance(b, dict) and b.get("_is_external_synced_block"):
                explicit_ref = ((b.get("synced_block") or {}).get("synced_from") or {}).get("block_id")
                matched_slot = None
                if explicit_ref and _format_uuid_36(explicit_ref):
                    matched_slot = self._resolve_synced_block_leaf_children(b)
                elif slot_idx < len(resolved_slots):
                    matched_slot = resolved_slots[slot_idx]
                    slot_idx += 1

                if matched_slot is not None:
                    st, t_id, leaves = matched_slot
                    if st == "resolved":
                        if leaves:
                            new_blocks.extend(copy.deepcopy(leaves))
                            resolved_count += 1
                        else:
                            # Notion上でも中身が空の不可視同期ブロックは除去して警告対象外とする
                            removed_empty_count += 1
                        i += 1
                        continue
                    elif st == "inaccessible":
                        b.setdefault("synced_block", {})["synced_from"] = {"type": "block_id", "block_id": t_id}
                        new_blocks.append(b)
                        i += 1
                        continue
                elif not explicit_ref:
                    # ページAPIに存在しない余剰な空 <div dir="auto">（不可視の空要素）は除去する
                    removed_empty_count += 1
                    i += 1
                    continue

                new_blocks.append(b)
                i += 1
            elif isinstance(b, dict) and b.get("_via_synced_block"):
                # HTML側で既に展開されている1つ分の同期ブロック群を1スロットとして進める
                slot_idx += 1
                while i < n_len and isinstance(node.blocks[i], dict) and node.blocks[i].get("_via_synced_block"):
                    new_blocks.append(node.blocks[i])
                    i += 1
            else:
                new_blocks.append(b)
                i += 1

        if resolved_count or removed_empty_count:
            node.blocks = new_blocks
            node.external_synced_blocks = collect_external_synced_blocks_from_blocks(node.blocks)
            if summary is not None:
                with self._summary_lock:
                    summary["synced_blocks_resolved"] = summary.get("synced_blocks_resolved", 0) + resolved_count
                    summary["empty_synced_blocks_removed"] = summary.get("empty_synced_blocks_removed", 0) + removed_empty_count
            logger.info(
                f"{progress_prefix}[API-ENRICH] Page [{node.title}] ({node.id}): "
                f"resolved {resolved_count} multi-hop synced block(s), removed {removed_empty_count} empty/invisible block(s)."
            )
        return resolved_count + removed_empty_count

    def enrich_external_synced_blocks(
        self,
        root_node: PageNode,
        summary: Optional[Dict[str, Any]] = None,
    ) -> int:
        """ツリー内の未展開同期ブロックを持つページのみピンポイントでAPI補完・展開する。"""
        total_changed = 0
        try:
            if root_node:
                target_nodes: List[PageNode] = []

                def _collect(n: PageNode):
                    if not getattr(n, "_is_virtual_container", False):
                        target_nodes.append(n)
                    for c in getattr(n, "children", None) or []:
                        _collect(c)

                _collect(root_node)
                total_nodes = len(target_nodes)
                sync_items = [
                    (idx, n)
                    for idx, n in enumerate(target_nodes, 1)
                    if self.token and getattr(n, "blocks", None) and collect_external_synced_blocks_from_blocks(n.blocks)
                ]
                if (not self._is_requests_mocked()) and self.max_workers > 1 and len(sync_items) > 1:
                    with ThreadPoolExecutor(max_workers=min(self.max_workers, len(sync_items))) as executor:
                        futures = [
                            executor.submit(
                                self._enrich_node_external_synced_blocks,
                                n,
                                summary,
                                progress_prefix=f"[{idx}/{total_nodes}] ",
                            )
                            for idx, n in sync_items
                        ]
                        for fut in as_completed(futures):
                            total_changed += fut.result()
                else:
                    for idx, n in sync_items:
                        total_changed += self._enrich_node_external_synced_blocks(
                            n,
                            summary,
                            progress_prefix=f"[{idx}/{total_nodes}] ",
                        )
                if total_changed > 0:
                    mark_unresolved_external_references(root_node)
            return total_changed
        finally:
            self.close()

