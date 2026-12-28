"""
Notion HTML エクスポートのデフォルトビュー・フィルタによって詳細 HTML が欠落した DB 行を
Notion API から補完し、プロジェクト共通ディレクトリ (`projects/<project_id>/api_backfill/`) に
永続キャッシュ・差分更新・ツリーオーバーレイするためのモジュール。

設計方針:
- デフォルトは全件確定チェック（サンプリング漏れ防止）。
- 1 行につき GET /v1/blocks/{row_id}/children?page_size=100 を 1 回呼び、
  空なら `meta.json` に `has_body: false` のみ保存（`rows/<id>.json` は作らず省容量）。
  本文ありなら最初の 100 ブロックをそのまま利用し、ネスト子ブロックのみ再帰取得する。
- 2 回目以降は `meta.json` の `last_edited_time` と比較し、未変更行は API 再取得ゼロ。
- `db_triage.csv` の `skip` / `csv_only` / `consolidate` は自動除外（`static_table` はフィルタ欠落による誤判定の可能性があるため検査対象に含める）。
- 巨大 DB（未確認欠落行が `max_full_scan_rows` 超）は `DEFERRED_LARGE_DB` として保留し、
  個別再エクスポートか `--max-full-scan-rows 0` の明示実行を選べるようにする。
"""

from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import requests

from src.atomic_io import atomic_write_text
from src.extractor import normalize_notion_id

BACKFILL_VERSION = 1
NOTION_API_VERSION = "2022-06-28"
DEFAULT_MAX_FULL_SCAN_ROWS = 1000
SKIP_DB_MODES: Set[str] = {"skip", "csv_only", "consolidate"}

