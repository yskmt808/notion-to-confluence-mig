"""
最終移行完了時に Notion 側ページの先頭へ「Confluence 移行済み」コールアウトを付与し、
ロールバック時に追記したコールアウトブロックのみを安全に削除するためのモジュール。

ルール:
- タイトルは変更しない（先頭コールアウト追記のみ）。
- 通常ページ（DBレコード配下でないもの）および DB本体は常にマーク対象。
- DBレコードページ（database_row）およびその子ページ・孫ページ（全子孫）は、
  DBレコード（同一DB配下）以外のページまたは他DBから参照されている場合のみマーク対象。
"""

from __future__ import annotations

import collections
import concurrent.futures
import datetime
import json
import logging
import os
import re
import tempfile
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

import requests

from src.atomic_io import atomic_write_text
from src.extractor import (
    NotionRateLimiter,
    _extract_retry_after_seconds,
    is_empty_database_row,
    normalize_notion_id,
)
from src.network_retry import execute_with_dns_recovery

logger = logging.getLogger(__name__)

_RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})


class _MarkCancelled(Exception):
    """ユーザー停止シグナルによる安全中断を示す内部例外。"""


class _MarkerCancelAdapter:
    def __init__(self, event: Optional[threading.Event]):
        self._event = event

    def check_cancelled(self) -> None:
        if self._event is not None and self._event.is_set():
            raise _MarkCancelled()

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}"
)
DEFAULT_CALLOUT_TEMPLATE = "このページは Confluence へ移行済みです: {confluence_url}"


def _format_hyphenated_uuid(nid: str) -> str:
    clean = normalize_notion_id(nid)
    if len(clean) == 32:
        return f"{clean[:8]}-{clean[8:12]}-{clean[12:16]}-{clean[16:20]}-{clean[20:]}"
    return nid