_UUID_32_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def _fmt_duration(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m{s:02d}s"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def format_notion_uuid(raw_id: str) -> Optional[str]:
    norm = normalize_notion_id(raw_id)
    if not norm or not _UUID_32_RE.match(norm):
        return None
    return f"{norm[:8]}-{norm[8:12]}-{norm[12:16]}-{norm[16:20]}-{norm[20:]}"


def _norm_title_key(title: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", str(title or "").strip())).casefold()


def _extract_title_from_api_properties(props: Dict[str, Any]) -> str:
    if not isinstance(props, dict):
        return ""
    for pval in props.values():
        if isinstance(pval, dict) and pval.get("type") == "title":
            return "".join(str(t.get("plain_text") or "") for t in (pval.get("title") or []))
    return ""


def _read_json_safe(path: str) -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_json_atomic(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    atomic_write_text(
        path,
        json.dumps(data, ensure_ascii=False, indent=2),
        prefix=".backfill_",
        suffix=".tmp",
        encoding="utf-8",
        chmod_mode=None,
    )


def get_api_backfill_dir(project_dir: str) -> str:
    return os.path.join(os.path.abspath(project_dir), "api_backfill")


def get_db_backfill_dir(backfill_dir: str, db_norm_id: str) -> str:
    return os.path.join(backfill_dir, "dbs", db_norm_id)


def _blocks_contain_attachment(blocks: List[Dict[str, Any]]) -> bool:
    for b in (blocks or []):
        if not isinstance(b, dict):
            continue
        if b.get("type") in ("image", "file", "pdf", "video", "audio"):
            bobj = b.get(b["type"]) or {}
            if isinstance(bobj, dict) and bobj.get("type") == "file":
                return True
        if b.get("children_blocks") and _blocks_contain_attachment(b["children_blocks"]):
            return True
    return False


class NotionBackfillClient:
    """軽量・レート制限・リトライ対応の Notion API 補完クライアント。"""

    def __init__(
        self,
        token: str,
        rate_limit: float = 3.0,
        timeout: int = 30,
        max_retries: int = 3,
        session: Optional[requests.Session] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        self.token = token
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_API_VERSION,
            "Content-Type": "application/json",
        }
        self.min_interval = (1.0 / rate_limit) if rate_limit > 0 else 0.0
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = session or requests.Session()
        self.sleep_fn = sleep_fn
        self._last_req_ts = 0.0
        self.request_count = 0

    def _throttle(self) -> None:
        if self.min_interval <= 0:
            return
        now = time.monotonic()
        wait = self.min_interval - (now - self._last_req_ts)
        if wait > 0:
            self.sleep_fn(wait)
        self._last_req_ts = time.monotonic()

    def _request(self, method: str, url: str, json_body: Optional[Dict[str, Any]] = None) -> requests.Response:
        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            self._throttle()
            self.request_count += 1
            try:
                resp = self.session.request(
                    method,
                    url,
                    headers=self.headers,
                    json=json_body,
                    timeout=self.timeout,
                )
                if resp.status_code == 429 and attempt < self.max_retries:
                    retry_after = resp.headers.get("Retry-After")
                    wait_s = (
                        float(retry_after)
                        if retry_after and retry_after.replace(".", "", 1).isdigit()
                        else (1.5 * (attempt + 1))
                    )
                    print(
                        f"    ⏳ [429 RateLimit] {wait_s:.1f}s 待機して再試行します ({attempt + 1}/{self.max_retries})",
                        flush=True,
                    )
                    self.sleep_fn(wait_s)
                    continue
                if resp.status_code in (500, 502, 503, 504) and attempt < self.max_retries:
                    wait_s = 1.5 * (attempt + 1)
                    print(
                        f"    ⏳ [HTTP {resp.status_code}] {wait_s:.1f}s 待機して再試行します ({attempt + 1}/{self.max_retries})",
                        flush=True,
                    )
                    self.sleep_fn(wait_s)
                    continue
                return resp
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    wait_s = 1.5 * (attempt + 1)
                    print(
                        f"    ⏳ [通信エラー] {type(exc).__name__}: {wait_s:.1f}s 待機して再試行します ({attempt + 1}/{self.max_retries})",
                        flush=True,
                    )
                    self.sleep_fn(wait_s)
                    continue
                raise
        raise last_exc or RuntimeError("Notion API request failed")

    def query_database_rows(self, db_id: str, show_progress: bool = False) -> Dict[str, Any]:
        """POST /v1/databases/{id}/query で全行のメタ情報（id, title, last_edited_time, properties 等）を取得。"""
        fmt_id = format_notion_uuid(db_id)
        if not fmt_id:
            return {"status": "skipped_invalid_id", "rows": []}
        url = f"https://api.notion.com/v1/databases/{fmt_id}/query"
        rows: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        page_num = 0
        q_t0 = time.monotonic()
        while True:
            payload: Dict[str, Any] = {"page_size": 100}
            if cursor:
                payload["start_cursor"] = cursor
            resp = self._request("POST", url, json_body=payload)
            if resp.status_code in (403, 404):
                return {"status": "skipped_inaccessible", "http_status": resp.status_code, "rows": []}
            if resp.status_code != 200:
                return {"status": "error", "http_status": resp.status_code, "error": resp.text[:300], "rows": []}
            data = resp.json()
            page_num += 1
            for item in (data.get("results") or []):
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                norm_id = normalize_notion_id(item["id"])
                if not norm_id:
                    continue
                props = item.get("properties") or {}
                rows.append({
                    "id": item["id"],
                    "norm_id": norm_id,
                    "title": _extract_title_from_api_properties(props),
                    "created_time": item.get("created_time") or "",
                    "last_edited_time": item.get("last_edited_time") or "",
                    "created_by": item.get("created_by"),
                    "last_edited_by": item.get("last_edited_by"),
                    "icon": item.get("icon"),
                    "cover": item.get("cover"),
                    "properties": props,
                })
            has_more = bool(data.get("has_more"))
            if show_progress and (has_more or page_num >= 2):
                print(
                    f"    🔎 /query 進捗: page={page_num}, 取得={len(rows)}行"
                    f"{' (継続中...)' if has_more else ' (完了)'} [{_fmt_duration(time.monotonic() - q_t0)}]",
                    flush=True,
                )
            if not has_more:
                break
            cursor = data.get("next_cursor")
            if not cursor:
                break
        return {"status": "ok", "rows": rows}

    def fetch_block_children_recursive(
        self,
        block_id: str,
        max_depth: int = 8,
        _depth: int = 0,
    ) -> Dict[str, Any]:
        """
        GET /v1/blocks/{id}/children?page_size=100 で本文ブロックを取得する。
        空の行は 1 リクエストだけで has_body=False を返す。
        """
        fmt_id = format_notion_uuid(block_id)
        if not fmt_id:
            return {"status": "skipped_invalid_id", "has_body": False, "blocks": []}
        collected: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        while True:
            url = f"https://api.notion.com/v1/blocks/{fmt_id}/children?page_size=100"
            if cursor:
                url += f"&start_cursor={cursor}"
            resp = self._request("GET", url)
            if resp.status_code in (403, 404):
                return {"status": "skipped_inaccessible", "http_status": resp.status_code, "has_body": False, "blocks": []}
            if resp.status_code != 200:
                return {"status": "error", "http_status": resp.status_code, "error": resp.text[:200], "has_body": False, "blocks": []}
            data = resp.json()
            batch = [b for b in (data.get("results") or []) if isinstance(b, dict)]
            if not collected and not batch:
                return {"status": "ok", "has_body": False, "blocks": []}
            for blk in batch:
                if blk.get("has_children") and _depth < max_depth and blk.get("type") not in ("child_page", "child_database"):
                    sub = self.fetch_block_children_recursive(blk["id"], max_depth=max_depth, _depth=_depth + 1)
                    if sub.get("status") == "ok" and sub.get("blocks"):
                        blk = dict(blk)
                        blk["children_blocks"] = sub["blocks"]
                collected.append(blk)
            if not data.get("has_more"):
                break
            cursor = data.get("next_cursor")
            if not cursor:
                break
        return {"status": "ok", "has_body": bool(collected), "blocks": collected}

    def fetch_page_comments(self, page_id: str) -> List[Dict[str, Any]]:
        fmt_id = format_notion_uuid(page_id)
        if not fmt_id:
            return []
        url = f"https://api.notion.com/v1/comments?block_id={fmt_id}&page_size=100"
        resp = self._request("GET", url)
        if resp.status_code != 200:
            return []
        return [c for c in (resp.json().get("results") or []) if isinstance(c, dict)]


def collect_backfill_candidate_dbs(
    root_node: Any,
    db_mode_overrides: Optional[Dict[str, str]] = None,
    only_db_queries: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """ツリーから詳細HTML欠落行（without_html_rows > 0）を持つ補完対象 DB 一覧を返す。"""
    mode_map: Dict[str, str] = {}
    for k, v in (db_mode_overrides or {}).items():
        nk = normalize_notion_id(k) or str(k).strip()
        if nk:
            mode_map[nk] = str(v or "").strip().lower()

    q_list = [(q.strip(), normalize_notion_id(q)) for q in (only_db_queries or []) if q and q.strip()]
    candidates: List[Dict[str, Any]] = []
    seen_db_ids: Set[str] = set()

    def _walk(node: Any, parent_path: str = "") -> None:
        if node is None:
            return
        if getattr(node, "_is_virtual_container", False):
            for ch in (getattr(node, "children", None) or []):
                _walk(ch, parent_path)
            return
        ntype = str(getattr(node, "node_type", "") or "")
        title = str(getattr(node, "title", "") or "(無題)")
        cur_path = f"{parent_path} / {title}" if parent_path else title
        if ntype == "database":
            raw_id = str(getattr(node, "id", "") or "")
            norm_id = normalize_notion_id(raw_id)
            if norm_id and norm_id not in seen_db_ids and mode_map.get(norm_id) not in SKIP_DB_MODES:
                matches_filter = True
                if q_list:
                    matches_filter = any(
                        (qid and qid == norm_id) or (qraw.casefold() in title.casefold())
                        for qraw, qid in q_list
                    )
                if matches_filter:
                    real_uuid_ids: Set[str] = set()
                    total_rows = 0
                    with_html_rows = 0
                    without_html_rows = 0
                    for ch in (getattr(node, "children", None) or []):
                        if getattr(ch, "node_type", "") != "database_row":
                            continue
                        total_rows += 1
                        r_norm = normalize_notion_id(getattr(ch, "id", "") or "")
                        if r_norm and _UUID_32_RE.match(r_norm):
                            real_uuid_ids.add(r_norm)
                        if getattr(ch, "_source_html_path", None) or getattr(ch, "_api_backfilled", False):
                            with_html_rows += 1
                        else:
                            without_html_rows += 1
                    if without_html_rows > 0:
                        seen_db_ids.add(norm_id)
                        candidates.append({
                            "db_id": raw_id,
                            "norm_id": norm_id,
                            "title": title,
                            "path": cur_path,
                            "total_rows": total_rows,
                            "with_html_rows": with_html_rows,
                            "without_html_rows": without_html_rows,
                            "real_uuid_ids": real_uuid_ids,
                        })
        for ch in (getattr(node, "children", None) or []):
            _walk(ch, cur_path)

    _walk(root_node)
    return candidates


def backfill_database_rows(
    db_cand: Dict[str, Any],
    backfill_dir: str,
    client: NotionBackfillClient,
    max_full_scan_rows: int = DEFAULT_MAX_FULL_SCAN_ROWS,
    dry_run: bool = False,
    fetch_comments: bool = False,
    show_progress: bool = False,
) -> Dict[str, Any]:
    """単一 DB の ZIP 未収録行を全件確定チェック＋ローカル永続キャッシュへ保存する（差分更新・中断再開対応）。"""
    db_norm_id = db_cand["norm_id"]
    db_dir = get_db_backfill_dir(backfill_dir, db_norm_id)
    meta_path = os.path.join(db_dir, "meta.json")
    rows_dir = os.path.join(db_dir, "rows")
    prev_meta = _read_json_safe(meta_path) or {}
    prev_rows_idx: Dict[str, Dict[str, Any]] = dict(prev_meta.get("rows") or {})

    db_t0 = time.monotonic()
    qres = client.query_database_rows(db_cand["db_id"], show_progress=show_progress)
    if qres["status"] != "ok":
        return {
            "db_id": db_cand["db_id"],
            "norm_id": db_norm_id,
            "title": db_cand["title"],
            "status": qres["status"],
            "http_status": qres.get("http_status"),
            "error": qres.get("error", ""),
            "api_row_count": 0,
            "missing_count": 0,
            "cached_unchanged": 0,
            "to_fetch_count": 0,
            "fetched_body_rows": 0,
            "fetched_empty_rows": 0,
            "error_rows": 0,
            "deleted_in_api": 0,
        }

    api_rows: List[Dict[str, Any]] = qres["rows"]
    api_id_set = {r["norm_id"] for r in api_rows}
    real_zip_ids: Set[str] = set(db_cand.get("real_uuid_ids") or set())
    missing_rows = [r for r in api_rows if r["norm_id"] not in real_zip_ids]

    cached_unchanged = 0
    to_fetch: List[Dict[str, Any]] = []
    for r in missing_rows:
        rn = r["norm_id"]
        prev_entry = prev_rows_idx.get(rn)
        if prev_entry and prev_entry.get("last_edited_time") == r.get("last_edited_time"):
            if prev_entry.get("has_body") is False or os.path.exists(os.path.join(rows_dir, f"{rn}.json")):
                cached_unchanged += 1
                continue
        to_fetch.append(r)

    deleted_ids = [
        rid for rid, rmeta in prev_rows_idx.items()
        if rid not in api_id_set and not rmeta.get("deleted_in_api")
    ]

    result: Dict[str, Any] = {
        "db_id": db_cand["db_id"],
        "norm_id": db_norm_id,
        "title": db_cand["title"],
        "status": "OK",
        "api_row_count": len(api_rows),
        "missing_count": len(missing_rows),
        "cached_unchanged": cached_unchanged,
        "to_fetch_count": len(to_fetch),
        "fetched_body_rows": 0,
        "fetched_empty_rows": 0,
        "error_rows": 0,
        "deleted_in_api": len(deleted_ids),
    }

    if max_full_scan_rows > 0 and len(to_fetch) > max_full_scan_rows:
        result["status"] = "DEFERRED_LARGE_DB"
        if not dry_run:
            meta_payload = {
                "version": BACKFILL_VERSION,
                "db_id": db_cand["db_id"],
                "norm_id": db_norm_id,
                "title": db_cand["title"],
                "status": "DEFERRED_LARGE_DB",
                "api_row_count": len(api_rows),
                "missing_count": len(missing_rows),
                "to_fetch_count": len(to_fetch),
                "synced_at": datetime.now(timezone.utc).isoformat(),
                "rows": prev_rows_idx,
            }
            _write_json_atomic(meta_path, meta_payload)
        return result

    if dry_run:
        result["status"] = "DRY_RUN"
        return result

    now_iso = datetime.now(timezone.utc).isoformat()
    meta_rows_idx = dict(prev_rows_idx)
    for rid in deleted_ids:
        meta_rows_idx[rid] = {**meta_rows_idx[rid], "deleted_in_api": True}

    def _save_meta(status_val: str = "OK") -> None:
        _write_json_atomic(
            meta_path,
            {
                "version": BACKFILL_VERSION,
                "db_id": db_cand["db_id"],
                "norm_id": db_norm_id,
                "title": db_cand["title"],
                "status": status_val,
                "api_row_count": len(api_rows),
                "missing_count": len(missing_rows),
                "synced_at": now_iso,
                "rows": meta_rows_idx,
            },
        )

    if to_fetch:
        os.makedirs(rows_dir, exist_ok=True)
        if show_progress:
            min_interval = getattr(client, "min_interval", 0.34) or 0.34
            est_sec = len(to_fetch) * max(min_interval, 0.33)
            print(
                f"    📥 本文確定チェック開始: 対象 {len(to_fetch)} 行 "
                f"(キャッシュ済={cached_unchanged}行, 最低目安≈{_fmt_duration(est_sec)})",
                flush=True,
            )
    elif show_progress:
        print(f"    ✅ 要取得行なし (キャッシュ済={cached_unchanged}行)", flush=True)
    fetch_t0 = time.monotonic()
    last_progress_ts = fetch_t0
    for idx, r in enumerate(to_fetch, start=1):
        rn = r["norm_id"]
        bres = client.fetch_block_children_recursive(r["id"])
        if bres.get("status") != "ok":
            result["error_rows"] += 1
            if show_progress:
                print(f"    ⚠️ [{idx}/{len(to_fetch)}] {r['title'] or rn[:8]}: {bres.get('status')} (HTTP {bres.get('http_status')})", flush=True)
            continue

        blocks = bres.get("blocks") or []
        has_body = bool(bres.get("has_body"))
        has_att = _blocks_contain_attachment(blocks) if has_body else False
        if has_body:
            comments = client.fetch_page_comments(r["id"]) if fetch_comments else []
            row_payload = {
                "id": r["id"],
                "norm_id": rn,
                "title": r["title"],
                "created_time": r.get("created_time") or "",
                "last_edited_time": r.get("last_edited_time") or "",
                "created_by": r.get("created_by"),
                "last_edited_by": r.get("last_edited_by"),
                "icon": r.get("icon"),
                "cover": r.get("cover"),
                "properties": r.get("properties") or {},
                "blocks": blocks,
                "comments": comments,
                "has_attachments": has_att,
                "fetched_at": now_iso,
            }
            _write_json_atomic(os.path.join(rows_dir, f"{rn}.json"), row_payload)
            result["fetched_body_rows"] += 1
        else:
            result["fetched_empty_rows"] += 1

        meta_rows_idx[rn] = {
            "id": r["id"],
            "title": r["title"],
            "last_edited_time": r.get("last_edited_time") or "",
            "has_body": has_body,
            "has_attachments": has_att,
            "deleted_in_api": False,
        }
        now_ts = time.monotonic()
        if idx % 20 == 0:
            _save_meta("IN_PROGRESS")
        if show_progress and (idx % 20 == 0 or (now_ts - last_progress_ts) >= 10.0 or idx == len(to_fetch)):
            elapsed = max(0.001, now_ts - fetch_t0)
            rate = idx / elapsed
            eta = (len(to_fetch) - idx) / rate if rate > 0 else 0.0
            print(
                f"    ⏳ [{idx}/{len(to_fetch)}] body={result['fetched_body_rows']} "
                f"empty={result['fetched_empty_rows']} err={result['error_rows']} | "
                f"経過={_fmt_duration(elapsed)} / ETA={_fmt_duration(eta)}",
                flush=True,
            )
            last_progress_ts = now_ts

    _save_meta("PARTIAL_ERROR" if result["error_rows"] else "OK")
    result["elapsed_sec"] = round(time.monotonic() - db_t0, 2)
    return result


def overlay_backfill_onto_tree(root_node: Any, backfill_dir: str) -> Dict[str, int]:
    """
    `api_backfill/` のローカルキャッシュを PageNode ツリーへオーバーレイする（API 呼び出しゼロ）。
    仮 ID (`{db_id}_row_N`) の行を正規化タイトルで照合し、実 UUID・本文ブロック・更新時刻を補完する。
    """
    stats = {"dbs_applied": 0, "rows_replaced_id": 0, "rows_hydrated_body": 0}
    dbs_dir = os.path.join(backfill_dir, "dbs")
    if not root_node or not os.path.isdir(dbs_dir):
        return stats

    def _walk(node: Any) -> None:
        if node is None:
            return
        if getattr(node, "node_type", "") == "database":
            db_norm = normalize_notion_id(getattr(node, "id", "") or "")
            db_dir = os.path.join(dbs_dir, db_norm) if db_norm else ""
            meta = _read_json_safe(os.path.join(db_dir, "meta.json")) if db_dir and os.path.isdir(db_dir) else None
            if meta and isinstance(meta.get("rows"), dict):
                rows_idx = meta["rows"]
                # タイトル -> 未使用の API キャッシュ行候補リスト
                by_title: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}
                for rn, rmeta in rows_idx.items():
                    if not isinstance(rmeta, dict) or rmeta.get("deleted_in_api"):
                        continue
                    tk = _norm_title_key(rmeta.get("title") or "")
                    if tk:
                        by_title.setdefault(tk, []).append((rn, rmeta))

                applied_any = False
                rows_dir = os.path.join(db_dir, "rows")
                for ch in (getattr(node, "children", None) or []):
                    if getattr(ch, "node_type", "") != "database_row":
                        continue
                    ch_id = str(getattr(ch, "id", "") or "")
                    ch_norm = normalize_notion_id(ch_id)
                    if ch_norm and _UUID_32_RE.match(ch_norm):
                        continue
                    tk = _norm_title_key(getattr(ch, "title", "") or "")
                    slot = by_title.get(tk)
                    if not slot:
                        continue
                    rn, rmeta = slot.pop(0)
                    ch.id = rmeta.get("id") or rn
                    ch.last_edited_time = rmeta.get("last_edited_time") or getattr(ch, "last_edited_time", None)
                    setattr(ch, "_api_backfilled", True)
                    stats["rows_replaced_id"] += 1
                    applied_any = True
                    if rmeta.get("has_body"):
                        r_payload = _read_json_safe(os.path.join(rows_dir, f"{rn}.json"))
                        if r_payload:
                            if not getattr(ch, "blocks", None):
                                ch.blocks = list(r_payload.get("blocks") or [])
                            if not getattr(ch, "comments", None) and r_payload.get("comments"):
                                ch.comments = list(r_payload.get("comments") or [])
                            if r_payload.get("last_edited_time"):
                                ch.last_edited_time = r_payload["last_edited_time"]
                            setattr(ch, "_api_backfill_has_attachments", bool(r_payload.get("has_attachments")))
                            stats["rows_hydrated_body"] += 1
                if applied_any:
                    stats["dbs_applied"] += 1
        for ch in (getattr(node, "children", None) or []):
            _walk(ch)

    _walk(root_node)
    return stats