def collect_external_referenced_row_and_descendant_ids(root_node: Any) -> Set[str]:
    """
    DBレコード（database_row）およびその子孫ページのうち、
    「DBレコード（およびその子孫）以外の通常ページ、または別のDB」から参照されている
    ノードの正規化ID集合を返す。
    """
    row_or_desc_to_owner_db: Dict[str, str] = {}

    def _index(node: Any, current_db_id: Optional[str] = None, inside_row_db_id: Optional[str] = None) -> None:
        if node is None:
            return
        if getattr(node, "_is_virtual_container", False):
            for c in (getattr(node, "children", None) or []):
                _index(c, None, None)
            return

        ntype = getattr(node, "node_type", "page")
        nid = normalize_notion_id(getattr(node, "id", "") or "")
        if ntype == "database_row" and is_empty_database_row(node):
            return

        if ntype == "database":
            next_db = nid or current_db_id
            for c in (getattr(node, "children", None) or []):
                _index(c, current_db_id=next_db, inside_row_db_id=inside_row_db_id)
            return

        if ntype == "database_row":
            owner = inside_row_db_id or current_db_id
            if nid and owner:
                row_or_desc_to_owner_db[nid] = owner
            for c in (getattr(node, "children", None) or []):
                _index(c, current_db_id=current_db_id, inside_row_db_id=owner)
            return

        # 通常ページ: DBレコード配下であれば同じ owner DB に紐づく子孫として登録
        if inside_row_db_id and nid:
            row_or_desc_to_owner_db[nid] = inside_row_db_id
        for c in (getattr(node, "children", None) or []):
            _index(c, current_db_id=current_db_id, inside_row_db_id=inside_row_db_id)

    _index(root_node)
    if not row_or_desc_to_owner_db:
        return set()

    referenced: Set[str] = set()

    def _scan_refs(val: Any, source_is_normal_page: bool, source_db_id: Optional[str]) -> None:
        if val is None:
            return
        if isinstance(val, str):
            for m in _UUID_RE.findall(val):
                norm_u = normalize_notion_id(m)
                owner_db = row_or_desc_to_owner_db.get(norm_u)
                if not owner_db:
                    continue
                # DBレコード以外の通常ページからの参照、または別DBからの参照であれば対象
                if source_is_normal_page or (source_db_id and owner_db != source_db_id):
                    referenced.add(norm_u)
        elif isinstance(val, dict):
            for v in val.values():
                _scan_refs(v, source_is_normal_page, source_db_id)
        elif isinstance(val, (list, tuple, set)):
            for item in val:
                _scan_refs(item, source_is_normal_page, source_db_id)

    def _walk_sources(node: Any, current_db_id: Optional[str] = None, inside_row: bool = False) -> None:
        if node is None:
            return
        if getattr(node, "_is_virtual_container", False):
            for c in (getattr(node, "children", None) or []):
                _walk_sources(c, None, False)
            return

        ntype = getattr(node, "node_type", "page")
        nid = normalize_notion_id(getattr(node, "id", "") or "")
        if ntype == "database_row" and is_empty_database_row(node):
            return

        if ntype == "database":
            next_db = nid or current_db_id
            _scan_refs(getattr(node, "blocks", None), source_is_normal_page=False, source_db_id=next_db)
            for c in (getattr(node, "children", None) or []):
                _walk_sources(c, current_db_id=next_db, inside_row=inside_row)
            return

        if ntype == "database_row":
            # DBレコードからの参照は「別DBへの参照」のみカウント（同一DBレコード同士は除外）
            _scan_refs(getattr(node, "properties", None), source_is_normal_page=False, source_db_id=current_db_id)
            _scan_refs(getattr(node, "blocks", None), source_is_normal_page=False, source_db_id=current_db_id)
            for c in (getattr(node, "children", None) or []):
                _walk_sources(c, current_db_id=current_db_id, inside_row=True)
            return

        # 通常ページ: DBレコード配下の子孫ページでない場合のみ「DBレコード以外の参照元」として扱う
        is_normal = not inside_row
        _scan_refs(getattr(node, "properties", None), source_is_normal_page=is_normal, source_db_id=current_db_id if inside_row else None)
        _scan_refs(getattr(node, "blocks", None), source_is_normal_page=is_normal, source_db_id=current_db_id if inside_row else None)
        for c in (getattr(node, "children", None) or []):
            _walk_sources(c, current_db_id=current_db_id, inside_row=inside_row)

    _walk_sources(root_node)
    return referenced


def select_nodes_for_notion_mark(
    root_node: Any,
    migration_map: Dict[str, Dict[str, Any]],
) -> List[Dict[str, str]]:
    """
    Notion 移行済みコールアウト付与対象のノード一覧を返す。
    - 通常ページ（DBレコード配下でないもの）と DB本体: 常に含める
    - DBレコードページおよびその子孫ページ: DBレコード以外（または別DB）からの参照がある場合のみ含める
    """
    norm_mmap: Dict[str, Dict[str, Any]] = {}
    for k, v in (migration_map or {}).items():
        nk = normalize_notion_id(k) or str(k)
        norm_mmap[nk] = v

    ext_ref_row_ids = collect_external_referenced_row_and_descendant_ids(root_node)
    selected: List[Dict[str, str]] = []
    seen: Set[str] = set()

    def _walk(node: Any, inside_row: bool = False) -> None:
        if node is None:
            return
        if getattr(node, "_is_virtual_container", False):
            for c in (getattr(node, "children", None) or []):
                _walk(c, inside_row=False)
            return

        ntype = getattr(node, "node_type", "page")
        if ntype == "database_row" and is_empty_database_row(node):
            return

        raw_id = getattr(node, "id", "") or ""
        nid = normalize_notion_id(raw_id) or str(raw_id)
        minfo = norm_mmap.get(nid) or (migration_map or {}).get(raw_id)
        if ntype == "database":
            w_info = norm_mmap.get(f"{nid}__wrapper") or (migration_map or {}).get(f"{raw_id}__wrapper") or {}
            conf_url = str(
                w_info.get("url")
                or (minfo or {}).get("wrapper_url")
                or (minfo or {}).get("url")
                or ""
            )
        else:
            conf_url = str((minfo or {}).get("url") or "")

        is_row_or_desc = (ntype == "database_row") or inside_row
        should_mark = (not is_row_or_desc) or (nid in ext_ref_row_ids)

        if should_mark and nid and nid not in seen and conf_url:
            seen.add(nid)
            selected.append({
                "notion_id": nid,
                "page_id": _format_hyphenated_uuid(nid),
                "title": getattr(node, "title", "") or "",
                "node_type": ntype,
                "confluence_url": conf_url,
            })

        next_inside_row = inside_row or (ntype == "database_row")
        for c in (getattr(node, "children", None) or []):
            _walk(c, inside_row=next_inside_row)

    _walk(root_node)
    return selected


def estimate_notion_mark_targets(
    root_node: Any,
    migration_map: Dict[str, Dict[str, Any]],
    rate_limit_delay: float = 0.35,
    api_latency_sec: float = 0.5,
) -> Dict[str, Any]:
    """
    pre/test 完了時点で、final 時に Notion 側へ移行済みマークを付与する予定件数と推定所要時間を算出する。
    Notion API への通信は一切行わない。
    """
    targets = select_nodes_for_notion_mark(root_node, migration_map)
    pages = sum(1 for t in targets if t.get("node_type") == "page")
    databases = sum(1 for t in targets if t.get("node_type") == "database")
    rows = sum(1 for t in targets if t.get("node_type") == "database_row")
    per_item_sec = max(0.0, float(rate_limit_delay)) + max(0.0, float(api_latency_sec))
    # DB は GET + PATCH の2リクエストを想定
    est_sec = (pages + rows) * per_item_sec + databases * (per_item_sec * 1.5)
    return {
        "total": len(targets),
        "pages": pages,
        "databases": databases,
        "external_ref_rows": rows,
        "estimated_seconds": round(est_sec, 1),
    }


class NotionMigrationMarker:
    """Notion ページ先頭へ移行済みコールアウトを追記・ロールバック削除するクライアント。"""

    def __init__(
        self,
        notion_token: str,
        ledger_path: str,
        callout_template: str = DEFAULT_CALLOUT_TEMPLATE,
        rate_limit_delay: float = 0.35,
        notion_version: str = "2022-06-28",
        workers: int = 1,
        max_retries: int = 6,
        cancel_event: Optional[threading.Event] = None,
    ):
        self.notion_token = notion_token
        self.ledger_path = ledger_path
        self.callout_template = callout_template or DEFAULT_CALLOUT_TEMPLATE
        self.rate_limit_delay = max(0.0, float(rate_limit_delay))
        self.notion_version = notion_version
        self.workers = max(1, int(workers))
        self.max_retries = max(1, int(max_retries))
        self.cancel_event = cancel_event
        self._active_cancel_event: Optional[threading.Event] = None
        self._headers = {
            "Authorization": f"Bearer {notion_token}",
            "Notion-Version": notion_version,
            "Content-Type": "application/json",
        }
        self._ledger_lock = threading.RLock()
        self._rate_limiter = NotionRateLimiter(min_interval=self.rate_limit_delay)
        self._tls = threading.local()
        self._sessions_lock = threading.Lock()
        self._created_sessions: List[requests.Session] = []
        self.last_cancelled: bool = False
        self.last_remaining: int = 0
        self._ledger: Dict[str, Dict[str, Any]] = self._load_ledger()

    def _get_cancel_event(self) -> Optional[threading.Event]:
        return self._active_cancel_event if self._active_cancel_event is not None else self.cancel_event

    def _is_cancelled(self) -> bool:
        ev = self._get_cancel_event()
        return bool(ev is not None and ev.is_set())

    def _sleep(self, delay: float) -> bool:
        """中断イベントを監視しながら待機する。中断されたら True を返す。"""
        rem = max(0.0, float(delay))
        if rem <= 0:
            return self._is_cancelled()
        ev = self._get_cancel_event()
        if ev is not None:
            return bool(ev.wait(timeout=rem))
        time.sleep(rem)
        return False

    def _dns_sleep(self, delay: float) -> None:
        if self._sleep(delay):
            raise _MarkCancelled()

    def _wait_rate_limit(self) -> bool:
        """共有レートリミッタの送信間隔と HTTP 429 クールダウンを中断可能に待機する。中断時は True。"""
        while True:
            if self._is_cancelled():
                return True
            if self.rate_limit_delay <= 0:
                with self._rate_limiter._lock:
                    wait_s = self._rate_limiter._next_allowed_ts - time.monotonic()
                    if wait_s <= 0:
                        return False
            else:
                with self._rate_limiter._lock:
                    now = time.monotonic()
                    wait_s = self._rate_limiter._next_allowed_ts - now
                    if wait_s <= 0:
                        self._rate_limiter._next_allowed_ts = now + self._rate_limiter.min_interval
                        return False
            if self._sleep(min(wait_s, 1.0)):
                return True

    def _use_requests_session(self) -> bool:
        session_cls = getattr(requests, "Session", None)
        if not isinstance(session_cls, type):
            return False
        for fn_name in ("get", "patch", "delete"):
            fn = getattr(requests, fn_name, None)
            if hasattr(fn, "assert_called") or hasattr(fn, "mock_calls"):
                return False
        return True

    def _get_session(self) -> requests.Session:
        sess = getattr(self._tls, "session", None)
        if sess is None:
            sess = requests.Session()
            self._tls.session = sess
            with self._sessions_lock:
                self._created_sessions.append(sess)
        return sess

    def _reset_session(self) -> None:
        sess = getattr(self._tls, "session", None)
        if sess is not None:
            self._tls.session = None
            try:
                sess.close()
            except Exception:
                pass
            with self._sessions_lock:
                try:
                    self._created_sessions.remove(sess)
                except ValueError:
                    pass

    def close(self) -> None:
        """全スレッドで作成した requests.Session をクローズする。"""
        with self._sessions_lock:
            sessions = list(self._created_sessions)
            self._created_sessions.clear()
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass
        if hasattr(self._tls, "session"):
            self._tls.session = None

    def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        action_desc: str,
        json_body: Optional[Dict[str, Any]] = None,
        timeout: int = 30,
    ) -> Optional[Any]:
        """
        共有レート制御・Keep-Alive セッション・DNS 回復待ち・SSL/接続断/429/5xx リトライを備えた
        Notion HTTP 呼び出し。中断要求時は _MarkCancelled を送出する。
        """
        method_l = method.lower()
        cancel_adapter = _MarkerCancelAdapter(self._get_cancel_event())
        last_resp: Optional[Any] = None

        for attempt in range(self.max_retries):
            if self._wait_rate_limit():
                raise _MarkCancelled()

            def _do_req() -> Any:
                target = self._get_session() if self._use_requests_session() else requests
                fn = getattr(target, method_l)
                kwargs: Dict[str, Any] = {"headers": self._headers, "timeout": timeout}
                if json_body is not None:
                    kwargs["json"] = json_body
                return fn(url, **kwargs)

            try:
                res = execute_with_dns_recovery(
                    _do_req,
                    action_desc=action_desc,
                    cancel_manager=cancel_adapter,
                    on_dns_error=self._reset_session,
                    sleep_fn=self._dns_sleep,
                    monotonic_fn=time.monotonic,
                    logger_obj=logger,
                )
            except _MarkCancelled:
                raise
            except (
                requests.exceptions.SSLError,
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
            ) as exc:
                if isinstance(exc, (requests.exceptions.SSLError, requests.exceptions.ConnectionError)):
                    self._reset_session()
                if attempt + 1 >= self.max_retries:
                    logger.warning(f"{action_desc}: ネットワークエラーのリトライ上限に達しました: {exc}")
                    return None
                wait_s = min(30.0, 1.5 * (2 ** min(attempt, 4)))
                logger.warning(
                    f"{action_desc}: 一時的なネットワークエラー ({type(exc).__name__}) のため "
                    f"{wait_s:.1f}s 後に再試行します ({attempt + 1}/{self.max_retries}): {exc}"
                )
                if self._sleep(wait_s):
                    raise _MarkCancelled()
                continue

            status = getattr(res, "status_code", 0)
            if status not in _RETRYABLE_HTTP_STATUS:
                return res

            last_resp = res
            if attempt + 1 >= self.max_retries:
                return res

            default_wait = min(30.0, 2.0 * (2 ** min(attempt, 4)))
            if status == 429:
                wait_s = _extract_retry_after_seconds(res, default_wait=default_wait, max_wait=60.0)
                self._rate_limiter.record_rate_limit(wait_s)
                logger.warning(
                    f"{action_desc}: HTTP 429 (Rate Limit) 受信。"
                    f"全ワーカーを {wait_s:.1f}s クールダウン後に再試行します ({attempt + 1}/{self.max_retries})"
                )
                continue

            wait_s = min(30.0, 1.5 * (2 ** min(attempt, 4)))
            logger.warning(
                f"{action_desc}: HTTP {status} のため {wait_s:.1f}s 後に再試行します "
                f"({attempt + 1}/{self.max_retries})"
            )
            if self._sleep(wait_s):
                raise _MarkCancelled()

        return last_resp

    def _load_ledger(self) -> Dict[str, Dict[str, Any]]:
        if not self.ledger_path or not os.path.exists(self.ledger_path):
            return {}
        try:
            with open(self.ledger_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception as e:
            logger.warning(f"Failed to load Notion mark ledger {self.ledger_path}: {e}")
            return {}

    def _save_ledger(self) -> None:
        if not self.ledger_path:
            return
        with self._ledger_lock:
            os.makedirs(os.path.dirname(os.path.abspath(self.ledger_path)), exist_ok=True)
            lock_path = f"{self.ledger_path}.lock"
            try:
                import fcntl as _fcntl
            except ImportError:
                _fcntl = None

            def _merge_and_write() -> None:
                merged: Dict[str, Dict[str, Any]] = {}
                if os.path.exists(self.ledger_path):
                    try:
                        with open(self.ledger_path, "r", encoding="utf-8") as rf:
                            disk_data = json.load(rf)
                        if isinstance(disk_data, dict):
                            merged.update(disk_data)
                    except Exception:
                        pass
                merged.update(self._ledger)
                self._ledger = merged
                atomic_write_text(
                    self.ledger_path,
                    json.dumps(self._ledger, ensure_ascii=False, indent=2),
                    prefix=".notion_marked_",
                    suffix=".tmp",
                    encoding="utf-8",
                    chmod_mode=0o600,
                )

            if _fcntl is not None:
                with open(lock_path, "a+", encoding="utf-8") as lf:
                    _fcntl.flock(lf.fileno(), _fcntl.LOCK_EX)
                    try:
                        _merge_and_write()
                    finally:
                        _fcntl.flock(lf.fileno(), _fcntl.LOCK_UN)
            else:
                _merge_and_write()

    def _build_mark_rich_text(self, confluence_url: str, trailing_newline: bool = False) -> List[Dict[str, Any]]:
        prefix_text = self.callout_template.split("{confluence_url}")[0] if "{confluence_url}" in self.callout_template else f"{self.callout_template} "
        rich_text: List[Dict[str, Any]] = []
        if prefix_text:
            rich_text.append({"type": "text", "text": {"content": prefix_text}})
        rich_text.append({
            "type": "text",
            "text": {
                "content": confluence_url,
                "link": {"url": confluence_url},
            },
        })
        if trailing_newline:
            rich_text.append({"type": "text", "text": {"content": "\n\n"}})
        return rich_text

    def _build_callout_block(self, confluence_url: str) -> Dict[str, Any]:
        rich_text = self._build_mark_rich_text(confluence_url, trailing_newline=False)
        return {
            "object": "block",
            "type": "callout",
            "callout": {
                "icon": {"type": "emoji", "emoji": "✅"},
                "color": "green_background",
                "rich_text": rich_text,
            },
        }

    def mark_page(
        self,
        notion_id: str,
        confluence_url: str,
        group_id: str = "",
        title: str = "",
        dry_run: bool = False,
    ) -> Tuple[bool, Optional[str]]:
        """1ページに先頭コールアウトを追記し、(成功フラグ, callout_block_id) を返す。"""
        nid = normalize_notion_id(notion_id) or str(notion_id)
        with self._ledger_lock:
            existing = self._ledger.get(nid)
            if existing and existing.get("callout_block_id"):
                return True, str(existing["callout_block_id"])
        if dry_run:
            return True, None

        page_uuid = _format_hyphenated_uuid(nid)
        url = f"https://api.notion.com/v1/blocks/{page_uuid}/children"
        callout_block = self._build_callout_block(confluence_url)

        # 先頭追記（position: {"type": "start"}）を試み、非対応時は標準追記にフォールバック
        payload_start = {"children": [callout_block], "position": {"type": "start"}}
        res = self._request_with_retry(
            "patch",
            url,
            action_desc=f"Notion mark_page({page_uuid})",
            json_body=payload_start,
            timeout=30,
        )
        if res is not None and res.status_code == 400 and "position" in (getattr(res, "text", "") or "").lower():
            res = self._request_with_retry(
                "patch",
                url,
                action_desc=f"Notion mark_page_fallback({page_uuid})",
                json_body={"children": [callout_block]},
                timeout=30,
            )
        if res is None or not res.ok:
            if res is not None:
                logger.warning(f"Failed to append migrated callout to Notion page {page_uuid} ({title}): HTTP {res.status_code} - {(getattr(res, 'text', '') or '')[:200]}")
            return False, None

        results = (res.json() or {}).get("results") or []
        block_id = str(results[0]["id"]) if results and isinstance(results[0], dict) and results[0].get("id") else ""
        with self._ledger_lock:
            self._ledger[nid] = {
                "notion_id": nid,
                "page_id": page_uuid,
                "mark_type": "page_callout",
                "title": title,
                "group_id": group_id,
                "confluence_url": confluence_url,
                "callout_block_id": block_id,
                "marked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            self._save_ledger()
        return True, block_id

    def mark_database(
        self,
        notion_id: str,
        confluence_url: str,
        group_id: str = "",
        title: str = "",
        dry_run: bool = False,
    ) -> Tuple[bool, Optional[str]]:
        """DB本体の説明欄(description)の先頭に移行済み説明を追記する（既存説明文は維持し、ロールバック用に元のdescriptionを保存）。"""
        nid = normalize_notion_id(notion_id) or str(notion_id)
        with self._ledger_lock:
            existing = self._ledger.get(nid)
            if existing and existing.get("mark_type") == "db_description":
                return True, "db_description"
        if dry_run:
            return True, None

        db_uuid = _format_hyphenated_uuid(nid)
        url = f"https://api.notion.com/v1/databases/{db_uuid}"
        r_get = self._request_with_retry(
            "get",
            url,
            action_desc=f"Notion mark_database_get({db_uuid})",
            timeout=30,
        )
        if r_get is None or not r_get.ok:
            if r_get is not None:
                logger.warning(f"Failed to fetch Notion database {db_uuid} ({title}) for description mark: HTTP {r_get.status_code}")
            return False, None

        cur_desc = (r_get.json() or {}).get("description") or []
        if not isinstance(cur_desc, list):
            cur_desc = []
        prefix_rt = self._build_mark_rich_text(confluence_url, trailing_newline=bool(cur_desc))
        # PATCH 送信用に最小限の rich_text 要素へ正規化しつつ元の description も保持
        new_desc = [*prefix_rt, *cur_desc]
        r_patch = self._request_with_retry(
            "patch",
            url,
            action_desc=f"Notion mark_database_patch({db_uuid})",
            json_body={"description": new_desc},
            timeout=30,
        )
        if r_patch is None or not r_patch.ok:
            if r_patch is not None:
                logger.warning(f"Failed to update Notion database description {db_uuid} ({title}): HTTP {r_patch.status_code} - {(getattr(r_patch, 'text', '') or '')[:200]}")
            return False, None

        with self._ledger_lock:
            self._ledger[nid] = {
                "notion_id": nid,
                "page_id": db_uuid,
                "mark_type": "db_description",
                "title": title,
                "group_id": group_id,
                "confluence_url": confluence_url,
                "prev_description": cur_desc,
                "marked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            self._save_ledger()
        return True, "db_description"

    def mark_nodes(
        self,
        targets: List[Dict[str, str]],
        group_id: str = "",
        dry_run: bool = False,
        progress_interval: int = 10,
        workers: Optional[int] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, int]:
        """対象ノード群へ冪等に移行済みマーク（通常ページ=先頭コールアウト、DB=説明欄先頭追記）を付与する。"""
        total = len(targets)
        stats = {"total": total, "marked": 0, "skipped": 0, "failed": 0}
        eff_workers = max(1, int(workers if workers is not None else self.workers))
        prev_active_cancel = self._active_cancel_event
        if cancel_event is not None:
            self._active_cancel_event = cancel_event
        self.last_cancelled = False
        self.last_remaining = 0

        pending_items: Deque[Dict[str, str]] = collections.deque()
        with self._ledger_lock:
            for item in targets:
                nid = normalize_notion_id(item["notion_id"]) or item["notion_id"]
                existing = self._ledger.get(nid) or {}
                if existing.get("callout_block_id") or existing.get("mark_type") == "db_description":
                    stats["skipped"] += 1
                else:
                    pending_items.append(item)

        if not pending_items:
            self._active_cancel_event = prev_active_cancel
            return stats

        if self._is_cancelled():
            self.last_cancelled = True
            self.last_remaining = len(pending_items)
            self._active_cancel_event = prev_active_cancel
            return stats

        queue_lock = threading.Lock()
        stats_lock = threading.Lock()
        started_at = time.monotonic()
        last_log_ts = started_at
        done_new = 0

        def _log_progress(force: bool = False) -> None:
            nonlocal last_log_ts
            now = time.monotonic()
            processed = stats["marked"] + stats["skipped"] + stats["failed"]
            remaining = max(0, total - processed)
            if not force:
                if progress_interval <= 0:
                    return
                if (processed % progress_interval != 0) and (now - last_log_ts < 10.0) and remaining > 0:
                    return
            elapsed = max(0.001, now - started_at)
            rate_per_min = (done_new / elapsed) * 60.0 if done_new > 0 else 0.0
            if rate_per_min > 0 and remaining > 0:
                eta_min = remaining / rate_per_min
                eta_str = f"{eta_min:.1f}m"
            elif remaining == 0:
                eta_str = "0.0m"
            else:
                eta_str = "-"
            last_log_ts = now
            logger.info(
                f"[NotionMark {processed}/{total}] progress: marked={stats['marked']}, "
                f"skipped={stats['skipped']}, failed={stats['failed']}, "
                f"remaining={remaining}, speed={rate_per_min:.1f}/min, eta={eta_str}"
            )

        def _process_one(item: Dict[str, str]) -> bool:
            nid = normalize_notion_id(item["notion_id"]) or item["notion_id"]
            title = item.get("title", "")
            if item.get("node_type") == "database":
                ok, _ = self.mark_database(
                    notion_id=nid,
                    confluence_url=item["confluence_url"],
                    group_id=group_id,
                    title=title,
                    dry_run=dry_run,
                )
            else:
                ok, _ = self.mark_page(
                    notion_id=nid,
                    confluence_url=item["confluence_url"],
                    group_id=group_id,
                    title=title,
                    dry_run=dry_run,
                )
            return ok

        def _worker_loop() -> None:
            nonlocal done_new
            while True:
                if self._is_cancelled():
                    return
                with queue_lock:
                    if not pending_items:
                        return
                    item = pending_items.popleft()
                nid = normalize_notion_id(item["notion_id"]) or item["notion_id"]
                title = item.get("title", "")
                try:
                    ok = _process_one(item)
                except _MarkCancelled:
                    with queue_lock:
                        pending_items.appendleft(item)
                    return
                with stats_lock:
                    done_new += 1
                    if ok:
                        stats["marked"] += 1
                    else:
                        stats["failed"] += 1
                        processed = stats["marked"] + stats["skipped"] + stats["failed"]
                        logger.error(f"[NotionMark {processed}/{total}] Failed: [{title}] ({nid})")
                    _log_progress(force=False)

        try:
            if eff_workers > 1 and len(pending_items) > 1 and not dry_run:
                with concurrent.futures.ThreadPoolExecutor(max_workers=eff_workers) as executor:
                    futures = [executor.submit(_worker_loop) for _ in range(min(eff_workers, len(pending_items)))]
                    for fut in concurrent.futures.as_completed(futures):
                        fut.result()
            else:
                _worker_loop()

            if self._is_cancelled() or pending_items:
                self.last_cancelled = True
                self.last_remaining = len(pending_items)
                logger.info(
                    f"[NotionMark] 安全に停止しました: marked={stats['marked']}, "
                    f"skipped={stats['skipped']}, failed={stats['failed']}, remaining={self.last_remaining}"
                )
            else:
                _log_progress(force=True)
        finally:
            self.close()
            self._active_cancel_event = prev_active_cancel

        return stats

    def unmark_group(self, group_id: str, dry_run: bool = True) -> Dict[str, Any]:
        """指定グループで付与したコールアウトブロック／DB説明欄追記のみを取り消し、台帳から除去する。"""
        with self._ledger_lock:
            targets = [
                (nid, info)
                for nid, info in list(self._ledger.items())
                if info.get("group_id") == group_id
                and (info.get("callout_block_id") or info.get("mark_type") == "db_description")
            ]
        summary: Dict[str, Any] = {
            "planned": len(targets),
            "deleted": 0,
            "failed": 0,
            "items": [
                {
                    "notion_id": nid,
                    "title": info.get("title", ""),
                    "mark_type": info.get("mark_type") or "page_callout",
                    "callout_block_id": info.get("callout_block_id", ""),
                }
                for nid, info in targets
            ],
        }
        if dry_run or not targets:
            return summary

        try:
            for nid, info in targets:
                try:
                    if info.get("mark_type") == "db_description":
                        db_uuid = str(info.get("page_id") or _format_hyphenated_uuid(nid))
                        prev_desc = info.get("prev_description") if isinstance(info.get("prev_description"), list) else []
                        res = self._request_with_retry(
                            "patch",
                            f"https://api.notion.com/v1/databases/{db_uuid}",
                            action_desc=f"Notion unmark_database({db_uuid})",
                            json_body={"description": prev_desc},
                            timeout=30,
                        )
                        if res is not None and (res.ok or res.status_code == 404):
                            with self._ledger_lock:
                                self._ledger.pop(nid, None)
                            summary["deleted"] += 1
                        else:
                            status_lbl = res.status_code if res is not None else "NETWORK_ERROR"
                            logger.warning(f"Failed to restore Notion database description {db_uuid} ({nid}): HTTP {status_lbl}")
                            summary["failed"] += 1
                    else:
                        bid = str(info["callout_block_id"])
                        res = self._request_with_retry(
                            "delete",
                            f"https://api.notion.com/v1/blocks/{bid}",
                            action_desc=f"Notion unmark_block({bid})",
                            timeout=30,
                        )
                        if res is not None and (res.ok or res.status_code == 404):
                            with self._ledger_lock:
                                self._ledger.pop(nid, None)
                            summary["deleted"] += 1
                        else:
                            status_lbl = res.status_code if res is not None else "NETWORK_ERROR"
                            logger.warning(f"Failed to delete Notion callout block {bid} (page {nid}): HTTP {status_lbl}")
                            summary["failed"] += 1
                except _MarkCancelled:
                    self.last_cancelled = True
                    break
            self._save_ledger()
        finally:
            self.close()
        return summary
