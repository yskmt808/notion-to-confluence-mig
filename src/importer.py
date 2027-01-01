"""
Confluence REST API (v1) を利用してページツリーを再現・作成・更新するモジュール。
"""

import base64
import contextlib
import hashlib
import html
import io
import itertools
import json
import logging
import math
import mimetypes
import os
import queue
import random
import re
import time
import unicodedata
import urllib.parse
import uuid
import concurrent.futures
import threading
import datetime
import ipaddress
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union
from PIL import Image
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import requests
from src.cancellation import MigrationCancelledException
from src.network_retry import (
    execute_with_dns_recovery as _shared_execute_with_dns_recovery,
    is_dns_resolution_error,
    sleep_cancelable as _sleep_cancelable,
)

_SESSION_RESET_HTTP_ERRORS = (
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.ContentDecodingError,
)
_TRANSIENT_HTTP_ERRORS = (
    requests.exceptions.SSLError,
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
) + _SESSION_RESET_HTTP_ERRORS
_TIMEOUT_CONNECT_ERRORS = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
)
_CONNECT_TIMEOUT_ERRORS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.ConnectTimeout,
)
_REQUEST_EXCEPTION_BASE = requests.exceptions.RequestException


def _execute_with_dns_recovery(
    req_fn: Any,
    *,
    action_desc: str = "",
    cancel_manager: Optional[Any] = None,
    on_dns_error: Optional[Any] = None,
    max_wait_sec: Optional[float] = None,
) -> Any:
    return _shared_execute_with_dns_recovery(
        req_fn,
        action_desc=action_desc or "Confluence API",
        cancel_manager=cancel_manager,
        on_dns_error=on_dns_error,
        max_wait_sec=max_wait_sec,
        sleep_fn=time.sleep,
        monotonic_fn=time.monotonic,
        logger_obj=logger,
    )
from src.extractor import (
    AGGREGATED_DETAIL_MAX_ROWS_PER_PAGE,
    PageNode,
    analyze_database_child_page_stats,
    classify_external_app_url,
    count_migratable_nodes,
    database_row_has_substantive_body,
    is_aggregatable_row_subpage,
    is_broken_or_placeholder_url,
    is_empty_database_row as _shared_is_empty_database_row,
    is_individual_child_pages_database,
    is_unsupported_page_element_block,
    normalize_db_title,
)
from src.converter import (
    NotionToConfluenceConverter,
    format_ri_page,
    make_aggregated_row_anchor_id,
    resolve_target_space_key,
    should_use_inline_card_for_link,
)
from src.checkpoint import CheckpointWriteError
from src.db_triage import (
    DEFAULT_STATIC_TABLE_MAX_COLS,
    DEFAULT_STATIC_TABLE_MAX_ROWS,
    apply_db_consolidations,
    collect_static_table_candidate_ids,
    resolve_db_migration_mode,
)
from src.title_rules import (
    DEFAULT_DUPLICATE_TITLE_THRESHOLD,
    DEFAULT_SEQUENTIAL_CONFLICT_LIMIT,
    clean_confluence_title,
    collect_tree_title_counts,
    format_id_suffixed_title,
    is_untitled_title_key,
    normalize_title_key,
)
from src.registry import (
    empty_registry,
    extract_space_key_from_url,
    load_external_registry_maps,
    load_registry_file,
    merge_nodes_into_registry,
    normalize_notion_id,
    save_registry_file,
)

logger = logging.getLogger(__name__)


AGGREGATED_DETAIL_MAX_ATTACHMENTS_PER_PAGE = 80


def _count_blocks_attachments(blocks: Any) -> int:
    """ブロック群（ネスト含む）に含まれる添付・画像メディア件数をカウントする。"""
    total = 0
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        if b.get("_attachment_filename") or ("_attachment_bytes" in b) or b.get("type") in ("image", "file", "pdf", "video", "audio"):
            total += 1
        if b.get("children_blocks"):
            total += _count_blocks_attachments(b["children_blocks"])
    return total


def _count_row_attachments(row_node: Any) -> int:
    """DB行および集約対象子ページ内の添付件数をカウントする。"""
    cnt = _count_blocks_attachments(getattr(row_node, "blocks", None))
    for sub in getattr(row_node, "_aggregated_subpages", None) or []:
        cnt += _count_row_attachments(sub)
    return cnt


def split_aggregated_rows_evenly(
    rows: List[PageNode],
    max_per_page: int = AGGREGATED_DETAIL_MAX_ROWS_PER_PAGE,
    max_attachments_per_page: int = AGGREGATED_DETAIL_MAX_ATTACHMENTS_PER_PAGE,
) -> List[List[PageNode]]:
    """本文ありDB行リストを、1ページあたり max_per_page 件以下かつ添付数上限以下で分割する。"""
    total = len(rows)
    if total == 0:
        return []
    if max_per_page <= 0 or total <= max_per_page:
        initial_chunks = [list(rows)]
    else:
        num_chunks = math.ceil(total / max_per_page)
        base_size, remainder = divmod(total, num_chunks)
        initial_chunks = []
        idx = 0
        for i in range(num_chunks):
            size = base_size + (1 if i < remainder else 0)
            initial_chunks.append(list(rows[idx : idx + size]))
            idx += size

    if max_attachments_per_page <= 0:
        return initial_chunks

    final_chunks: List[List[PageNode]] = []
    for chunk in initial_chunks:
        if len(chunk) <= 1:
            final_chunks.append(chunk)
            continue
        cur_sub: List[PageNode] = []
        cur_att = 0
        for r in chunk:
            r_att = _count_row_attachments(r)
            if cur_sub and (cur_att + r_att) > max_attachments_per_page:
                final_chunks.append(cur_sub)
                cur_sub = [r]
                cur_att = r_att
            else:
                cur_sub.append(r)
                cur_att += r_att
        if cur_sub:
            final_chunks.append(cur_sub)
    return final_chunks


MAX_CONFLUENCE_DB_CREATE_ROWS = 500
MAX_CONFLUENCE_DB_CREATE_CELLS = 7500
MAX_CONFLUENCE_DB_CREATE_VIEWS = 10
# Confluence Cloud Databases のタイトル上限は60文字未満（60文字以上で HTTP 400）
MAX_CONFLUENCE_DB_TITLE_LEN = 59


def _truncate_confluence_title(title: str, max_len: int) -> str:
    """Confluence タイトルを max_len 文字以内に安全に切り詰める（末尾 '...' 付与）。"""
    if not title or len(title) <= max_len:
        return title
    if max_len <= 3:
        return title[:max_len]
    return title[: max_len - 3] + "..."


def _split_database_csv_for_row_limit(
    csv_body: str,
    max_rows: int = MAX_CONFLUENCE_DB_CREATE_ROWS,
    max_cells: Optional[int] = MAX_CONFLUENCE_DB_CREATE_CELLS,
) -> Tuple[str, str, int]:
    """構造化CSVのデータ行数が max_rows または総セル数 (rows*cols) が max_cells を超える場合、
    上限内に収まる先頭行のみのDB作成CSVと、残り行のみのWebUI追記用CSVに分離する。
    """
    lines = (csv_body or "").splitlines()
    try:
        data_start = lines.index("<data>")
        data_end = lines.index("</data>", data_start + 1)
    except ValueError:
        return csv_body, "", 0
    if data_start + 1 >= data_end:
        return csv_body, "", 0
    header_line = lines[data_start + 1]
    data_rows = lines[data_start + 2 : data_end]
    row_count = len(data_rows)
    effective_max_rows = max_rows
    if max_cells and max_cells > 0:
        try:
            header_cols = next(csv.reader([header_line]), [])
        except Exception:
            header_cols = header_line.split(",")
        col_count = max(1, len(header_cols))
        effective_max_rows = min(effective_max_rows, max(1, max_cells // col_count))
    if row_count <= effective_max_rows:
        return csv_body, "", row_count

    head_rows = data_rows[:effective_max_rows]
    remaining_rows = data_rows[effective_max_rows:]
    head_csv_lines = lines[: data_start + 2] + head_rows + lines[data_end:]
    head_csv = "\n".join(head_csv_lines) + "\n"
    remaining_plain_csv = "\n".join([header_line] + remaining_rows) + "\n"
    return head_csv, remaining_plain_csv, row_count


def _extract_plain_csv_from_structured_db_csv(csv_body: str) -> Tuple[str, int]:
    """構造化DB CSV (<fields>/<views>/<data>) から <data> セクションのプレーンCSVとデータ行数を抽出する。"""
    lines = (csv_body or "").splitlines()
    try:
        data_start = lines.index("<data>")
        data_end = lines.index("</data>", data_start + 1)
    except ValueError:
        return csv_body or "", 0
    if data_start + 1 >= data_end:
        return "", 0
    plain_lines = lines[data_start + 1 : data_end]
    data_row_count = max(0, len(plain_lines) - 1)
    return "\n".join(plain_lines) + "\n", data_row_count

def _escape_db_csv_cell(val: Any) -> str:
    """Confluence Databases CSV メタデータ行の 1 セルを RFC 4180 形式で安全にエスケープする。"""
    s = re.sub(r"[\r\n]+", " ", str(val or "")).strip()
    if any(ch in s for ch in ',"'):
        return '"' + s.replace('"', '""') + '"'
    return s


def _quote_db_csv_expr(expr: Any) -> str:
    """add_filter / add_sort の式セルを常に RFC 4180 ダブルクォートで囲む。"""
    s = re.sub(r"[\r\n]+", " ", str(expr or ""))
    return '"' + s.replace('"', '""') + '"'


def _escape_db_expr_token(val: Any) -> str:
    """Confluence add_filter / add_sort 式内のシングルクォート囲みトークンを安全にエスケープする。
    実環境検証済み: SQL流の '' ではなくバックスラッシュエスケープ \\' が必要。"""
    s = re.sub(r"[\r\n]+", " ", str(val or ""))
    return s.replace("\\", "\\\\").replace("'", "\\'")


def _build_db_view_metadata_lines(
    view_name: str,
    layout: str,
    *,
    group_by: Optional[str] = None,
    filters: Optional[List[Dict[str, Any]]] = None,
    sorts: Optional[List[Dict[str, Any]]] = None,
    hidden_fields: Optional[List[str]] = None,
) -> List[str]:
    """Confluence Databases の単一ビュー用 <metadata> 行リスト（add_view / add_filter / add_sort）を生成する。"""
    v_cell = _escape_db_csv_cell(view_name)
    if layout == "board" and group_by:
        add_view_line = f"add_view,{v_cell},board,{_escape_db_csv_cell(group_by)}"
    elif hidden_fields:
        clean_hidden = [re.sub(r"[\r\n]+", " ", str(hf)).strip() for hf in hidden_fields if str(hf).strip()]
        if clean_hidden:
            add_view_line = f"add_view,{v_cell},{layout},,{_escape_db_csv_cell(','.join(clean_hidden))}"
        else:
            add_view_line = f"add_view,{v_cell},{layout}"
    else:
        add_view_line = f"add_view,{v_cell},{layout}"

    lines = [add_view_line]
    if filters:
        dedup_filters: List[Dict[str, Any]] = []
        seen_f: Set[Tuple[str, str, str]] = set()
        for f in filters:
            f_field = str(f.get("field") or "").strip()
            if not f_field:
                continue
            f_op = str(f.get("operator") or "=").strip()
            f_val = str(f.get("value") if f.get("value") is not None else "")
            fk = (f_field, f_op, f_val)
            if fk not in seen_f:
                seen_f.add(fk)
                dedup_filters.append({"field": f_field, "operator": f_op, "value": f_val})
        if dedup_filters:
            exprs = [
                f"['{_escape_db_expr_token(f['field'])}' {f['operator']} '{_escape_db_expr_token(f['value'])}']"
                for f in dedup_filters
            ]
            primary_cell = _escape_db_csv_cell(dedup_filters[0]["field"])
            lines.append(f"add_filter,{v_cell},{primary_cell},{_quote_db_csv_expr(','.join(exprs))}")

    if sorts:
        seen_sort_fields: Set[str] = set()
        for s in sorts:
            s_field = str(s.get("field") or "").strip()
            if not s_field or s_field in seen_sort_fields:
                continue
            seen_sort_fields.add(s_field)
            direction = "desc" if str(s.get("direction") or "asc").lower() == "desc" else "asc"
            expr = f"['{_escape_db_expr_token(s_field)}' {direction}]"
            lines.append(f"add_sort,{v_cell},{_escape_db_csv_cell(s_field)},{_quote_db_csv_expr(expr)}")
    return lines


ATTACHMENT_MIME_MAP = {
    ".pdf": "application/pdf",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".zip": "application/zip",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".mp4": "video/mp4",
}


def detect_attachment_mime_type(filename: str) -> str:
    """ファイル名から適切なMIMEタイプを判定する。"""
    ext = os.path.splitext(filename)[1].lower()
    if ext in ATTACHMENT_MIME_MAP:
        return ATTACHMENT_MIME_MAP[ext]
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


_DATA_URI_EXT_MAP = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "image/bmp": ".bmp",
    "image/x-icon": ".ico",
    "application/pdf": ".pdf",
    "video/mp4": ".mp4",
    "audio/mpeg": ".mp3",
    "text/plain": ".txt",
    "text/csv": ".csv",
}


def _decode_data_uri(url: str) -> Optional[Tuple[bytes, str, str]]:
    """data:<mime>[;base64],<payload> 形式のURIを (bytes, mime_type, ext) へデコードする。"""
    if not url or not isinstance(url, str):
        return None
    s = url.strip()
    if not s.lower().startswith("data:") or "," not in s:
        return None
    header, payload = s.split(",", 1)
    meta = header[5:].strip()
    parts = [p.strip() for p in meta.split(";") if p.strip()]
    mime_type = parts[0].lower() if parts and "/" in parts[0] else "application/octet-stream"
    is_base64 = any(p.lower() == "base64" for p in parts[1:] if parts)
    try:
        if is_base64:
            clean_b64 = re.sub(r"\s+", "", urllib.parse.unquote(payload))
            pad = len(clean_b64) % 4
            if pad:
                clean_b64 += "=" * (4 - pad)
            raw_bytes = base64.b64decode(clean_b64)
        else:
            raw_bytes = urllib.parse.unquote_to_bytes(payload)
    except Exception:
        return None
    if not raw_bytes:
        return None
    ext = _DATA_URI_EXT_MAP.get(mime_type) or (mimetypes.guess_extension(mime_type) or ".bin")
    if ext == ".jpe":
        ext = ".jpg"
    return raw_bytes, mime_type, ext


def _is_safe_external_url(url: str) -> bool:
    """外部URLの安全性（SSRF防止）を検証する。http/httpsスキームのみを許可し、ループバック・リンクローカル・プライベートIPを拒否する。"""
    if not url or not isinstance(url, str):
        return False
    if is_broken_or_placeholder_url(url, allow_notion_page_url=True):
        return False
    try:
        parsed = urllib.parse.urlparse(url.strip())
        if parsed.scheme not in ("http", "https"):
            return False
        hostname = (parsed.hostname or "").lower()
        if not hostname or hostname in ("localhost", "ip6-localhost", "ip6-loopback"):
            return False
        if hostname.endswith(".local") or hostname.endswith(".internal"):
            return False
        try:
            ip = ipaddress.ip_address(hostname)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                return False
        except ValueError:
            pass
        return True
    except Exception:
        return False



_CJK_MATPLOTLIB_FONTS = [
    "Hiragino Sans",
    "Hiragino Kaku Gothic ProN",
    "YuGothic",
    "Yu Gothic",
    "Noto Sans CJK JP",
    "IPAexGothic",
    "IPAPGothic",
    "TakaoGothic",
    "MS Gothic",
    "Meiryo",
    "AppleGothic",
]


def _prepare_matplotlib_latex_text(clean_expr: str) -> str:
    """日本語等の非ASCII文字を含むLaTeX式で、非ASCII部分だけを$...$の外に出してmatplotlibのmathtext欠損を防ぐ。"""
    if not any(ord(ch) > 127 for ch in clean_expr):
        return f"${clean_expr}$"

    # \text{日本語} / \mathrm{日本語} / \mbox{日本語} をプレーンセグメントとして展開
    normalized = re.sub(
        r"\\(?:text|mathrm|mbox)\{([^{}]*[^\x00-\x7f][^{}]*)\}",
        r"\1",
        clean_expr,
    )
    parts: List[str] = []
    for seg in re.split(r"([^\x00-\x7f]+)", normalized):
        if not seg:
            continue
        if any(ord(ch) > 127 for ch in seg):
            parts.append(seg)
        elif seg.strip():
            parts.append(f"${seg}$")
        else:
            parts.append(seg)
    return "".join(parts) or clean_expr


_MATPLOTLIB_LOCK = threading.Lock()


def render_latex_to_png(expr: str, dpi: int = 300, fontsize: int = 18) -> bytes:
    """LaTeX式をローカルPC上で完全オフラインで高解像度PNG画像にレンダリングする。
    情報セキュリティ要件に準拠し、外部サービスへの通信は一切行わない。"""
    # 式の前後の $ マークを除去（fig.text内でラップするため）
    clean_expr = expr.strip()
    if clean_expr.startswith("$$") and clean_expr.endswith("$$"):
        clean_expr = clean_expr[2:-2].strip()
    elif clean_expr.startswith("$") and clean_expr.endswith("$"):
        clean_expr = clean_expr[1:-1].strip()

    has_non_ascii = any(ord(ch) > 127 for ch in clean_expr)
    rendered_text = _prepare_matplotlib_latex_text(clean_expr)
    with _MATPLOTLIB_LOCK:
        if has_non_ascii:
            existing_sans = list(plt.rcParams.get("font.sans-serif") or [])
            plt.rcParams["font.sans-serif"] = _CJK_MATPLOTLIB_FONTS + [
                f for f in existing_sans if f not in _CJK_MATPLOTLIB_FONTS
            ]
        for candidate_text in (rendered_text, clean_expr):
            fig = plt.figure(figsize=(0.01, 0.01))
            try:
                fig.text(0, 0, candidate_text, fontsize=fontsize)
                buffer = io.BytesIO()
                fig.savefig(buffer, format="png", bbox_inches="tight", transparent=False, dpi=dpi, pad_inches=0.05)
                return buffer.getvalue()
            except Exception:
                if candidate_text == clean_expr:
                    raise
            finally:
                plt.close(fig)
    return b""


def _request_db_v2_with_retry(
    method: str,
    url: str,
    auth: Any = None,
    timeout: int = 30,
    max_retries: int = 4,
    http_client: Any = None,
    cancel_manager: Optional[Any] = None,
    on_dns_error: Optional[Any] = None,
    **kwargs,
) -> requests.Response:
    """
    Databases v2 GET/PUT 用リトライヘルパー。
    DNS名前解決エラーは回復待ちを継続し、Timeout / ConnectionError および 429 / 5xx は指数バックオフで再試行する。
    """
    m = method.upper()
    client = http_client if http_client is not None else requests
    fn = client.get if m == "GET" else client.put
    last_exc: Optional[Exception] = None
    for attempt in range(max_retries):
        try:
            res = _execute_with_dns_recovery(
                lambda: fn(url, auth=auth, timeout=timeout, **kwargs),
                action_desc=f"Databases v2 {m} {url}",
                cancel_manager=cancel_manager,
                on_dns_error=on_dns_error,
            )
            if res.status_code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                wait = min(8.0, 1.0 * (2 ** attempt))
                logger.warning(
                    f"Retrying Databases v2 {m} {url} (HTTP {res.status_code}, attempt {attempt + 1}/{max_retries}) in {wait:.1f}s..."
                )
                time.sleep(wait)
                continue
            return res
        except _TIMEOUT_CONNECT_ERRORS as e:
            last_exc = e
            if attempt < max_retries - 1:
                wait = min(8.0, 1.0 * (2 ** attempt))
                logger.warning(
                    f"Retrying Databases v2 {m} {url} after {type(e).__name__} (attempt {attempt + 1}/{max_retries}) in {wait:.1f}s: {e}"
                )
                time.sleep(wait)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"Unreachable retry failure for {m} {url}")


class ConfluenceClient:
    """Confluence Cloud REST API の直接ラッパー"""

    def __init__(
        self,
        base_url: str,
        username: str,
        token: str,
        web_url: Optional[str] = None,
        db_put_base_url: Optional[str] = None,
        db_put_auth: Optional[Tuple[str, str]] = None,
        cancel_manager: Optional[Any] = None,
    ):
        self.base_url = base_url.strip().rstrip("/")
        if not self.base_url.endswith("/wiki"):
            self.base_url = f"{self.base_url}/wiki"
        if web_url and str(web_url).strip():
            self.web_url = str(web_url).strip().rstrip("/")
            if not self.web_url.endswith("/wiki"):
                self.web_url = f"{self.web_url}/wiki"
        else:
            self.web_url = self.base_url
        self.auth = (username, token)
        if db_put_base_url and str(db_put_base_url).strip():
            self._db_put_base_url = str(db_put_base_url).strip().rstrip("/")
            if not self._db_put_base_url.endswith("/wiki"):
                self._db_put_base_url = f"{self._db_put_base_url}/wiki"
        else:
            self._db_put_base_url = self.base_url
        self._db_put_auth = db_put_auth if db_put_auth else self.auth
        self.headers = {"Content-Type": "application/json"}
        self._space_title_cache: Dict[Tuple[str, str, str], Optional[Dict[str, Any]]] = {}
        self._last_views_error_status: Dict[str, int] = {}
        self._last_attachment_error: Dict[str, str] = {}
        self._batch_view_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._batch_db_version_cache: Dict[str, int] = {}
        self._prefer_v2_content_read: bool = False
        self._prefer_v2_page_update: bool = False
        self._update_tls = threading.local()
        self._prefer_v2_page_create: bool = False
        self._prefer_v2_comment_create: bool = False
        self._prefer_v2_space_read: bool = False
        self._space_id_cache: Dict[str, str] = {}
        self._space_key_by_id_cache: Dict[str, str] = {}
        self._database_put_unsupported: bool = False
        self._thread_local = threading.local()
        self._page_attachments_cache: Dict[str, Dict[str, str]] = {}
        self._known_empty_attachment_pages: Set[str] = set()
        self._cache_lock = threading.Lock()
        self._rate_limit_lock = threading.Lock()
        self._rate_limit_until: float = 0.0
        self._cancel_manager = cancel_manager

    def _reset_thread_session(self) -> None:
        """DNS/接続異常発生時にスレッドローカル Session のコネクションプールをリセットする。"""
        sess = getattr(self._thread_local, "session", None)
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass

    @staticmethod
    def _parse_retry_after_seconds(res: Any, default_wait: float, max_wait: float = 60.0) -> float:
        """レスポンスの Retry-After ヘッダを解釈し、安全な待機秒数へ正規化する。"""
        wait_sec = float(default_wait)
        res_headers = getattr(res, "headers", None)
        raw_ra = res_headers.get("Retry-After") if hasattr(res_headers, "get") else None
        if isinstance(raw_ra, (int, float, str)):
            try:
                wait_sec = max(wait_sec, float(str(raw_ra).strip()))
            except (TypeError, ValueError):
                pass
        return min(float(max_wait), max(0.0, wait_sec))

    def _sleep_with_rate_limit(self, wait_sec: float, is_rate_limit: bool = False) -> None:
        """待機を実行し、HTTP 429 時は全ワーカー共通のクールダウン時刻を更新する。"""
        delay = max(0.0, float(wait_sec))
        target_until = 0.0
        if is_rate_limit and delay > 0:
            target_until = time.monotonic() + delay
            with self._rate_limit_lock:
                if target_until > self._rate_limit_until:
                    self._rate_limit_until = target_until
        if delay <= 0:
            return
        t_before = time.monotonic()
        time.sleep(delay)
        t_after = time.monotonic()
        # テスト等で time.sleep がモックされている場合、共有クールダウンが残って後続呼び出しが空回りしないよう解除
        if is_rate_limit and (t_after - t_before) < (delay * 0.5):
            with self._rate_limit_lock:
                if self._rate_limit_until <= target_until + 0.01:
                    self._rate_limit_until = t_after

    def _wait_for_rate_limit_cooldown(self) -> None:
        """他スレッドが HTTP 429 を受けた直後の共有クールダウン中であれば待機する。"""
        with self._rate_limit_lock:
            rem = self._rate_limit_until - time.monotonic()
        if rem > 0.01:
            sleep_for = min(rem, 60.0) + random.uniform(0.05, 0.25)
            t_before = time.monotonic()
            time.sleep(sleep_for)
            t_after = time.monotonic()
            if (t_after - t_before) < (sleep_for * 0.5):
                with self._rate_limit_lock:
                    self._rate_limit_until = t_after

    def _http_request(self, method: str, url: str, *, action: str = "", **kwargs):
        """self._http() 経由の HTTP 呼び出しを共有レート制限待機＋DNS 回復待ち付きで実行する。"""
        self._wait_for_rate_limit_cooldown()
        m_low = method.lower()
        return _execute_with_dns_recovery(
            lambda: getattr(self._http(), m_low)(url, **kwargs),
            action_desc=action or f"{method.upper()} {url}",
            cancel_manager=getattr(self, "_cancel_manager", None),
            on_dns_error=self._reset_thread_session,
        )

    def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        action: str = "",
        retryable_statuses: Tuple[int, ...] = (429, 500, 502, 503, 504),
        max_retries: int = 4,
        **kwargs,
    ):
        """self._http_request() に 429/5xx ステータスおよび一時的通信例外の指数バックオフリトライを付加する。"""
        attempts = max(1, int(max_retries))
        for attempt in range(attempts):
            try:
                res = self._http_request(method, url, action=action, **kwargs)
            except _TRANSIENT_HTTP_ERRORS as e:
                if attempt < attempts - 1:
                    if isinstance(e, _SESSION_RESET_HTTP_ERRORS):
                        self._reset_thread_session()
                    backoff = min(15.0, (2 ** attempt) + random.uniform(0.5, 1.5))
                    logger.warning(
                        f"[{type(e).__name__}] Retrying {action or url} "
                        f"(attempt {attempt + 1}/{attempts}) after {backoff:.2f}s: {e}"
                    )
                    self._sleep_with_rate_limit(backoff, is_rate_limit=False)
                    continue
                raise
            if res.status_code in retryable_statuses and attempt < attempts - 1:
                is_429 = (res.status_code == 429)
                default_wait = min(30.0 if is_429 else 15.0, (2 ** attempt) + random.uniform(0.5, 1.5))
                backoff = self._parse_retry_after_seconds(res, default_wait) if is_429 else default_wait
                logger.warning(
                    f"[HTTP {res.status_code}] Retrying {action or url} "
                    f"(attempt {attempt + 1}/{attempts}) after {backoff:.2f}s..."
                )
                self._sleep_with_rate_limit(backoff, is_rate_limit=is_429)
                continue
            return res

    def _http(self):
        """スレッドローカルな requests.Session を返し、TLS/TCPコネクションを再利用する（モック時は requests を返す）。"""
        if (
            not isinstance(getattr(requests, "Session", None), type)
            or hasattr(requests.get, "assert_called")
            or hasattr(requests.post, "assert_called")
            or hasattr(requests.put, "assert_called")
            or hasattr(requests.delete, "assert_called")
        ):
            return requests
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            self._thread_local.session = sess
        return sess

    def _set_last_lookup_error(self, had_error: bool) -> None:
        """直前の検索/存在確認API呼び出しで一時エラー（非404エラーや例外）が発生したかをスレッドローカルに記録する。"""
        self._thread_local.last_lookup_error = bool(had_error)

    def had_last_lookup_error(self) -> bool:
        """直前の検索/存在確認API呼び出しでエラーが発生したかを返す。"""
        return bool(getattr(self._thread_local, "last_lookup_error", False))

    def mark_page_attachments_empty(self, page_id: str) -> None:
        """新規作成直後のページについて既存添付ファイルが0件であることを軽量 Set に登録する。"""
        if not page_id:
            return
        pid = str(page_id)
        with self._cache_lock:
            if not hasattr(self, "_known_empty_attachment_pages"):
                self._known_empty_attachment_pages = set()
            self._known_empty_attachment_pages.add(pid)
            self._page_attachments_cache.pop(pid, None)

    def prefetch_page_attachments_map(self, page_id: str) -> Dict[str, str]:
        """既存ページの添付ファイル一覧を1回だけ取得し {filename: attachment_id} マップをキャッシュする。"""
        pid = str(page_id)
        with self._cache_lock:
            if hasattr(self, "_known_empty_attachment_pages") and pid in self._known_empty_attachment_pages:
                return {}
            if pid in self._page_attachments_cache:
                return self._page_attachments_cache[pid]
        att_map: Dict[str, str] = {}
        for att in self.get_page_attachments(pid):
            if isinstance(att, dict) and att.get("title") and att.get("id"):
                att_map[str(att["title"])] = str(att["id"])
        with self._cache_lock:
            if len(self._page_attachments_cache) >= 2000:
                self._page_attachments_cache.pop(next(iter(self._page_attachments_cache)), None)
            self._page_attachments_cache[pid] = att_map
        return att_map

    def clear_page_attachments_cache(self, page_id: str) -> None:
        """ページ単位の添付キャッシュを解放する。"""
        pid = str(page_id)
        with self._cache_lock:
            if hasattr(self, "_known_empty_attachment_pages"):
                self._known_empty_attachment_pages.discard(pid)
            self._page_attachments_cache.pop(pid, None)

    @contextlib.contextmanager
    def batch_view_context(self, database_id: str, existing_views: List[Dict[str, Any]]):
        """同一DBへの連続ビュー作成時に、取得済みビュー一覧・DBバージョンを共有して重複GETを省くコンテキスト。"""
        did = str(database_id)
        with self._cache_lock:
            self._batch_view_cache[did] = list(existing_views or [])
        try:
            yield
        finally:
            with self._cache_lock:
                self._batch_view_cache.pop(did, None)
                self._batch_db_version_cache.pop(did, None)

    def _resolve_next_link(self, next_link: str) -> str:
        """ページネーションの _links.next を base_url (/ex/confluence/{cloudId}/wiki 等) を保ったまま解決する。"""
        if next_link.startswith(("http://", "https://")):
            return next_link
        base = self.base_url.rstrip("/")
        if base.endswith("/wiki"):
            if next_link.startswith("/wiki/"):
                return f"{base}{next_link[len('/wiki'):]}"
            if next_link.startswith(("/rest/", "/api/")):
                return f"{base}{next_link}"
        return urllib.parse.urljoin(self.base_url, next_link)

    @staticmethod
    def _sanitize_query_title(title: str) -> str:
        """クエリパラメータ・CQL用に改行・制御文字を除去し255文字以内に安全に切り詰める。"""
        cleaned = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", str(title or "")).strip()
        if len(cleaned) > 255:
            cleaned = cleaned[:252] + "..."
        return cleaned

    @staticmethod
    def _cap_cql_search_term(term: str, max_encoded_len: int = 600) -> str:
        """CQLの title ~ '...' 用にURLエンコード後の長さが過大にならないよう安全に切り詰める。"""
        s = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", str(term or "")).strip()
        if not s:
            return s
        while s and len(urllib.parse.quote(s, safe="")) > max_encoded_len:
            s = s[: max(1, int(len(s) * 0.75))].rstrip()
            if len(s) <= 1:
                break
        return s

    def _get_with_transient_retry(self, url: str, params: Dict[str, Any], timeout: int = 30, max_attempts: int = 3):
        """一時的な SSL/接続エラー時に短いバックオフで再試行する GET ヘルパー。"""
        for attempt in range(max_attempts):
            try:
                return self._http_request("get", url, action=f"GET {url}", params=params, auth=self.auth, timeout=timeout)
            except _TRANSIENT_HTTP_ERRORS as e:
                if attempt < max_attempts - 1:
                    if isinstance(e, _SESSION_RESET_HTTP_ERRORS):
                        self._reset_thread_session()
                    wait_s = 0.5 * (2 ** attempt)
                    logger.warning(
                        f"Transient HTTP/SSL error on GET {url} (attempt {attempt + 1}/{max_attempts}): {e}; retrying in {wait_s:.1f}s..."
                    )
                    time.sleep(wait_s)
                    continue
                raise

    @staticmethod
    def _normalize_v2_page_response(v2_data: Dict[str, Any], fallback_id: str = "") -> Dict[str, Any]:
        """Confluence REST API v2 ページレスポンスを v1 互換の dict 構造へ正規化する。"""
        parent_id = v2_data.get("parentId")
        storage_val = ((v2_data.get("body") or {}).get("storage") or {}).get("value", "")
        pid = str(v2_data.get("id") or fallback_id)
        space_obj: Dict[str, Any] = {"id": v2_data.get("spaceId", "")}
        links = v2_data.get("_links") if isinstance(v2_data.get("_links"), dict) else None
        if links:
            inferred_sk = extract_space_key_from_url(links.get("webui"))
            if inferred_sk:
                space_obj["key"] = inferred_sk
        out: Dict[str, Any] = {
            "id": pid,
            "title": v2_data.get("title", ""),
            "version": v2_data.get("version") or {"number": 1},
            "ancestors": [{"id": str(parent_id)}] if parent_id else [],
            "body": {
                "storage": {"value": storage_val},
                "view": {"value": ""},
            },
            "space": space_obj,
        }
        if links is not None:
            out["_links"] = links
        return out

    def _get_page_by_title_v2(
        self, space_key: str, title: str, title_prefix: str = "", use_cache: bool = False
    ) -> Optional[Dict[str, Any]]:
        self._set_last_lookup_error(False)
        cache_key = (space_key, "page", title, title_prefix)
        space_id = self._get_space_id_cached(space_key)
        if not space_id:
            self._set_last_lookup_error(True)
            return None
        v2_url = f"{self.base_url}/api/v2/pages"
        candidates = [self._sanitize_query_title(title)]
        if title_prefix and not title.startswith(title_prefix):
            candidates.append(self._sanitize_query_title(f"{title_prefix}{title}"))
        had_error = False
        for cand_title in candidates:
            try:
                v2_res = self._get_with_transient_retry(
                    v2_url,
                    params={"space-id": space_id, "title": cand_title, "status": "current", "limit": 10},
                    timeout=30,
                )
                if v2_res.status_code == 200:
                    results = (v2_res.json() or {}).get("results") or []
                    if results:
                        norm = self._normalize_v2_page_response(results[0])
                        if use_cache:
                            with self._cache_lock:
                                self._space_title_cache[cache_key] = norm
                        return norm
                elif v2_res.status_code != 404:
                    had_error = True
            except Exception as e:
                had_error = True
                logger.warning(f"v2 page lookup failed for [{cand_title[:80]}]: {e}")
        self._set_last_lookup_error(had_error)
        if use_cache and not had_error:
            with self._cache_lock:
                self._space_title_cache[cache_key] = None
        return None

    def get_page_by_title(
        self, space_key: str, title: str, title_prefix: str = "", cql_fallback: bool = False, use_cache: bool = False
    ) -> Optional[Dict[str, Any]]:
        self._set_last_lookup_error(False)
        cache_key = (space_key, "page", title, title_prefix)
        if use_cache:
            with self._cache_lock:
                if cache_key in self._space_title_cache:
                    return self._space_title_cache[cache_key]
        if self._prefer_v2_content_read:
            return self._get_page_by_title_v2(space_key, title, title_prefix=title_prefix, use_cache=use_cache)

        title = self._sanitize_query_title(title)
        url = f"{self.base_url}/rest/api/content"
        params = {
            "spaceKey": space_key,
            "title": title,
            "expand": "version,ancestors",
        }
        had_error = False
        try:
            res = self._get_with_transient_retry(url, params=params, timeout=30)
            if res.status_code == 200:
                results = res.json().get("results", [])
                if results:
                    if use_cache:
                        with self._cache_lock:
                            self._space_title_cache[cache_key] = results[0]
                    return results[0]
            elif res.status_code in (401, 403, 410):
                self._prefer_v2_content_read = True
                return self._get_page_by_title_v2(space_key, title, title_prefix=title_prefix, use_cache=use_cache)
            elif res.status_code != 404:
                had_error = True
        except Exception as e:
            had_error = True
            logger.warning(f"Page lookup failed for [{title[:80]}]: {e}")

        # title_prefix がある場合のフォールバック検索
        if title_prefix and not title.startswith(title_prefix):
            prefixed = self._sanitize_query_title(f"{title_prefix}{title}")
            try:
                res_pref = self._get_with_transient_retry(
                    url,
                    params={"spaceKey": space_key, "title": prefixed, "expand": "version,ancestors"},
                    timeout=30,
                )
                if res_pref.status_code == 200:
                    results_pref = res_pref.json().get("results", [])
                    if results_pref:
                        if use_cache:
                            with self._cache_lock:
                                self._space_title_cache[cache_key] = results_pref[0]
                        return results_pref[0]
                elif res_pref.status_code != 404:
                    had_error = True
            except Exception as e:
                had_error = True
                logger.warning(f"Prefixed page lookup failed for [{prefixed[:80]}]: {e}")

        # CQLによる柔軟なタイトル検索フォールバック (オプトイン)
        if cql_fallback:
            cql_term = self._cap_cql_search_term(title)
            safe_title = cql_term.replace('\\', '\\\\').replace('"', '\\"')
            safe_space = space_key.replace('\\', '\\\\').replace('"', '\\"')
            cql = f'type = page AND space = "{safe_space}" AND title ~ "{safe_title}"'
            try:
                cql_url = f"{self.base_url}/rest/api/content/search"
                cql_res = self._get_with_transient_retry(cql_url, params={"cql": cql}, timeout=30)
                if cql_res.status_code == 200:
                    results = cql_res.json().get("results", [])
                    norm_target = normalize_db_title(title)
                    expected_trunc = title[:252] + "..." if len(title) > 255 else title
                    for r in results:
                        r_title = r.get("title", "")
                        if r_title == title or r_title == expected_trunc:
                            if use_cache:
                                with self._cache_lock:
                                    self._space_title_cache[cache_key] = r
                            return r
                        if norm_target and normalize_db_title(r_title) == norm_target:
                            if use_cache:
                                with self._cache_lock:
                                    self._space_title_cache[cache_key] = r
                            return r
                        if title_prefix:
                            norm_pref = normalize_db_title(f"{title_prefix}{title}")
                            if norm_pref and normalize_db_title(r_title) == norm_pref:
                                if use_cache:
                                    with self._cache_lock:
                                        self._space_title_cache[cache_key] = r
                                return r
                elif cql_res.status_code != 404:
                    had_error = True
            except Exception as e:
                had_error = True
                logger.debug(f"CQL page search error for [{title}]: {e}")

        self._set_last_lookup_error(had_error)
        if use_cache and not had_error:
            with self._cache_lock:
                self._space_title_cache[cache_key] = None
        return None

    def _get_page_by_id_v2(self, page_id: str, expand: str = "version,ancestors") -> Optional[Dict[str, Any]]:
        self._set_last_lookup_error(False)
        v2_url = f"{self.base_url}/api/v2/pages/{page_id}"
        v2_params = {"body-format": "storage"} if "body.storage" in (expand or "") else {}
        try:
            v2_res = self._request_with_retry(
                "get",
                v2_url,
                action=f"get_page_v2({page_id})",
                retryable_statuses=(429, 500, 502, 503, 504),
                max_retries=6,
                params=v2_params,
                auth=self.auth,
                timeout=30,
            )
            if v2_res.status_code == 200:
                v2_data = v2_res.json() or {}
                out = self._normalize_v2_page_response(v2_data, fallback_id=page_id)
                space_obj = out.get("space")
                if isinstance(space_obj, dict) and not space_obj.get("key"):
                    sid = str(space_obj.get("id") or "").strip()
                    if sid:
                        resolved_sk = self._get_space_key_by_id_cached(sid)
                        if resolved_sk:
                            space_obj["key"] = resolved_sk
                return out
            if v2_res.status_code != 404:
                self._set_last_lookup_error(True)
                logger.warning(f"Failed to get page {page_id} via v2: HTTP {v2_res.status_code}")
        except Exception as e:
            self._set_last_lookup_error(True)
            logger.warning(f"Exception getting page {page_id} via v2: {e}")
        return None

    def get_page_by_id(self, page_id: str, expand: str = "version,ancestors") -> Optional[Dict[str, Any]]:
        self._set_last_lookup_error(False)
        if self._prefer_v2_content_read:
            return self._get_page_by_id_v2(page_id, expand=expand)
        url = f"{self.base_url}/rest/api/content/{page_id}"
        params = {"expand": expand}
        retryable_statuses = (429, 500, 502, 503, 504)
        max_attempts = 6
        for attempt in range(max_attempts):
            try:
                res = self._http_request(
                    "get", url, action=f"get_page_by_id({page_id})", params=params, auth=self.auth, timeout=30
                )
                if res.status_code == 200:
                    return res.json()
                if res.status_code in retryable_statuses and attempt < max_attempts - 1:
                    is_429 = (res.status_code == 429)
                    wait_sec = 1.0 * (2 ** min(attempt, 4))
                    if is_429:
                        wait_sec = self._parse_retry_after_seconds(res, wait_sec)
                    logger.warning(f"Retrying get_page_by_id({page_id}) due to HTTP {res.status_code} (attempt {attempt + 1}/{max_attempts})...")
                    self._sleep_with_rate_limit(wait_sec, is_rate_limit=is_429)
                    continue
                if res.status_code in (401, 403, 410):
                    # スコープ付きAPIトークンや v1 廃止(410)の場合、以降は v2 を優先し /api/v2/pages/{id} へフォールバック
                    self._prefer_v2_content_read = True
                    return self._get_page_by_id_v2(page_id, expand=expand)
                if res.status_code != 404:
                    self._set_last_lookup_error(True)
                    logger.warning(f"Failed to get page {page_id}: HTTP {res.status_code}")
                return None
            except Exception as e:
                if attempt < max_attempts - 1:
                    self._sleep_with_rate_limit(1.0 * (2 ** min(attempt, 4)), is_rate_limit=False)
                    continue
                self._set_last_lookup_error(True)
                logger.warning(f"Exception getting page {page_id}: {e}")
                return None
        self._set_last_lookup_error(True)
        return None

    def get_database_by_id(self, database_id: str) -> Optional[Dict[str, Any]]:
        """Confluence Databases (v2) を ID から取得する。存在しない場合は None を返す。"""
        self._set_last_lookup_error(False)
        url = f"{self.base_url}/api/v2/databases/{database_id}"
        url_v1 = f"{self.base_url}/rest/api/content/{database_id}"
        retryable_statuses = (429, 500, 502, 503, 504)
        max_attempts = 6
        for attempt in range(max_attempts):
            try:
                res = self._http_request("get", url, action=f"get_database_by_id({database_id})", auth=self.auth, timeout=30)
                if res.status_code == 200:
                    return res.json()
                if res.status_code in retryable_statuses and attempt < max_attempts - 1:
                    is_429 = (res.status_code == 429)
                    wait_sec = self._parse_retry_after_seconds(res, 1.0 * (2 ** min(attempt, 4))) if is_429 else (1.0 * (2 ** min(attempt, 4)))
                    self._sleep_with_rate_limit(wait_sec, is_rate_limit=is_429)
                    continue
                if res.status_code in retryable_statuses:
                    self._set_last_lookup_error(True)
                    return None
                # v1 content API でもフォールバック確認
                res_v1 = self._http_request("get", url_v1, action=f"get_database_by_id_v1({database_id})", auth=self.auth, timeout=30)
                if res_v1.status_code == 200:
                    return res_v1.json()
                if res_v1.status_code in retryable_statuses and attempt < max_attempts - 1:
                    is_429 = (res_v1.status_code == 429)
                    wait_sec = self._parse_retry_after_seconds(res_v1, 1.0 * (2 ** min(attempt, 4))) if is_429 else (1.0 * (2 ** min(attempt, 4)))
                    self._sleep_with_rate_limit(wait_sec, is_rate_limit=is_429)
                    continue
                if res.status_code != 404 and res_v1.status_code != 404:
                    self._set_last_lookup_error(True)
                return None
            except Exception as e:
                if attempt < max_attempts - 1:
                    self._sleep_with_rate_limit(1.0 * (2 ** min(attempt, 4)), is_rate_limit=False)
                    continue
                self._set_last_lookup_error(True)
                logger.warning(f"Error checking database {database_id} existence: {e}")
                return None
        self._set_last_lookup_error(True)
        return None

    def _get_page_attachments_v2(self, page_id: str) -> List[Dict[str, Any]]:
        v2_att_url: Optional[str] = f"{self.base_url}/api/v2/pages/{page_id}/attachments"
        all_results: List[Dict[str, Any]] = []
        v2_first = True
        v2_visited: Set[str] = set()
        try:
            for _ in range(50):
                if not v2_att_url or v2_att_url in v2_visited:
                    break
                v2_visited.add(v2_att_url)
                v2_res = (
                    self._http_request(
                        "get", v2_att_url, action=f"get_attachments_v2({page_id})", params={"limit": 100}, auth=self.auth, timeout=30
                    )
                    if v2_first
                    else self._http_request(
                        "get", v2_att_url, action=f"get_attachments_v2({page_id})", auth=self.auth, timeout=30
                    )
                )
                v2_first = False
                if v2_res.status_code != 200:
                    break
                v2_data = v2_res.json() or {}
                v2_rows = v2_data.get("results") or []
                if isinstance(v2_rows, list):
                    all_results.extend(v2_rows)
                v2_next = (v2_data.get("_links") or {}).get("next")
                if v2_next and v2_rows:
                    v2_att_url = self._resolve_next_link(v2_next)
                else:
                    v2_att_url = None
        except Exception as e:
            logger.warning(f"Error fetching page attachments via v2 for {page_id}: {e}")
        return all_results

    def get_page_attachments(self, page_id: str) -> List[Dict[str, Any]]:
        """指定されたConfluenceページの添付ファイル一覧をページネーション対応で全件取得する。"""
        if self._prefer_v2_content_read:
            return self._get_page_attachments_v2(page_id)
        base_att_url = f"{self.base_url}/rest/api/content/{page_id}/child/attachment"
        all_results: List[Dict[str, Any]] = []
        next_url: Optional[str] = base_att_url
        visited_urls: Set[str] = set()
        is_first = True
        try:
            for _ in range(50):
                if not next_url or next_url in visited_urls:
                    break
                visited_urls.add(next_url)
                if is_first:
                    res = self._http_request(
                        "get", next_url, action=f"get_attachments({page_id})", params={"limit": 100}, auth=self.auth, timeout=30
                    )
                    is_first = False
                else:
                    res = self._http_request(
                        "get", next_url, action=f"get_attachments({page_id})", auth=self.auth, timeout=30
                    )
                if res.status_code in (401, 403, 410) and not all_results and next_url == base_att_url:
                    # スコープ付きトークンや v1 廃止(410)の場合、以降は v2 を優先し /api/v2/pages/{id}/attachments へ切り替え
                    self._prefer_v2_content_read = True
                    return self._get_page_attachments_v2(page_id)
                if res.status_code != 200:
                    break
                data = res.json() or {}
                page_results = data.get("results") or []
                if not isinstance(page_results, list):
                    page_results = []
                all_results.extend(page_results)
                next_link = (data.get("_links") or {}).get("next")
                if next_link and page_results:
                    next_url = self._resolve_next_link(next_link)
                else:
                    next_url = None
        except Exception as e:
            logger.warning(f"Failed to get attachments for page {page_id}: {e}")
        return all_results

    def move_page_position(self, page_id: str, position: str, target_id: str) -> bool:
        """ページをターゲットページに対して相対配置（before / after / append）で並び替える。"""
        url = f"{self.base_url}/rest/api/content/{page_id}/move/{position}/{target_id}"
        try:
            res = self._http_request("put", url, action=f"move_page({page_id})", auth=self.auth, timeout=15)
            return res.ok
        except Exception as e:
            logger.warning(f"Failed to move page {page_id} {position} {target_id}: {e}")
            return False

    def _create_page_v2(
        self,
        space_key: str,
        title: str,
        body: str,
        parent_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Confluence REST API v2 (POST /api/v2/pages) でページを作成する。"""
        space_id = self._get_space_id_cached(space_key)
        if not space_id:
            err_msg = f"Failed to create page [{title}] via v2: could not resolve Space ID for '{space_key}'"
            logger.error(err_msg)
            raise RuntimeError(err_msg)
        url = f"{self.base_url}/api/v2/pages"
        payload: Dict[str, Any] = {
            "spaceId": str(space_id),
            "status": "current",
            "title": title,
            "body": {
                "representation": "storage",
                "value": body,
            },
        }
        if parent_id:
            payload["parentId"] = str(parent_id)

        max_retries = 6
        for attempt in range(max_retries):
            try:
                res = self._http_request(
                    "post", url, action=f"create_page_v2([{title}])", json=payload, auth=self.auth, headers=self.headers, timeout=30
                )
            except _CONNECT_TIMEOUT_ERRORS as e:
                if attempt < max_retries - 1:
                    backoff = (2 ** min(attempt, 4)) + random.uniform(0.3, 1.0)
                    logger.warning(
                        f"[Network/DNS] Retrying create_page_v2 for [{title}] under parent {parent_id} "
                        f"(attempt {attempt + 1}/{max_retries}) after {backoff:.2f}s: {e}"
                    )
                    self._sleep_with_rate_limit(backoff, is_rate_limit=False)
                    continue
                raise
            if res.status_code in (200, 201):
                return res.json()
            elif res.status_code in (409, 429, 500, 502, 503, 504) and attempt < max_retries - 1:
                is_429 = (res.status_code == 429)
                default_wait = min(30.0 if is_429 else 15.0, (2 ** min(attempt, 4)) + random.uniform(0.5, 1.5))
                backoff = self._parse_retry_after_seconds(res, default_wait) if is_429 else default_wait
                tag = "409 Conflict" if res.status_code == 409 else f"HTTP {res.status_code}"
                logger.warning(
                    f"[{tag}] Retrying create_page_v2 for [{title}] under parent {parent_id} "
                    f"(attempt {attempt + 1}/{max_retries}) after {backoff:.2f}s..."
                )
                self._sleep_with_rate_limit(backoff, is_rate_limit=is_429)
                continue
            else:
                err_msg = f"Failed to create page [{title}] under parent {parent_id} via v2: {res.status_code} - {res.text}"
                logger.error(err_msg)
                raise RuntimeError(err_msg)

    def create_page(
        self,
        space_key: str,
        title: str,
        body: str,
        parent_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if title and len(title) > 255:
            title = title[:252] + "..."
        if self._prefer_v2_page_create:
            return self._create_page_v2(space_key, title, body, parent_id=parent_id)
        url = f"{self.base_url}/rest/api/content"
        payload = {
            "type": "page",
            "title": title,
            "space": {"key": space_key},
            "body": {
                "storage": {
                    "value": body,
                    "representation": "storage",
                }
            },
        }
        if parent_id:
            payload["ancestors"] = [{"id": str(parent_id)}]

        max_retries = 6
        for attempt in range(max_retries):
            try:
                res = self._http_request(
                    "post", url, action=f"create_page([{title}])", json=payload, auth=self.auth, headers=self.headers, timeout=30
                )
            except _CONNECT_TIMEOUT_ERRORS as e:
                if attempt < max_retries - 1:
                    backoff = (2 ** min(attempt, 4)) + random.uniform(0.3, 1.0)
                    logger.warning(
                        f"[Network/DNS] Retrying create_page for [{title}] under parent {parent_id} "
                        f"(attempt {attempt + 1}/{max_retries}) after {backoff:.2f}s: {e}"
                    )
                    self._sleep_with_rate_limit(backoff, is_rate_limit=False)
                    continue
                raise
            if res.status_code in (200, 201):
                return res.json()
            elif res.status_code in (401, 403, 410):
                self._prefer_v2_page_create = True
                logger.warning(
                    f"[HTTP {res.status_code}] v1 create_page endpoint unavailable for [{title}]; "
                    "switching to REST API v2 (/api/v2/pages)."
                )
                return self._create_page_v2(space_key, title, body, parent_id=parent_id)
            elif res.status_code in (409, 429, 500, 502, 503, 504) and attempt < max_retries - 1:
                # 409 Conflict / 429 / 5xx: ジッター付き指数バックオフで再試行
                is_429 = (res.status_code == 429)
                default_wait = min(30.0 if is_429 else 15.0, (2 ** min(attempt, 4)) + random.uniform(0.5, 1.5))
                backoff = self._parse_retry_after_seconds(res, default_wait) if is_429 else default_wait
                tag = "409 Conflict" if res.status_code == 409 else f"HTTP {res.status_code}"
                logger.warning(
                    f"[{tag}] Retrying create_page for [{title}] under parent {parent_id} "
                    f"(attempt {attempt + 1}/{max_retries}) after {backoff:.2f}s..."
                )
                self._sleep_with_rate_limit(backoff, is_rate_limit=is_429)
                continue
            else:
                err_msg = f"Failed to create page [{title}] under parent {parent_id}: {res.status_code} - {res.text}"
                logger.error(err_msg)
                raise RuntimeError(err_msg)

    def _create_comment_v2(self, page_id: str, body_html: str) -> Dict[str, Any]:
        """Confluence REST API v2 (POST /api/v2/footer-comments) でコメントを追加する。"""
        url = f"{self.base_url}/api/v2/footer-comments"
        payload = {
            "pageId": str(page_id),
            "body": {
                "representation": "storage",
                "value": body_html,
            },
        }
        res = self._http_request(
            "post", url, action=f"create_comment_v2({page_id})", json=payload, auth=self.auth, headers=self.headers, timeout=30
        )
        if res.status_code not in (200, 201):
            logger.warning(f"Failed to add comment to page {page_id} via v2: {res.status_code} - {res.text}")
            return {}
        return res.json()

    def create_comment(self, page_id: str, body_html: str) -> Dict[str, Any]:
        """ページに対して最上位コメントを追加する。"""
        if self._prefer_v2_comment_create:
            return self._create_comment_v2(page_id, body_html)
        url = f"{self.base_url}/rest/api/content"
        payload = {
            "type": "comment",
            "container": {"id": str(page_id), "type": "page"},
            "body": {
                "storage": {
                    "value": body_html,
                    "representation": "storage",
                }
            },
        }
        res = self._http_request(
            "post", url, action=f"create_comment({page_id})", json=payload, auth=self.auth, headers=self.headers, timeout=30
        )
        if res.status_code in (401, 403, 410):
            self._prefer_v2_comment_create = True
            return self._create_comment_v2(page_id, body_html)
        if res.status_code not in (200, 201):
            logger.warning(f"Failed to add comment to page {page_id}: {res.status_code} - {res.text}")
            return {}
        return res.json()

    @staticmethod
    def _find_malformed_ri_tags(body: str) -> List[str]:
        """Storage XML 本文から必須属性が空/欠落・不正な <ri:*> タグや iframe src を診断用に最大10件抽出する。"""
        if not body or ("<ri:" not in body and 'ac:name="src"' not in body):
            return []
        checks = (
            ("url", "ri:value"),
            ("attachment", "ri:filename"),
            ("page", "ri:content-title"),
            ("user", "ri:account-id"),
        )
        found: List[str] = []
        for local_name, req_attr in checks:
            attr_pat = re.compile(rf'\b{re.escape(req_attr)}\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', re.IGNORECASE)
            for m in re.finditer(rf"<ri:{local_name}\b[^>]*>", body, re.IGNORECASE):
                tag = m.group(0)
                am = attr_pat.search(tag)
                val = (am.group(1) if am and am.group(1) is not None else (am.group(2) if am else "")).strip()
                if not am or not val:
                    found.append(tag[:160])
                elif local_name == "url" and (
                    not val.lower().startswith(("http://", "https://"))
                    or any(ch.isspace() or ch in '\\|`^{}' for ch in val)
                ):
                    found.append(tag[:160])
                if len(found) >= 10:
                    return found
        for m in re.finditer(
            r'<ac:parameter\b[^>]*\bac:name\s*=\s*"src"[^>]*>(.*?)</ac:parameter>',
            body,
            re.IGNORECASE | re.DOTALL,
        ):
            inner = m.group(1) or ""
            if "<ri:url" not in inner.lower():
                found.append(m.group(0)[:160])
                if len(found) >= 10:
                    return found
        return found

    @staticmethod
    def _dump_xhtml_error_body(page_id: str, body: str) -> str:
        """XHTMLパースエラー時の送信本文を一時ファイルへ保存してパスを返す（調査用）。"""
        import tempfile
        safe_pid = re.sub(r"[^a-zA-Z0-9_\-]", "_", str(page_id or "unknown"))[:64]
        try:
            fd, dump_path = tempfile.mkstemp(prefix=f"confluence_xhtml_error_{safe_pid}_", suffix=".xml")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(body or "")
            return dump_path
        except Exception:
            return ""

    @staticmethod
    def _is_non_retryable_xhtml_error(status_code: int, text: str) -> bool:
        """再試行しても回復しない Confluence XHTML パースエラーかを判定する。"""
        if status_code not in (400, 500) or not text:
            return False
        return (
            ("MissingAttributeException" in text)
            or ("XhtmlException" in text)
            or ("Error parsing xhtml" in text)
            or ("Unexpected close tag" in text)
        )

    @staticmethod
    def _diagnose_xml_error(body: str) -> str:
        """送信本文を簡易XMLパースし、タグ不整合や不正文字の箇所を1行で返す。"""
        import xml.etree.ElementTree as ET
        if not body:
            return "empty"
        # Confluence Storage の代表的なHTML名前付き実体は検査時に一時置換して誤検知を減らす
        safe_body = re.sub(r"&(nbsp|copy|reg|trade|mdash|ndash|hellip|lsquo|rsquo|ldquo|rdquo|times|divide|plusmn|rarr|larr|uarr|darr);", " ", body)
        wrapped = f'<xml xmlns:ac="urn:ac" xmlns:ri="urn:ri">{safe_body}</xml>'
        try:
            ET.fromstring(wrapped)
            return f"well-formed(len={len(body)})"
        except ET.ParseError as exc:
            line, col = exc.position
            lines = wrapped.splitlines()
            snippet = ""
            if 1 <= line <= len(lines):
                ln = lines[line - 1]
                s0 = max(0, col - 80)
                snippet = ln[s0:col + 80]
            return f"{exc} | snippet={snippet!r}"

    def _update_page_v2(
        self,
        page_id: str,
        title: str,
        body: str,
        current_version: int,
        parent_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Confluence REST API v2 (PUT /api/v2/pages/{id}) でページを更新する。"""
        url = f"{self.base_url}/api/v2/pages/{page_id}"
        payload: Dict[str, Any] = {
            "id": str(page_id),
            "status": "current",
            "title": title,
            "body": {
                "representation": "storage",
                "value": body,
            },
            "version": {"number": current_version + 1},
        }
        if parent_id:
            payload["parentId"] = str(parent_id)

        attachment_count = (body or "").count("<ri:attachment")
        put_timeout = max(120, min(300, 90 + (len(body or "") // 8192) + (attachment_count // 3)))
        max_retries = 7
        need_version_refresh = False
        parent_dropped = False
        _tls = getattr(self, "_update_tls", None)
        if _tls is not None:
            _tls.last_parent_drop_warning = None
        for attempt in range(max_retries):
            if need_version_refresh:
                try:
                    latest = self.get_page_by_id(page_id, expand="version")
                    if latest and "version" in latest:
                        current_version = latest["version"]["number"]
                        payload["version"]["number"] = current_version + 1
                except Exception as ve:
                    logger.warning(f"Could not fetch latest page version for [{title}] ({page_id}): {ve}")
                need_version_refresh = False

            try:
                res = self._http_request(
                    "put", url, action=f"update_page_v2([{title}] {page_id})", json=payload, auth=self.auth, headers=self.headers, timeout=put_timeout
                )
            except _REQUEST_EXCEPTION_BASE as req_err:
                if attempt < max_retries - 1:
                    need_version_refresh = True
                    backoff = min(15.0, (2 ** min(attempt, 4)) + random.uniform(1.0, 2.5))
                    logger.warning(
                        f"[Network/Timeout] Retrying update_page_v2 for [{title}] ({page_id}) "
                        f"(attempt {attempt + 1}/{max_retries}, timeout={put_timeout}s) after {backoff:.2f}s: {req_err}"
                    )
                    self._sleep_with_rate_limit(backoff, is_rate_limit=False)
                    continue
                err_msg = f"Failed to update page [{title}] ({page_id}) via v2 due to request error: {req_err}"
                logger.error(err_msg)
                raise RuntimeError(err_msg) from req_err

            if res.status_code == 200:
                return res.json()
            elif (
                res.status_code == 400
                and not parent_dropped
                and "parentId" in payload
                and "parent" in (res.text or "").lower()
                and attempt < max_retries - 1
            ):
                dropped_pid = payload.get("parentId")
                payload = {k: v for k, v in payload.items() if k != "parentId"}
                parent_dropped = True
                drop_msg = (
                    f"HTTP 400 while moving page [{title}] ({page_id}) under parent {dropped_pid}; "
                    f"updated body without moving: {(res.text or '')[:200]}"
                )
                if _tls is not None:
                    _tls.last_parent_drop_warning = drop_msg
                logger.warning(f"[v2 400 parentId] Retrying update_page_v2 without parentId: {drop_msg}")
                continue
            elif (
                res.status_code in (409, 429, 500, 502, 503, 504)
                and not self._is_non_retryable_xhtml_error(res.status_code, res.text or "")
                and attempt < max_retries - 1
            ):
                is_429 = (res.status_code == 429)
                need_version_refresh = (res.status_code == 409)
                default_wait = min(30.0 if is_429 else 15.0, (2 ** min(attempt, 4)) + random.uniform(1.0, 2.5))
                backoff = self._parse_retry_after_seconds(res, default_wait) if is_429 else default_wait
                tag = "409 Conflict" if res.status_code == 409 else str(res.status_code)
                logger.warning(
                    f"[{tag}] Retrying update_page_v2 for [{title}] ({page_id}) "
                    f"(attempt {attempt + 1}/{max_retries}) after {backoff:.2f}s..."
                )
                self._sleep_with_rate_limit(backoff, is_rate_limit=is_429)
                continue
            else:
                suspect_ri = self._find_malformed_ri_tags(body) if res.status_code == 500 else []
                diag = f" | malformed_ri_tags={suspect_ri}" if suspect_ri else ""
                if self._is_non_retryable_xhtml_error(res.status_code, res.text or ""):
                    xml_diag = self._diagnose_xml_error(body)
                    dump_path = self._dump_xhtml_error_body(page_id, body)
                    if xml_diag:
                        diag += f" | xml_check={xml_diag}"
                    if dump_path:
                        diag += f" | xhtml_dump={dump_path}"
                err_msg = f"Failed to update page [{title}] ({page_id}) via v2: {res.status_code} - {res.text}{diag}"
                logger.error(err_msg)
                raise RuntimeError(err_msg)

    def consume_last_parent_drop_warning(self) -> Optional[str]:
        """直前の update_page_v2 で HTTP 400 により parentId を外して更新した場合の警告文を一度だけ返す。"""
        tls = getattr(self, "_update_tls", None)
        if tls is None:
            return None
        msg = getattr(tls, "last_parent_drop_warning", None)
        tls.last_parent_drop_warning = None
        return msg if isinstance(msg, str) and msg else None

    def update_page(
        self,
        page_id: str,
        space_key: str,
        title: str,
        body: str,
        current_version: int,
        parent_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if title and len(title) > 255:
            title = title[:252] + "..."
        if self._prefer_v2_page_update:
            return self._update_page_v2(
                page_id=page_id,
                title=title,
                body=body,
                current_version=current_version,
                parent_id=parent_id,
            )
        url = f"{self.base_url}/rest/api/content/{page_id}"
        payload = {
            "id": page_id,
            "type": "page",
            "title": title,
            "space": {"key": space_key},
            "body": {
                "storage": {
                    "value": body,
                    "representation": "storage",
                }
            },
            "version": {"number": current_version + 1},
        }
        if parent_id:
            payload["ancestors"] = [{"id": str(parent_id)}]

        attachment_count = (body or "").count("<ri:attachment")
        put_timeout = max(120, min(300, 90 + (len(body or "") // 8192) + (attachment_count // 3)))
        max_retries = 7
        need_version_refresh = False
        for attempt in range(max_retries):
            if need_version_refresh:
                try:
                    latest = self.get_page_by_id(page_id, expand="version")
                    if latest and "version" in latest:
                        current_version = latest["version"]["number"]
                        payload["version"]["number"] = current_version + 1
                except Exception as ve:
                    logger.warning(f"Could not fetch latest page version for [{title}] ({page_id}): {ve}")
                need_version_refresh = False

            try:
                res = self._http_request(
                    "put", url, action=f"update_page([{title}] {page_id})", json=payload, auth=self.auth, headers=self.headers, timeout=put_timeout
                )
            except _REQUEST_EXCEPTION_BASE as req_err:
                if attempt < max_retries - 1:
                    need_version_refresh = True
                    backoff = min(15.0, (2 ** min(attempt, 4)) + random.uniform(1.0, 2.5))
                    logger.warning(
                        f"[Network/Timeout] Retrying update_page for [{title}] ({page_id}) "
                        f"(attempt {attempt + 1}/{max_retries}, timeout={put_timeout}s) after {backoff:.2f}s: {req_err}"
                    )
                    self._sleep_with_rate_limit(backoff, is_rate_limit=False)
                    continue
                err_msg = f"Failed to update page [{title}] ({page_id}) due to request error: {req_err}"
                logger.error(err_msg)
                raise RuntimeError(err_msg) from req_err

            if res.status_code == 200:
                return res.json()
            elif res.status_code in (401, 403, 410):
                # スコープ付きAPIトークンや v1 廃止(410 Gone)時は、以降は REST API v2 (PUT /api/v2/pages/{id}) へフォールバック
                self._prefer_v2_page_update = True
                logger.warning(
                    f"[HTTP {res.status_code}] v1 update_page endpoint unavailable for [{title}] ({page_id}); "
                    "switching to REST API v2 (/api/v2/pages/{id})."
                )
                return self._update_page_v2(
                    page_id=page_id,
                    title=title,
                    body=body,
                    current_version=current_version,
                    parent_id=parent_id,
                )
            elif (
                res.status_code in (409, 429, 500, 502, 503, 504)
                and not self._is_non_retryable_xhtml_error(res.status_code, res.text or "")
                and attempt < max_retries - 1
            ):
                is_429 = (res.status_code == 429)
                need_version_refresh = (res.status_code == 409)
                default_wait = min(30.0 if is_429 else 15.0, (2 ** min(attempt, 4)) + random.uniform(1.0, 2.5))
                backoff = self._parse_retry_after_seconds(res, default_wait) if is_429 else default_wait
                tag = "409 Conflict" if res.status_code == 409 else str(res.status_code)
                logger.warning(
                    f"[{tag}] Retrying update_page for [{title}] ({page_id}) "
                    f"(attempt {attempt + 1}/{max_retries}) after {backoff:.2f}s..."
                )
                self._sleep_with_rate_limit(backoff, is_rate_limit=is_429)
                continue
            else:
                suspect_ri = self._find_malformed_ri_tags(body) if res.status_code == 500 else []
                diag = f" | malformed_ri_tags={suspect_ri}" if suspect_ri else ""
                if self._is_non_retryable_xhtml_error(res.status_code, res.text or ""):
                    xml_diag = self._diagnose_xml_error(body)
                    dump_path = self._dump_xhtml_error_body(page_id, body)
                    if xml_diag:
                        diag += f" | xml_check={xml_diag}"
                    if dump_path:
                        diag += f" | xhtml_dump={dump_path}"
                err_msg = f"Failed to update page [{title}] ({page_id}): {res.status_code} - {res.text}{diag}"
                logger.error(err_msg)
                raise RuntimeError(err_msg)

    def upload_attachment(self, page_id: str, filename: str, file_bytes: bytes, mime_type: Optional[str] = None):
        """Confluenceページにファイルを添付アップロードする。"""
        if not mime_type or mime_type == "application/octet-stream":
            mime_type = detect_attachment_mime_type(filename)
        url = f"{self.base_url}/rest/api/content/{page_id}/child/attachment"
        headers = {"X-Atlassian-Token": "nocheck"}
        files = {"file": (filename, file_bytes, mime_type)}
        pid = str(page_id)

        # ページ単位キャッシュ（または新規作成直後の空ページ Set）があれば事前 GET を省略して高速化する
        cached_map: Optional[Dict[str, str]] = None
        if hasattr(self, "_cache_lock") and hasattr(self, "_page_attachments_cache"):
            with self._cache_lock:
                cached_map = self._page_attachments_cache.get(pid)
                if cached_map is None and hasattr(self, "_known_empty_attachment_pages") and pid in self._known_empty_attachment_pages:
                    cached_map = {}
                    if len(self._page_attachments_cache) >= 2000:
                        self._page_attachments_cache.pop(next(iter(self._page_attachments_cache)), None)
                    self._page_attachments_cache[pid] = cached_map
                    self._known_empty_attachment_pages.discard(pid)

        # 既存添付ファイルがあるか確認
        norm_filename = unicodedata.normalize("NFC", filename)
        is_audio_mime = (mime_type or "").strip().lower().startswith("audio/")

        def _match_att_id(atts: List[Dict[str, Any]]) -> Optional[str]:
            nfc_hit: Optional[str] = None
            for att in atts:
                title = att.get("title")
                aid = att.get("id")
                if not title or not aid:
                    continue
                if title == filename:
                    return str(aid)
                if nfc_hit is None and unicodedata.normalize("NFC", str(title)) == norm_filename:
                    nfc_hit = str(aid)
            return nfc_hit

        def _lookup_existing_att_id() -> Optional[str]:
            if self._prefer_v2_content_read:
                return _match_att_id(self._get_page_attachments_v2(page_id))
            get_res = self._request_with_retry(
                "get",
                url,
                action=f"lookup_attachment({page_id}/{filename})",
                retryable_statuses=(429, 500, 502, 503, 504),
                max_retries=3,
                params={"filename": filename},
                auth=self.auth,
                timeout=30,
            )
            if get_res.status_code == 200:
                results = get_res.json().get("results", [])
                if results:
                    return str(results[0]["id"])
            elif get_res.status_code in (401, 403, 410):
                self._prefer_v2_content_read = True
                return _match_att_id(self._get_page_attachments_v2(page_id))
            return None

        def _update_existing_attachment(target_att_id: str, action_label: str):
            # Confluence Cloud の POST .../attachment/{id}/data は audio/* を HTTP 415 で拒否するため、
            # audio/* または 415 応答時は PUT .../child/attachment（MIME保持のまま更新可能）を使用する。
            if not is_audio_mime:
                update_url = f"{url}/{target_att_id}/data"
                upd_res = self._request_with_retry(
                    "post",
                    update_url,
                    action=action_label,
                    retryable_statuses=(429, 502, 503, 504),
                    max_retries=4,
                    auth=self.auth,
                    headers=headers,
                    files=files,
                    timeout=60,
                )
                if upd_res.status_code != 415:
                    return upd_res
                logger.info(
                    f"[HTTP 415] POST /data rejected {mime_type} for [{filename}] on page {page_id}; "
                    f"falling back to PUT /child/attachment."
                )
            return self._request_with_retry(
                "put",
                url,
                action=f"{action_label}_put",
                retryable_statuses=(429, 500, 502, 503, 504),
                max_retries=4,
                auth=self.auth,
                headers=headers,
                files=files,
                timeout=60,
            )

        att_id = None
        try:
            if cached_map is not None:
                with self._cache_lock:
                    att_id = cached_map.get(filename)
                    if not att_id and norm_filename != filename:
                        att_id = cached_map.get(norm_filename)
            else:
                att_id = _lookup_existing_att_id()
            if att_id:
                # 既存添付ファイルを更新アップロード（500は新規作成フォールバックを維持し、415はPUTへ切替、503等はリトライ）
                res = _update_existing_attachment(att_id, f"update_attachment({page_id}/{filename})")
                if res.status_code == 200:
                    return res.json()
                logger.warning(
                    f"Existing attachment update returned HTTP {res.status_code} for [{filename}] "
                    f"on page {page_id} (att_id={att_id}); falling back to create."
                )
        except Exception as e:
            logger.warning(f"Error checking existing attachment {filename}: {e}")

        att_err_key = f"{page_id}:{filename}"
        if hasattr(self, "_last_attachment_error"):
            with self._cache_lock:
                self._last_attachment_error.pop(att_err_key, None)
        res = self._request_with_retry(
            "post",
            url,
            action=f"upload_attachment({page_id}/{filename})",
            retryable_statuses=(429, 500, 502, 503, 504),
            max_retries=4,
            auth=self.auth,
            headers=headers,
            files=files,
            timeout=60,
        )
        # キャッシュ未登録やリトライ競合等で POST が 400（同名添付既存）になった場合は 1 回だけ GET → 既存更新へフォールバック
        if res.status_code == 400 and att_id is None:
            try:
                fb_att_id = _lookup_existing_att_id()
                if fb_att_id:
                    if cached_map is not None:
                        with self._cache_lock:
                            cached_map[filename] = fb_att_id
                    fb_res = _update_existing_attachment(fb_att_id, f"upload_attachment_fallback({page_id}/{filename})")
                    if fb_res.status_code == 200:
                        return fb_res.json()
            except Exception as e:
                logger.warning(f"Fallback attachment update failed for {filename}: {e}")
        if res.status_code not in (200, 201):
            extra = " (v2に添付アップロードAPIが無いため、Scopedトークンに write:confluence-content / write:attachment:confluence が必要です)" if res.status_code in (401, 403) else ""
            if hasattr(self, "_last_attachment_error"):
                with self._cache_lock:
                    self._last_attachment_error[att_err_key] = f"HTTP {res.status_code}"
            logger.warning(f"Failed to upload attachment [{filename}] to page {page_id}: {res.status_code} - {res.text}{extra}")
            return None
        res_json = res.json()
        if cached_map is not None and isinstance(res_json, dict):
            results_list = res_json.get("results")
            new_id = None
            if isinstance(results_list, list) and results_list and isinstance(results_list[0], dict):
                new_id = results_list[0].get("id")
            elif res_json.get("id"):
                new_id = res_json.get("id")
            if new_id:
                with self._cache_lock:
                    cached_map[filename] = str(new_id)
        return res_json

    def _upsert_page_property_v2(
        self,
        page_id: str,
        prop_key: str,
        prop_value: Any,
        max_retries: int = 3,
    ) -> bool:
        """v2 Content Properties API (/api/v2/pages/{id}/properties) でプロパティを作成・更新する。"""
        retryable_statuses = (409, 429, 502, 503, 504)
        base_v2_url = f"{self.base_url}/api/v2/pages/{page_id}/properties"
        for attempt in range(max_retries):
            try:
                existing = self._get_page_property_v2(page_id, prop_key)
                if existing and existing.get("id"):
                    prop_id = existing["id"]
                    version = ((existing.get("version") or {}).get("number") or 1) + 1
                    res = self._http_request(
                        "put",
                        f"{base_v2_url}/{prop_id}",
                        action=f"upsert_property_v2({page_id}/{prop_key})",
                        json={"key": prop_key, "value": prop_value, "version": {"number": version, "message": ""}},
                        auth=self.auth,
                        headers=self.headers,
                        timeout=15,
                    )
                else:
                    res = self._http_request(
                        "post",
                        base_v2_url,
                        action=f"create_property_v2({page_id}/{prop_key})",
                        json={"key": prop_key, "value": prop_value},
                        auth=self.auth,
                        headers=self.headers,
                        timeout=15,
                    )
                if res.status_code in retryable_statuses and attempt < max_retries - 1:
                    is_429 = (res.status_code == 429)
                    default_wait = (0.5 * (2 ** attempt)) + random.uniform(0.2, 0.6)
                    wait_sec = self._parse_retry_after_seconds(res, default_wait) if is_429 else default_wait
                    self._sleep_with_rate_limit(wait_sec, is_rate_limit=is_429)
                    continue
                if res.status_code in (200, 201):
                    return True
                logger.warning(f"Failed setting {prop_key} via v2 on page {page_id}: HTTP {res.status_code}")
                return False
            except Exception as e:
                if attempt < max_retries - 1:
                    self._sleep_with_rate_limit(0.5 * (2 ** attempt), is_rate_limit=False)
                else:
                    logger.warning(f"Exception setting {prop_key} via v2 for {page_id}: {e}")
        return False

    def _upsert_page_property(
        self,
        page_id: str,
        prop_key: str,
        prop_value: Any,
        max_retries: int = 3,
    ) -> bool:
        """Content Property を設定する（v1 が 401/403 の場合は v2 へフォールバック＆キャッシュ）。"""
        if self._prefer_v2_content_read:
            return self._upsert_page_property_v2(page_id, prop_key, prop_value, max_retries=max_retries)
        retryable_statuses = (409, 429, 502, 503, 504)
        url = f"{self.base_url}/rest/api/content/{page_id}/property/{prop_key}"
        for attempt in range(max_retries):
            try:
                get_res = self._http_request("get", url, action=f"get_property({page_id}/{prop_key})", auth=self.auth, timeout=15)
                if get_res.status_code in (401, 403, 410):
                    self._prefer_v2_content_read = True
                    return self._upsert_page_property_v2(page_id, prop_key, prop_value, max_retries=max_retries)
                if get_res.status_code in retryable_statuses and attempt < max_retries - 1:
                    is_429 = (get_res.status_code == 429)
                    default_wait = (0.5 * (2 ** attempt)) + random.uniform(0.2, 0.6)
                    wait_sec = self._parse_retry_after_seconds(get_res, default_wait) if is_429 else default_wait
                    self._sleep_with_rate_limit(wait_sec, is_rate_limit=is_429)
                    continue
                if get_res.status_code == 200:
                    prop_data = get_res.json()
                    version = prop_data.get("version", {}).get("number", 1) + 1
                    res = self._http_request(
                        "put",
                        url,
                        action=f"update_property({page_id}/{prop_key})",
                        json={"key": prop_key, "value": prop_value, "version": {"number": version}},
                        auth=self.auth,
                        headers=self.headers,
                        timeout=15,
                    )
                else:
                    post_url = f"{self.base_url}/rest/api/content/{page_id}/property"
                    res = self._http_request(
                        "post",
                        post_url,
                        action=f"create_property({page_id}/{prop_key})",
                        json={"key": prop_key, "value": prop_value},
                        auth=self.auth,
                        headers=self.headers,
                        timeout=15,
                    )
                if res.status_code in (401, 403, 410):
                    self._prefer_v2_content_read = True
                    return self._upsert_page_property_v2(page_id, prop_key, prop_value, max_retries=max_retries)
                if res.status_code in retryable_statuses and attempt < max_retries - 1:
                    is_429 = (res.status_code == 429)
                    default_wait = (0.5 * (2 ** attempt)) + random.uniform(0.2, 0.6)
                    wait_sec = self._parse_retry_after_seconds(res, default_wait) if is_429 else default_wait
                    self._sleep_with_rate_limit(wait_sec, is_rate_limit=is_429)
                    continue
                if res.status_code in (200, 201):
                    return True
                logger.warning(f"Failed setting {prop_key} on page {page_id}: HTTP {res.status_code}")
                return False
            except Exception as e:
                if attempt < max_retries - 1:
                    self._sleep_with_rate_limit(0.5 * (2 ** attempt), is_rate_limit=False)
                else:
                    logger.warning(f"Exception setting {prop_key} for {page_id}: {e}")
        return False

    def set_page_emoji(self, page_id: str, emoji_char: str) -> bool:
        """Notionの絵文字をConfluenceのページタイトル絵文字プロパティに設定する。"""
        if not emoji_char:
            return True
        from src.icon_mapper import resolve_notion_icon_to_emoji, is_unicode_emoji
        resolved = resolve_notion_icon_to_emoji(emoji_char)
        if not resolved or not is_unicode_emoji(resolved):
            return True
        cps = [f"{ord(c):x}" for c in resolved if ord(c) != 0xfe0f]
        if not cps:
            return True
        emoji_hex = "-".join(cps)

        all_ok = True
        for prop_key in ("emoji-title-published", "emoji-title-draft"):
            if not self._upsert_page_property(page_id, prop_key, emoji_hex, max_retries=5):
                all_ok = False
        return all_ok

    def set_page_cover(self, page_id: str, cover_id: str, position: int = 50) -> bool:
        """Confluenceのページヘッダーカバー画像プロパティ（cover-picture-id-published / cover-picture-id-draft）を設定する。"""
        if not cover_id:
            return False
        try:
            pos_val = max(0, min(100, int(position if position is not None else 50)))
        except Exception:
            pos_val = 50
        val_str = json.dumps({"id": str(cover_id), "position": pos_val}, separators=(",", ":"))
        success_any = False

        for prop_key in ("cover-picture-id-published", "cover-picture-id-draft"):
            if self._upsert_page_property(page_id, prop_key, val_str, max_retries=3):
                success_any = True
        return success_any

    def _get_page_property_v2(self, page_id: str, prop_key: str) -> Optional[Dict[str, Any]]:
        v2_url = f"{self.base_url}/api/v2/pages/{page_id}/properties"
        try:
            res_v2 = self._http_request(
                "get", v2_url, action=f"get_property_v2({page_id}/{prop_key})", params={"key": prop_key}, auth=self.auth, timeout=15
            )
            if res_v2.status_code == 200:
                for item in (res_v2.json() or {}).get("results", []):
                    if isinstance(item, dict) and item.get("key") == prop_key:
                        return item
        except Exception as e:
            logger.debug(f"Error fetching page property {prop_key} via v2 for {page_id}: {e}")
        return None

    def get_page_property(self, page_id: str, prop_key: str) -> Optional[Dict[str, Any]]:
        """指定したConfluenceページのContent Propertyを取得する。"""
        if self._prefer_v2_content_read:
            return self._get_page_property_v2(page_id, prop_key)
        url = f"{self.base_url}/rest/api/content/{page_id}/property/{prop_key}"
        try:
            res = self._http_request("get", url, action=f"get_property({page_id}/{prop_key})", auth=self.auth, timeout=15)
            if res.status_code == 200:
                return res.json()
            if res.status_code in (401, 403, 410):
                self._prefer_v2_content_read = True
                return self._get_page_property_v2(page_id, prop_key)
        except Exception as e:
            logger.debug(f"Error fetching page property {prop_key} for {page_id}: {e}")
        return None

    def delete_page(self, page_id: str) -> bool:
        """Confluenceページを削除する（REST API v2; 401/403時はClassic認証へフォールバック）。"""
        url = f"{self.base_url}/api/v2/pages/{page_id}"
        res = self._request_with_retry("delete", url, action=f"delete_page({page_id})", max_retries=6, auth=self.auth, timeout=30)
        self.last_delete_status = res.status_code
        if res.status_code in (200, 204):
            return True
        if res.status_code in (401, 403) and getattr(self, "_db_put_base_url", None) and getattr(self, "_db_put_auth", None):
            fallback_url = f"{self._db_put_base_url}/api/v2/pages/{page_id}"
            res2 = self._request_with_retry(
                "delete", fallback_url, action=f"delete_page_fallback({page_id})", max_retries=6, auth=self._db_put_auth, timeout=30
            )
            self.last_delete_status = res2.status_code
            if res2.status_code in (200, 204):
                return True
            log_fn = logger.info if res2.status_code == 404 else logger.warning
            log_fn(f"Failed to delete page {page_id} (fallback): HTTP {res2.status_code} - {res2.text[:200]}")
            return False
        log_fn = logger.info if res.status_code == 404 else logger.warning
        log_fn(f"Failed to delete page {page_id}: HTTP {res.status_code} - {res.text[:200]}")
        return False

    def delete_attachment(self, attachment_id: str) -> bool:
        """Confluence添付ファイルを削除する（REST API v2; 401/403時はClassic認証へフォールバック）。"""
        att_id = str(attachment_id or "").strip()
        if not att_id:
            return False
        v2_url = f"{self.base_url}/api/v2/attachments/{att_id}"
        res = self._request_with_retry("delete", v2_url, action=f"delete_attachment({att_id})", max_retries=4, auth=self.auth, timeout=30)
        if res.status_code in (200, 204, 404):
            return True
        if res.status_code in (401, 403) and getattr(self, "_db_put_base_url", None) and getattr(self, "_db_put_auth", None):
            fallback_url = f"{self._db_put_base_url}/api/v2/attachments/{att_id}"
            res2 = self._request_with_retry("delete", fallback_url, action=f"delete_attachment_fallback({att_id})", max_retries=4, auth=self._db_put_auth, timeout=30)
            if res2.status_code in (200, 204, 404):
                return True
            logger.warning(f"Failed to delete attachment {att_id} (fallback): HTTP {res2.status_code} - {res2.text[:200]}")
            return False
        logger.warning(f"Failed to delete attachment {att_id}: HTTP {res.status_code} - {res.text[:200]}")
        return False

    def get_database_by_title(
        self,
        space_key: str,
        title: str,
        title_prefix: str = "",
        use_cache: bool = False,
        allow_fuzzy_suffix: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Confluence Databases (type: database) をタイトルとスペースから検索する。"""
        self._set_last_lookup_error(False)
        cache_key = (space_key, "database", title, title_prefix, allow_fuzzy_suffix)
        if use_cache:
            with self._cache_lock:
                if cache_key in self._space_title_cache:
                    return self._space_title_cache[cache_key]

        title = self._sanitize_query_title(title)
        url = f"{self.base_url}/rest/api/content/search"
        cql_term = self._cap_cql_search_term(title)
        safe_title = cql_term.replace('\\', '\\\\').replace('"', '\\"')
        safe_space = space_key.replace('\\', '\\\\').replace('"', '\\"')
        cql = f'type = database AND space = "{safe_space}" AND title ~ "{safe_title}"'
        results = []
        had_error = False
        try:
            res = self._get_with_transient_retry(url, params={"cql": cql}, timeout=30)
            if res.status_code == 200:
                results = res.json().get("results", [])
            elif res.status_code != 404:
                had_error = True
        except Exception as e:
            had_error = True
            logger.warning(f"Database lookup failed for [{title[:80]}]: {e}")

        # もし見つからず title_prefix がある場合、prefix 付き CQL も試行
        if not results and title_prefix and not title.startswith(title_prefix):
            pref_title = self._cap_cql_search_term(f"{title_prefix}{title}")
            safe_pref_title = pref_title.replace('\\', '\\\\').replace('"', '\\"')
            cql_pref = f'type = database AND space = "{safe_space}" AND title ~ "{safe_pref_title}"'
            try:
                res_pref = self._get_with_transient_retry(url, params={"cql": cql_pref}, timeout=30)
                if res_pref.status_code == 200:
                    results = res_pref.json().get("results", [])
                elif res_pref.status_code != 404:
                    had_error = True
            except Exception as e:
                had_error = True
                logger.warning(f"Prefixed database lookup failed for [{pref_title[:80]}]: {e}")

        if results:
            expected_trunc = _truncate_confluence_title(title, MAX_CONFLUENCE_DB_TITLE_LEN)
            norm_target = normalize_db_title(title)
            pref_trunc = _truncate_confluence_title(f"{title_prefix}{title}", MAX_CONFLUENCE_DB_TITLE_LEN) if title_prefix else ""
            norm_pref = normalize_db_title(f"{title_prefix}{title}") if title_prefix else ""

            # title_prefix 指定時はプレフィックス付き完全一致・正規化一致を最優先
            if title_prefix and not title.startswith(title_prefix):
                for r in results:
                    r_title = r.get("title", "")
                    if r_title == f"{title_prefix}{title}" or (pref_trunc and r_title == pref_trunc):
                        if use_cache:
                            with self._cache_lock:
                                self._space_title_cache[cache_key] = r
                        return r
                if norm_pref:
                    for r in results:
                        r_title = r.get("title", "")
                        if normalize_db_title(r_title) == norm_pref:
                            if use_cache:
                                with self._cache_lock:
                                    self._space_title_cache[cache_key] = r
                            return r

            # 1. 完全一致
            for r in results:
                r_title = r.get("title", "")
                if r_title == title or r_title == expected_trunc:
                    if use_cache:
                        with self._cache_lock:
                            self._space_title_cache[cache_key] = r
                    return r

            # 2. プレフィックス付き完全一致
            if title_prefix:
                for r in results:
                    r_title = r.get("title", "")
                    if r_title == f"{title_prefix}{title}" or (pref_trunc and r_title == pref_trunc):
                        if use_cache:
                            with self._cache_lock:
                                self._space_title_cache[cache_key] = r
                        return r

            # 3. タイトル正規化一致（記号・コロン・空白差分）
            if norm_target:
                for r in results:
                    r_title = r.get("title", "")
                    if normalize_db_title(r_title) == norm_target:
                        if use_cache:
                            with self._cache_lock:
                                self._space_title_cache[cache_key] = r
                        return r

            # 4. プレフィックス付きタイトル正規化一致
            if norm_pref:
                for r in results:
                    r_title = r.get("title", "")
                    if normalize_db_title(r_title) == norm_pref:
                        if use_cache:
                            with self._cache_lock:
                                self._space_title_cache[cache_key] = r
                        return r

            # 5. 接尾辞一致（allow_fuzzy_suffix=True かつ 異プレフィックス誤爆しない場合のみ）
            if allow_fuzzy_suffix and norm_target and len(norm_target) >= 3 and not title_prefix:
                for r in results:
                    r_title = r.get("title", "")
                    norm_r = normalize_db_title(r_title)
                    if norm_r and norm_r.endswith(norm_target):
                        if use_cache:
                            with self._cache_lock:
                                self._space_title_cache[cache_key] = r
                        return r

        self._set_last_lookup_error(had_error)
        if use_cache and not had_error:
            with self._cache_lock:
                self._space_title_cache[cache_key] = None
        return None

    def _get_space_id_v2(self, space_key: str) -> Optional[str]:
        """REST API v2 (/api/v2/spaces?keys=...) からスペースキーの Space ID を取得する。"""
        url = f"{self.base_url}/api/v2/spaces"
        try:
            res = self._http_request(
                "get", url, action=f"get_space_id_v2({space_key})", params={"keys": space_key}, auth=self.auth, timeout=30
            )
            if res.status_code == 200:
                results = (res.json() or {}).get("results") or []
                for item in results:
                    if isinstance(item, dict) and item.get("id") is not None:
                        if not item.get("key") or str(item.get("key")) == str(space_key):
                            return str(item["id"])
                logger.warning(f"Confluence v2 spaces response missing space key '{space_key}'.")
                return None
            logger.warning(f"Failed to resolve Confluence Space ID for '{space_key}' via v2: HTTP {res.status_code}")
        except Exception as e:
            logger.warning(f"Exception resolving Confluence Space ID for '{space_key}' via v2: {e}")
        return None

    def _get_space_id_cached(self, space_key: str) -> Optional[str]:
        """内部の v2 ヘルパー向けにキャッシュ付きで Space ID を解決する。"""
        sk = str(space_key or "").strip()
        if not sk:
            return None
        with self._cache_lock:
            cached = self._space_id_cache.get(sk)
        if cached:
            return cached
        resolved = self.get_space_id(sk)
        if resolved:
            with self._cache_lock:
                self._space_id_cache[sk] = resolved
                self._space_key_by_id_cache[str(resolved)] = sk
        return resolved

    def _get_space_key_by_id_cached(self, space_id: str) -> Optional[str]:
        """v2 ページレスポンスの spaceId から Space Key をキャッシュ付きで逆引き解決する。"""
        sid = str(space_id or "").strip()
        if not sid:
            return None
        with self._cache_lock:
            cached = self._space_key_by_id_cache.get(sid)
            if cached:
                return cached
            for sk_k, sid_v in self._space_id_cache.items():
                if str(sid_v) == sid and sk_k:
                    self._space_key_by_id_cache[sid] = sk_k
                    return sk_k
        try:
            res = self._get_with_transient_retry(
                f"{self.base_url}/api/v2/spaces/{sid}",
                params={},
                timeout=20,
            )
            if res.status_code == 200:
                skey = str((res.json() or {}).get("key") or "").strip()
                if skey:
                    with self._cache_lock:
                        self._space_key_by_id_cache[sid] = skey
                        self._space_id_cache.setdefault(skey, sid)
                    return skey
        except Exception as e:
            logger.debug(f"Failed to resolve space key for spaceId={sid}: {e}")
        return None

    def get_space_id(self, space_key: str) -> Optional[str]:
        """スペースキーからSpace IDを取得する。"""
        if self._prefer_v2_space_read:
            return self._get_space_id_v2(space_key)
        url = f"{self.base_url}/rest/api/space/{space_key}"
        res = self._http_request("get", url, action=f"get_space_id({space_key})", auth=self.auth, timeout=30)
        if res.status_code == 200:
            s_id = res.json().get("id")
            if s_id is not None:
                return str(s_id)
            logger.warning(f"Confluence space response missing 'id' for space key '{space_key}'.")
            return None
        if res.status_code in (401, 403, 410):
            self._prefer_v2_space_read = True
            return self._get_space_id_v2(space_key)
        logger.warning(f"Failed to resolve Confluence Space ID for '{space_key}': HTTP {res.status_code}")
        return None

    def create_database(
        self,
        space_id: str,
        title: str,
        parent_id: Optional[str],
        csv_body: str,
    ) -> Dict[str, Any]:
        """Confluence Databases (type: database) を構造化CSVから新規作成する。"""
        if title and len(title) > MAX_CONFLUENCE_DB_TITLE_LEN:
            title = _truncate_confluence_title(title, MAX_CONFLUENCE_DB_TITLE_LEN)
        url = f"{self.base_url}/api/v2/databases"
        payload = {
            "spaceId": str(space_id),
            "title": title,
            "body": {
                "representation": "csv",
                "value": csv_body,
            },
        }
        if parent_id:
            payload["parentId"] = str(parent_id)

        res = self._request_with_retry(
            "post",
            url,
            action=f"create_database([{title}])",
            retryable_statuses=(429, 500, 502, 503, 504),
            max_retries=4,
            json=payload,
            auth=self.auth,
            timeout=60,
        )
        if res.status_code in (200, 201):
            return res.json()

        csv_lines = (csv_body or "").splitlines()
        fields_section: List[str] = []
        views_section: List[str] = []
        in_fields = False
        in_views = False
        data_row_count = 0
        in_data = False
        max_line_len = max((len(ln) for ln in csv_lines), default=0)
        for ln in csv_lines:
            if ln == "<fields>":
                in_fields = True
            elif ln == "</fields>":
                fields_section.append(ln)
                in_fields = False
            elif ln == "<views>":
                in_views = True
            elif ln == "</views>":
                views_section.append(ln)
                in_views = False
            elif ln == "<data>":
                in_data = True
            elif ln == "</data>":
                in_data = False
            elif in_data:
                data_row_count += 1
            if in_fields:
                fields_section.append(ln)
            elif in_views:
                views_section.append(ln)

        res_headers = getattr(res, "headers", None) or {}
        trace_id = (
            res_headers.get("atl-traceid")
            or res_headers.get("x-arequestid")
            or res_headers.get("x-request-id")
            or ""
        )
        logger.error(
            f"[DB-CREATE-ERROR] title={title!r}, space_id={space_id!r}, parent_id={parent_id!r}, "
            f"status={res.status_code}, trace_id={trace_id!r}, "
            f"csv_bytes={len((csv_body or '').encode('utf-8'))}, total_lines={len(csv_lines)}, "
            f"data_lines={max(0, data_row_count - 1)}, max_line_len={max_line_len}, "
            f"fields={fields_section}, views={views_section}, body={res.text!r}"
        )
        raise RuntimeError(f"Failed to create Confluence database [{title}]: {res.status_code} - {res.text}")

    def delete_database(self, database_id: str) -> bool:
        """Confluence Databases を削除する（スコープ付きトークンで401/403時はClassic認証へフォールバック）。"""
        url = f"{self.base_url}/api/v2/databases/{database_id}"
        res = self._request_with_retry("delete", url, action=f"delete_database({database_id})", max_retries=6, auth=self.auth, timeout=30)
        self.last_delete_status = res.status_code
        if res.status_code in (200, 204):
            return True
        if res.status_code in (401, 403) and getattr(self, "_db_put_base_url", None) and getattr(self, "_db_put_auth", None):
            fallback_url = f"{self._db_put_base_url}/api/v2/databases/{database_id}"
            res2 = self._request_with_retry(
                "delete", fallback_url, action=f"delete_database_fallback({database_id})", max_retries=6, auth=self._db_put_auth, timeout=30
            )
            self.last_delete_status = res2.status_code
            if res2.status_code in (200, 204):
                return True
            log_fn = logger.info if res2.status_code == 404 else logger.warning
            log_fn(f"Failed to delete database {database_id} (fallback): HTTP {res2.status_code} - {res2.text[:200]}")
            return False
        log_fn = logger.info if res.status_code == 404 else logger.warning
        log_fn(f"Failed to delete database {database_id}: HTTP {res.status_code} - {res.text[:200]}")
        return False

    def update_database_field_options(
        self,
        database_id: str,
        single_select_fields: List[str],
        multi_select_fields: List[str],
    ) -> bool:
        """
        Confluence Databases のフィールド設定（単一選択/複数選択）を更新する。
        - single_select_fields: allow_multiple_values: false
        - multi_select_fields: allow_multiple_values: true
        """
        if not single_select_fields and not multi_select_fields:
            return True
        if self._database_put_unsupported:
            return False

        url_get = f"{self._db_put_base_url}/api/v2/databases/{database_id}"
        r_get = self._request_db_v2_with_retry("GET", url_get, timeout=30)
        if not r_get.ok:
            logger.warning(f"Failed to fetch database {database_id} for field option update: {r_get.status_code}")
            return False
        cur_version = r_get.json().get("version", {}).get("number", 1)

        metadata_lines = [
            "<metadata>",
            "operation_type,target,property,value"
        ]
        for f in single_select_fields:
            metadata_lines.append(f"edit_field,{f},allow_multiple_values,false")
        for f in multi_select_fields:
            metadata_lines.append(f"edit_field,{f},allow_multiple_values,true")
        metadata_lines.append("</metadata>")

        all_fields = single_select_fields + multi_select_fields
        data_lines = [
            "<data>",
            f"operation_type,entry_index,{','.join(all_fields)}",
            "</data>"
        ]
        update_csv = "\n".join(metadata_lines + data_lines)

        url_put = f"{self._db_put_base_url}/api/v2/databases/{database_id}"
        payload = {
            "id": str(database_id),
            "version": {
                "number": cur_version + 1
            },
            "body": {
                "representation": "csv",
                "value": update_csv
            }
        }
        r_put = self._request_db_v2_with_retry("PUT", url_put, json=payload, timeout=60)
        if r_put.ok:
            logger.info(f"Successfully configured field select options for database [{database_id}]")
            return True
        else:
            if r_put.status_code in (401, 403):
                self._database_put_unsupported = True
            logger.warning(f"Failed to update database field select options: {r_put.status_code} - {r_put.text}")
            return False

    def get_database_entries(
        self,
        database_id: str,
        expected_count: int = 1,
        timeout_sec: int = 45,
    ) -> List[Dict[str, Any]]:
        """Confluence Databases のエントリ一覧を取得する（インデックス完了までポーリング待機・ページネーション対応）。"""
        base_entries_url = f"{self.base_url}/api/v2/databases/{database_id}/entries"
        start_time = time.time()
        last_results: List[Dict[str, Any]] = []
        while time.time() - start_time < timeout_sec:
            try:
                all_results: List[Dict[str, Any]] = []
                next_url: Optional[str] = base_entries_url
                is_first = True
                while next_url:
                    if is_first:
                        res = self._http_request(
                            "get", next_url, action=f"get_database_entries({database_id})", params={"limit": 100}, auth=self.auth, timeout=15
                        )
                        is_first = False
                    else:
                        res = self._http_request(
                            "get", next_url, action=f"get_database_entries({database_id})", auth=self.auth, timeout=15
                        )
                    if not res.ok:
                        break
                    data = res.json()
                    page_results = data.get("results") or []
                    if not isinstance(page_results, list):
                        page_results = []
                    all_results.extend(page_results)
                    next_link = (data.get("_links") or {}).get("next")
                    if next_link and page_results:
                        next_url = self._resolve_next_link(next_link)
                    else:
                        next_url = None
                if all_results:
                    last_results = all_results
                if len(all_results) >= expected_count:
                    return all_results
            except Exception:
                pass
            time.sleep(2)
        return last_results

    def get_database_views(self, database_id: str, retries: int = 3, delay: float = 2.0) -> List[Dict[str, Any]]:
        """Confluence Databases の定義済みビュー一覧を取得する（429バックオフ/404反映待ちリトライ/413即時アラート・ページネーション対応）。"""
        base_url = f"{self.base_url}/api/v2/databases/{database_id}/views"
        retryable_statuses = (404, 409, 429, 500, 502, 503, 504)
        max_attempts = max(retries, 7)  # 404(DB作成直後の非同期反映待ち)/429時は粘り強く再試行
        with self._cache_lock:
            self._last_views_error_status.pop(database_id, None)
        attempt = 0
        while attempt < max_attempts:
            try:
                all_results: List[Dict[str, Any]] = []
                next_url: Optional[str] = base_url
                visited_urls: Set[str] = set()
                ok_flag = True
                last_status: Optional[int] = None
                last_body: str = ""
                last_headers: Dict[str, Any] = {}
                for _ in range(50):
                    if not next_url or next_url in visited_urls:
                        break
                    visited_urls.add(next_url)
                    res = self._http_request(
                        "get", next_url, action=f"get_database_views({database_id})", auth=self.auth, timeout=15
                    )
                    last_status = res.status_code
                    last_headers = getattr(res, "headers", None) or {}
                    if not res.ok:
                        raw_txt = getattr(res, "text", "")
                        last_body = raw_txt[:200] if isinstance(raw_txt, str) else ""
                        ok_flag = False
                        break
                    data = res.json() or {}
                    page_results = data.get("results") or []
                    if not isinstance(page_results, list):
                        page_results = []
                    all_results.extend(page_results)
                    next_link = (data.get("_links") or {}).get("next")
                    if next_link and page_results:
                        next_url = self._resolve_next_link(next_link)
                    else:
                        next_url = None

                if ok_flag:
                    if all_results or attempt >= retries - 1:
                        with self._cache_lock:
                            self._last_views_error_status.pop(database_id, None)
                        return all_results
                    time.sleep(delay)
                    attempt += 1
                    continue

                if last_status:
                    with self._cache_lock:
                        self._last_views_error_status[database_id] = last_status
                allowed_limit = max_attempts if last_status in (404, 429) else retries
                if last_status in retryable_statuses and attempt < allowed_limit - 1:
                    if last_status == 404:
                        # 最初の2回は delay のまま待機し、3回目以降は指数バックオフでDB反映待ち（計約48秒）
                        wait_sec = delay if attempt < 2 else min(delay * (2 ** (attempt - 1)), 16.0)
                    elif last_status == 429:
                        wait_sec = delay * (2 ** attempt)
                        raw_ra = last_headers.get("Retry-After") if hasattr(last_headers, "get") else None
                        if raw_ra is not None:
                            try:
                                wait_sec = max(wait_sec, min(float(raw_ra), 30.0))
                            except (TypeError, ValueError):
                                pass
                    else:
                        wait_sec = delay
                    logger.warning(f"Retrying get_database_views for {database_id} (HTTP {last_status}, attempt {attempt + 1}/{allowed_limit})...")
                    time.sleep(wait_sec)
                    attempt += 1
                    continue
                if last_status == 404:
                    logger.info(
                        f"No views returned for database {database_id} (HTTP 404"
                        + (f" - {last_body}" if last_body else "")
                        + "; treating as default view only)."
                    )
                else:
                    logger.warning(
                        f"Failed to get database views for {database_id}: HTTP {last_status}"
                        + (f" - {last_body}" if last_body else "")
                    )
                break
            except Exception as e:
                logger.warning(f"Failed to get database views for {database_id} (attempt {attempt + 1}): {e}")
                if attempt < retries - 1:
                    time.sleep(delay)
                    attempt += 1
                    continue
                break
        return []

    def get_database_fields(self, database_id: str) -> List[Dict[str, Any]]:
        """Confluence Databases のフィールド定義一覧 (/api/v2/databases/{id}/fields) を取得する。"""
        url = f"{self.base_url}/api/v2/databases/{database_id}/fields"
        try:
            res = self._http_request("get", url, action=f"get_database_fields({database_id})", auth=self.auth, timeout=15)
            if res.ok:
                results = res.json().get("results", [])
                return results if isinstance(results, list) else []
        except Exception as e:
            logger.debug(f"Failed to get database fields for {database_id}: {e}")
        return []

    def _request_db_v2_with_retry(
        self,
        method: str,
        url: str,
        timeout: int = 30,
        max_retries: int = 4,
        **kwargs,
    ) -> requests.Response:
        return _request_db_v2_with_retry(
            method,
            url,
            auth=self._db_put_auth,
            timeout=timeout,
            max_retries=max_retries,
            http_client=self._http(),
            cancel_manager=getattr(self, "_cancel_manager", None),
            on_dns_error=self._reset_thread_session,
            **kwargs,
        )

    def put_database_csv_metadata(
        self,
        database_id: str,
        csv_body: str,
        timeout: int = 60,
    ) -> Tuple[Optional[requests.Response], Optional[int]]:
        """
        Databases v2 の CSV メタデータ更新 (GET -> PUT) を実行する共通ヘルパー。
        batch_view_context 内では DB バージョンキャッシュを再利用し、409 発生時のみ再取得リトライする。
        Returns: (r_put, get_error_status)
        """
        did = str(database_id)
        url_get = f"{self._db_put_base_url}/api/v2/databases/{did}"
        used_cached_version = False
        with self._cache_lock:
            in_batch = did in self._batch_view_cache
            cached_ver = self._batch_db_version_cache.get(did) if in_batch else None
        if in_batch and cached_ver is not None:
            cur_version = cached_ver
            used_cached_version = True
        else:
            r_get = self._request_db_v2_with_retry("GET", url_get, timeout=30)
            if not r_get.ok:
                return None, r_get.status_code
            cur_version = r_get.json().get("version", {}).get("number", 1)
            if in_batch:
                with self._cache_lock:
                    self._batch_db_version_cache[did] = cur_version

        payload = {
            "id": did,
            "version": {"number": cur_version + 1},
            "body": {"representation": "csv", "value": csv_body},
        }
        r_put = self._request_db_v2_with_retry("PUT", url_get, json=payload, timeout=timeout)
        if not r_put.ok and r_put.status_code == 409 and used_cached_version:
            with self._cache_lock:
                self._batch_db_version_cache.pop(did, None)
            r_get = self._request_db_v2_with_retry("GET", url_get, timeout=30)
            if r_get.ok:
                cur_version = r_get.json().get("version", {}).get("number", 1)
                payload["version"] = {"number": cur_version + 1}
                r_put = self._request_db_v2_with_retry("PUT", url_get, json=payload, timeout=timeout)

        if r_put.ok and in_batch:
            try:
                put_ver = (r_put.json() or {}).get("version", {}).get("number")
            except Exception:
                put_ver = None
            with self._cache_lock:
                self._batch_db_version_cache[did] = int(put_ver) if isinstance(put_ver, int) else (cur_version + 1)
        elif not r_put.ok and in_batch:
            with self._cache_lock:
                self._batch_db_version_cache.pop(did, None)
        return r_put, None

    def create_database_view(
        self,
        database_id: str,
        view_name: str,
        layout: str = "table",
        filters: Optional[List[Dict[str, Any]]] = None,
        sorts: Optional[List[Dict[str, Any]]] = None,
        hidden_fields: Optional[List[str]] = None,
        return_pending_on_put_ok: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Confluence Databases に新しいビュー（フィルタ・ソート・非表示列付き）を自動作成する。
        - layout: "table", "card", "board"
        - filters: [{"field": "ステータス", "operator": "!=", "value": "完了"}]
        - sorts: [{"field": "期日", "direction": "asc"}]
        - hidden_fields: ["メモ", "詳細リンク"]
        """
        if self._database_put_unsupported:
            return None
        norm_view_name = view_name.strip()
        did = str(database_id)
        with self._cache_lock:
            in_batch = did in self._batch_view_cache
            existing_views = list(self._batch_view_cache[did]) if in_batch else None
        if existing_views is None:
            existing_views = self.get_database_views(database_id)
        for v in existing_views:
            if (v.get("name") or "").strip() == norm_view_name:
                return v

        metadata_lines = ["<metadata>"] + _build_db_view_metadata_lines(
            view_name,
            layout,
            filters=filters,
            sorts=sorts,
            hidden_fields=hidden_fields,
        ) + ["</metadata>"]
        data_lines = [
            "<data>",
            "operation_type,entry_index",
            "</data>",
        ]
        csv_body = "\n".join(metadata_lines + data_lines)
        r_put, get_err_status = self.put_database_csv_metadata(did, csv_body, timeout=60)
        if r_put is None:
            logger.warning(
                f"Failed to fetch database [{database_id}] before creating view [{view_name}]: "
                f"HTTP {get_err_status}"
            )
            return None
        if not r_put.ok:
            if r_put.status_code in (401, 403):
                self._database_put_unsupported = True
            logger.warning(
                f"Failed to create view [{view_name}] on database [{database_id}]: "
                f"HTTP {r_put.status_code} - {r_put.text} | metadata={metadata_lines}"
            )
            return None

        if in_batch:
            with self._cache_lock:
                if did in self._batch_view_cache:
                    self._batch_view_cache[did].append({"id": None, "name": view_name, "type": layout})
            if return_pending_on_put_ok:
                return {"id": None, "name": view_name, "_pending_async_index": True}

        time.sleep(0.5)
        new_views = self.get_database_views(database_id)
        for v in new_views:
            if (v.get("name") or "").strip() == norm_view_name:
                logger.info(f"Successfully created view [{view_name}] (ID: {v.get('id')}) on database [{database_id}]")
                return v
        if return_pending_on_put_ok:
            logger.info(
                f"View [{view_name}] PUT succeeded (HTTP {r_put.status_code}) on database [{database_id}]; "
                f"view ID will be resolved in Pass 2 refresh (not yet visible in immediate /views response)."
            )
            return {"id": None, "name": view_name, "_pending_async_index": True}
        logger.warning(
            f"View [{view_name}] PUT succeeded (HTTP {r_put.status_code}) on database [{database_id}], "
            f"but not found in /views response yet. Returned view names={[v.get('name') for v in new_views]} | metadata={metadata_lines}"
        )
        return None

    def setup_grouped_database_views(
        self,
        database_id: str,
        group_field: str,
        group_values: List[str],
        operator: str = "=",
    ) -> List[Dict[str, Any]]:
        """
        データベースのGroup by対象列の各グループ値に対応するフィルタービューを一括作成し、
        [{"label": val, "saved_view_id": view_id}, ...] のリストを返す。
        """
        existing_views = {v["name"]: v for v in self.get_database_views(database_id)}
        results = []
        views_to_create = []

        for val in group_values:
            vname = f"{group_field}: {val}"
            if vname in existing_views:
                results.append({"label": val, "saved_view_id": existing_views[vname]["id"]})
            else:
                views_to_create.append(val)

        if views_to_create:
            chunk_size = 15
            for idx in range(0, len(views_to_create), chunk_size):
                chunk_vals = views_to_create[idx : idx + chunk_size]
                metadata_lines = ["<metadata>"]
                for val in chunk_vals:
                    vname = f"{group_field}: {val}"
                    metadata_lines.append(f"add_view,{vname},table")
                    metadata_lines.append(f'add_filter,{vname},{group_field},"[\'{group_field}\' {operator} \'{val}\']"')
                metadata_lines.append("</metadata>")
                data_lines = ["<data>", "operation_type,entry_index", "</data>"]
                csv_body = "\n".join(metadata_lines + data_lines)
                r_put, get_err_status = self.put_database_csv_metadata(database_id, csv_body, timeout=60)
                if r_put is None:
                    logger.warning(f"Failed to fetch database [{database_id}] for grouped views: HTTP {get_err_status}")
                    break
                if not r_put.ok:
                    logger.warning(f"Failed to create grouped views on database [{database_id}]: HTTP {r_put.status_code} - {r_put.text}")
            time.sleep(2)
            updated_views = {v["name"]: v for v in self.get_database_views(database_id)}
            for val in views_to_create:
                vname = f"{group_field}: {val}"
                if vname in updated_views:
                    results.append({"label": val, "saved_view_id": updated_views[vname]["id"]})

        return results

    def add_labels(self, page_id: str, labels: List[str]):
        """Confluenceページにラベル（タグ）を付与する。"""
        if not labels:
            return
        url = f"{self.base_url}/rest/api/content/{page_id}/label"
        payload = [{"prefix": "global", "name": re.sub(r'[^a-zA-Z0-9_\-]', '', lbl.lower().replace(' ', '-'))} for lbl in labels]
        try:
            res = self._http_request("post", url, action=f"add_labels({page_id})", json=payload, auth=self.auth, headers=self.headers, timeout=15)
            if res.status_code == 200:
                logger.debug(f"Added labels {labels} to page {page_id}")
            else:
                logger.warning(f"Failed to add labels {labels} to page {page_id}: {res.status_code}")
        except Exception as e:
            logger.warning(f"Error adding labels to page {page_id}: {e}")

    def search_users(self, cql: str) -> List[Dict[str, Any]]:
        """CQLクエリでConfluenceユーザーを検索する (Task B.11)。"""
        url = f"{self.base_url}/rest/api/search/user"
        try:
            res = self._http_request("get", url, action="search_users", params={"cql": cql}, auth=self.auth, timeout=15)
            if res.ok:
                return res.json().get("results", [])
        except Exception as e:
            logger.debug(f"search_users error with cql '{cql}': {e}")
        return []

    def search_pages_containing_text(
        self,
        space_key: str,
        text: str,
        limit: int = 50,
        space_keys: Optional[List[str]] = None,
    ) -> List[str]:
        """対象スペース群内で指定文字列（旧DB ID 等）を本文に含むページID一覧を CQL 検索で返す。"""
        spaces = list(dict.fromkeys(str(s).strip() for s in (space_keys or [space_key]) if str(s or "").strip()))
        if not spaces or not text:
            return []
        safe_text = str(text).replace('"', '\\"')
        if len(spaces) == 1:
            safe_space = spaces[0].replace('"', '\\"')
            space_clause = f'space = "{safe_space}"'
        else:
            quoted = ", ".join('"' + s.replace('"', '\\"') + '"' for s in spaces)
            space_clause = f"space IN ({quoted})"
        cql = f'{space_clause} AND type = "page" AND text ~ "{safe_text}"'
        url = f"{self.base_url}/rest/api/content/search"
        page_ids: List[str] = []
        next_url: Optional[str] = url
        is_first = True
        visited_urls: Set[str] = set()
        try:
            for _ in range(20):
                if not next_url or next_url in visited_urls:
                    break
                visited_urls.add(next_url)
                if is_first:
                    res = self._http_request("get", next_url, action="search_pages_containing_text", params={"cql": cql, "limit": limit}, auth=self.auth, timeout=20)
                    is_first = False
                else:
                    res = self._http_request("get", next_url, action="search_pages_containing_text", auth=self.auth, timeout=20)
                if not res.ok:
                    break
                data = res.json() or {}
                results = data.get("results", []) or []
                for item in results:
                    pid = str(item.get("id") or "").strip()
                    if pid and pid not in page_ids:
                        page_ids.append(pid)
                next_link = (data.get("_links") or {}).get("next")
                if next_link and results:
                    next_url = self._resolve_next_link(next_link)
                else:
                    next_url = None
        except Exception as e:
            logger.debug(f"search_pages_containing_text error ({spaces}, {text}): {e}")
        return page_ids

    def _get_direct_child_pages_v2(self, parent_id: str, limit: int = 100) -> List[str]:
        """v2 direct-children API (/api/v2/pages/{id}/direct-children) で直下の子ページID一覧を取得する。"""
        if not parent_id:
            return []
        child_ids: List[str] = []
        next_url: Optional[str] = f"{self.base_url}/api/v2/pages/{parent_id}/direct-children"
        is_first = True
        visited: Set[str] = set()
        try:
            for _ in range(20):
                if not next_url or next_url in visited:
                    break
                visited.add(next_url)
                if is_first:
                    res = self._http_request(
                        "get", next_url, action=f"get_direct_child_pages_v2({parent_id})", params={"limit": limit}, auth=self.auth, timeout=20
                    )
                    is_first = False
                else:
                    res = self._http_request(
                        "get", next_url, action=f"get_direct_child_pages_v2({parent_id})", auth=self.auth, timeout=20
                    )
                if not res.ok:
                    break
                data = res.json() or {}
                results = data.get("results") or []
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    item_type = str(item.get("type") or "page").strip().lower()
                    if item_type == "page":
                        cid = str(item.get("id") or "").strip()
                        if cid and cid not in child_ids:
                            child_ids.append(cid)
                next_link = (data.get("_links") or {}).get("next")
                if next_link and results:
                    next_url = self._resolve_next_link(next_link)
                else:
                    next_url = None
        except Exception as e:
            logger.debug(f"get_direct_child_pages_v2 error ({parent_id}): {e}")
        return child_ids

    def get_direct_child_pages(self, parent_id: str, limit: int = 100) -> List[str]:
        """指定ページ／DB直下の子ページID一覧を取得する。"""
        if not parent_id:
            return []
        if self._prefer_v2_content_read:
            return self._get_direct_child_pages_v2(parent_id, limit=limit)
        child_ids: List[str] = []
        url = f"{self.base_url}/rest/api/content/{parent_id}/child/page"
        start = 0
        try:
            while True:
                res = self._http_request("get", url, action=f"get_direct_child_pages({parent_id})", params={"limit": limit, "start": start}, auth=self.auth, timeout=20)
                if res.status_code in (401, 403, 410) and start == 0:
                    self._prefer_v2_content_read = True
                    return self._get_direct_child_pages_v2(parent_id, limit=limit)
                if not res.ok:
                    break
                data = res.json() or {}
                results = data.get("results") or []
                for item in results:
                    cid = str((item or {}).get("id") or "").strip()
                    if cid and cid not in child_ids:
                        child_ids.append(cid)
                if len(results) < limit:
                    break
                start += len(results)
        except Exception as e:
            logger.debug(f"get_direct_child_pages error ({parent_id}): {e}")
        return child_ids

    def get_direct_child_databases(self, parent_id: str, limit: int = 100) -> List[str]:
        """指定ページ直下に配置されたネイティブ Database の ID 一覧を v2 direct-children API で取得する。"""
        if not parent_id:
            return []
        db_ids: List[str] = []
        next_url: Optional[str] = f"{self.base_url}/api/v2/pages/{parent_id}/direct-children"
        is_first = True
        visited: Set[str] = set()
        try:
            for _ in range(20):
                if not next_url or next_url in visited:
                    break
                visited.add(next_url)
                if is_first:
                    res = self._http_request(
                        "get",
                        next_url,
                        action=f"get_direct_child_databases({parent_id})",
                        params={"limit": limit},
                        auth=self.auth,
                        timeout=20,
                    )
                    is_first = False
                else:
                    res = self._http_request(
                        "get",
                        next_url,
                        action=f"get_direct_child_databases({parent_id})",
                        auth=self.auth,
                        timeout=20,
                    )
                if not res.ok:
                    break
                data = res.json() or {}
                results = data.get("results") or []
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    if str(item.get("type") or "").strip().lower() == "database":
                        cid = str(item.get("id") or "").strip()
                        if cid and cid not in db_ids:
                            db_ids.append(cid)
                next_link = (data.get("_links") or {}).get("next")
                if next_link and results:
                    next_url = self._resolve_next_link(next_link)
                else:
                    next_url = None
        except Exception as e:
            logger.debug(f"get_direct_child_databases error ({parent_id}): {e}")
        return db_ids

    def get_current_user(self) -> Optional[Dict[str, Any]]:
        """現在のAPI認証ユーザー情報を取得する。"""
        url = f"{self.base_url}/rest/api/user/current"
        try:
            res = self._http_request("get", url, action="get_current_user", auth=self.auth, timeout=15)
            if res.ok:
                return res.json()
            logger.warning(f"Failed to get current user: {res.status_code} - {res.text}")
        except Exception as e:
            logger.warning(f"Failed to get current user: {e}")
        return None

    def set_page_private(self, page_id: str, account_id: Optional[str] = None) -> bool:
        """ページを移行実行者のみが閲覧・編集可能なプライベート権限（read, update制限）に設定する。"""
        if not account_id:
            user_info = self.get_current_user()
            if user_info:
                account_id = user_info.get("accountId")
        if not account_id:
            logger.warning(f"Could not determine current user accountId. Skipping private restriction for page {page_id}.")
            return False

        url = f"{self.base_url}/rest/api/content/{page_id}/restriction"
        payload = [
            {
                "operation": "read",
                "restrictions": {
                    "user": [{"type": "known", "accountId": account_id}],
                    "group": [],
                },
            },
            {
                "operation": "update",
                "restrictions": {
                    "user": [{"type": "known", "accountId": account_id}],
                    "group": [],
                },
            },
        ]
        try:
            res = self._http_request("put", url, action=f"set_page_private({page_id})", json=payload, auth=self.auth, headers=self.headers, timeout=15)
            if res.ok:
                logger.info(f"Successfully set private restriction (read/update) for page {page_id} to user {account_id}")
                return True
            else:
                logger.warning(f"Failed to set private restriction for page {page_id}: {res.status_code} - {res.text}")
                return False
        except Exception as e:
            logger.warning(f"Error setting private restriction for page {page_id}: {e}")
            return False


def _compute_subtree_weights(root_node: Any) -> Dict[int, int]:
    """ツリー全体の各ノードのサブツリー規模（自ノード＋全子孫数）をボトムアップで算出する。"""
    weights: Dict[int, int] = {}
    if not root_node:
        return weights
    stack: List[Tuple[Any, bool]] = [(root_node, False)]
    while stack:
        cur, visited = stack.pop()
        if visited:
            total = 1
            for ch in (getattr(cur, "children", None) or []):
                total += weights.get(id(ch), 1)
            weights[id(cur)] = total
        else:
            stack.append((cur, True))
            for ch in (getattr(cur, "children", None) or []):
                stack.append((ch, False))
    return weights


def _compute_attachment_priority_stats(
    root_node: Any,
) -> Tuple[Dict[int, int], Dict[int, int], Dict[int, int]]:
    """ツリー全体の各ノードについて (direct_att, peak_att, subtree_att) をボトムアップで算出する。
    - direct_att : 当該ノード自身の添付ファイル件数
    - peak_att   : 当該ノードまたは配下単一ノードに存在する最大直接添付件数
    - subtree_att: 当該ノード＋全子孫の添付ファイル合計件数
    """
    direct_counts: Dict[int, int] = {}
    peak_counts: Dict[int, int] = {}
    subtree_counts: Dict[int, int] = {}
    if not root_node:
        return direct_counts, peak_counts, subtree_counts
    stack: List[Tuple[Any, bool]] = [(root_node, False)]
    while stack:
        cur, visited = stack.pop()
        if visited:
            own_direct = _count_blocks_attachments(getattr(cur, "blocks", None))
            seen_child_ids: Set[int] = set()
            for sub in (getattr(cur, "_aggregated_subpages", None) or []):
                sid = id(sub)
                if sid in seen_child_ids:
                    continue
                seen_child_ids.add(sid)
                own_direct += _count_row_attachments(sub)
            total_sub = own_direct
            max_peak = own_direct
            for ch in (getattr(cur, "children", None) or []):
                cid = id(ch)
                if cid in seen_child_ids:
                    continue
                seen_child_ids.add(cid)
                total_sub += subtree_counts.get(cid, 0)
                max_peak = max(max_peak, peak_counts.get(cid, 0))
            nid = id(cur)
            direct_counts[nid] = own_direct
            peak_counts[nid] = max_peak
            subtree_counts[nid] = total_sub
        else:
            stack.append((cur, True))
            for ch in (getattr(cur, "children", None) or []):
                stack.append((ch, False))
    return direct_counts, peak_counts, subtree_counts


def _compute_subtree_attachments(root_node: Any) -> Dict[int, int]:
    """ツリー全体の各ノードのサブツリー内添付ファイル合計件数（自ノード＋全子孫）をボトムアップで算出する。"""
    return _compute_attachment_priority_stats(root_node)[2]


class _SiblingReorderTracker:
    """同一親配下の子タスク群が全件完了したタイミングで1回だけ並び替えコールバックを実行するトラッカー。"""

    def __init__(self, count: int, on_all_done):
        self._lock = threading.Lock()
        self._remaining = count
        self._failed = False
        self._on_all_done = on_all_done

    def mark_one_done(self, ok: bool = True) -> None:
        should_run = False
        with self._lock:
            if not ok:
                self._failed = True
            self._remaining -= 1
            if self._remaining == 0 and not self._failed:
                should_run = True
        if should_run:
            self._on_all_done()


class _Pass1PriorityScheduler:
    """Pass 1 の並行タスクを単一ワーカースレッドプール＋優先度付きキューで実行するスケジューラ。
    優先度:
      1. peak_attachment_count 降順（配下または自身に最大級の添付ファイルを持つページを最優先）
      2. ページ枠作成済みかつ直接添付あり（即アップロード開始できるページを親通過より先行）
      3. direct_attachment_count 降順（ページ自身の直接添付数が多い方を優先）
      4. attachment_count 降順（サブツリー全体の添付数合計が多いブランチを先行）
      5. depth 降順（深いノードを優先＝DFS方向・空ページ早期確定・メモリ早期解放）
      6. subtree_weight 降順（配下規模が大きいブランチを先行させ終盤の片寄りを防ぐ）
      7. seq 昇順（投入順）
    """

    def __init__(self, importer: "ConfluenceImporter", max_workers: int, continue_on_error: bool = False):
        self._importer = importer
        self._max_workers = max(1, int(max_workers))
        self._continue_on_error = bool(continue_on_error)
        self._pq: "queue.PriorityQueue[Tuple[Tuple[int, int, int, int, int, int, int], Any, str, str]]" = queue.PriorityQueue()
        self._seq = itertools.count()
        self._cond = threading.Condition()
        self._in_flight = 0
        self._closed = False
        self._shutdown_started = False
        self._first_error: Optional[BaseException] = None
        self._threads: List[threading.Thread] = []
        for idx in range(self._max_workers):
            t = threading.Thread(target=self._worker_loop, name=f"pass1-worker-{idx + 1}", daemon=True)
            t.start()
            self._threads.append(t)

    def is_aborted(self) -> bool:
        with self._cond:
            return bool(self._closed or self._first_error is not None)

    def submit(
        self,
        fn,
        depth: int,
        weight: int,
        label: str = "",
        node_type: str = "page",
        attachment_count: int = 0,
        direct_attachment_count: Optional[int] = None,
        peak_attachment_count: Optional[int] = None,
        has_shell: bool = False,
    ) -> bool:
        with self._cond:
            if self._closed or self._first_error is not None:
                return False
            self._in_flight += 1
            sub_att = int(attachment_count)
            dir_att = int(direct_attachment_count) if direct_attachment_count is not None else 0
            peak_att = (
                int(peak_attachment_count)
                if peak_attachment_count is not None
                else max(sub_att, dir_att)
            )
            shelled_with_att = 1 if (has_shell and dir_att > 0) else 0
            prio = (
                -peak_att,
                -shelled_with_att,
                -dir_att,
                -sub_att,
                -int(depth),
                -int(weight),
                next(self._seq),
            )
            self._pq.put((prio, fn, label, node_type))
            self._cond.notify_all()
            return True

    def _worker_loop(self) -> None:
        dash = self._importer.dashboard
        cm = self._importer.cancel_manager
        while True:
            _, fn, label, node_type = self._pq.get()
            if fn is None:
                return
            try:
                with self._cond:
                    abort = self._first_error is not None
                if not abort:
                    if cm is not None:
                        cm.check_cancelled()
                    if dash:
                        dash.set_worker_busy(label, node_type=node_type)
                    fn()
            except Exception as e:
                if self._continue_on_error and not isinstance(e, MigrationCancelledException):
                    logger.error(f"Pass 1 worker error [{label}]: {e}")
                    with self._importer._lock:
                        if not hasattr(self._importer, "pass1_errors") or self._importer.pass1_errors is None:
                            self._importer.pass1_errors = []
                        self._importer.pass1_errors.append({
                            "node_id": "",
                            "title": str(label or ""),
                            "node_type": str(node_type or ""),
                            "error": str(e),
                        })
                    if self._importer.telemetry:
                        self._importer.telemetry.record_error(e, context=f"Pass 1 worker [{label}]")
                else:
                    with self._cond:
                        if self._first_error is None:
                            self._first_error = e
                        self._closed = True
                        self._cond.notify_all()
            finally:
                if dash:
                    dash.set_worker_idle()
                with self._cond:
                    self._in_flight -= 1
                    if self._in_flight <= 0 or self._first_error is not None:
                        self._cond.notify_all()

    def wait_until_done(self, shutdown_when_done: bool = True, on_poll=None) -> None:
        dash = self._importer.dashboard
        cm = self._importer.cancel_manager
        while True:
            if on_poll is not None:
                on_poll()
            with self._cond:
                if self._in_flight <= 0 or self._first_error is not None:
                    err = self._first_error
                    break
                if cm is not None:
                    try:
                        cm.check_cancelled()
                    except Exception as ce:
                        self._first_error = ce
                        self._closed = True
                        err = ce
                        break
                rem = self._in_flight
            if dash and threading.current_thread() is threading.main_thread():
                dash.set_main_task(f"Pass 1: 優先度キュー並行処理中 (残タスク: {rem} 件)")
            with self._cond:
                if self._in_flight > 0 and self._first_error is None:
                    self._cond.wait(timeout=0.5)
        if shutdown_when_done:
            self.shutdown()
        if err is not None:
            raise err

    def shutdown(self) -> None:
        with self._cond:
            if self._shutdown_started:
                return
            self._shutdown_started = True
            self._closed = True
            while True:
                try:
                    _, fn, _, _ = self._pq.get_nowait()
                    if fn is not None:
                        self._in_flight = max(0, self._in_flight - 1)
                except queue.Empty:
                    break
            for _ in range(self._max_workers):
                self._pq.put(((999999999, 999999999, next(self._seq)), None, "", ""))
            self._cond.notify_all()
        for t in self._threads:
            if t is not threading.current_thread():
                t.join()


class ConfluenceImporter:
    def __init__(
        self,
        url: str,
        username: str,
        token: str,
        space_key: str,
        checkpoint: Optional[Any] = None,
        cancel_manager: Optional[Any] = None,
        telemetry: Optional[Any] = None,
        page_workers: int = 8,
        timezone: Optional[Union[str, datetime.tzinfo]] = None,
        dashboard: Optional[Any] = None,
        user_mapper: Optional[Any] = None,
        metadata_template: Optional[str] = None,
        private_mode: bool = False,
        prune_blocks_on_pass2: bool = False,
        title_prefix: Optional[str] = None,
        external_mapping: Optional[Union[str, List[str]]] = None,
        individual_db_child_threshold: int = 0,
        db_mode_overrides: Optional[Dict[str, str]] = None,
        db_consolidations: Optional[Dict[str, str]] = None,
        aggregate_row_subpages: bool = False,
        row_subpage_max_blocks: int = 50,
        registry_path: Optional[str] = None,
        link_registry_paths: Optional[Union[str, List[str]]] = None,
        fallback_db_view_table: bool = False,
        only_unmigrated: bool = False,
        verify_resume_remote: bool = True,
        api_url: Optional[str] = None,
        db_put_url: Optional[str] = None,
        db_put_user: Optional[str] = None,
        db_put_token: Optional[str] = None,
        max_db_create_cells: Optional[int] = None,
        db_max_cells_overrides: Optional[Dict[str, int]] = None,
        skip_notion_ids: Optional[Set[str]] = None,
        duplicate_title_threshold: int = DEFAULT_DUPLICATE_TITLE_THRESHOLD,
        flagged_duplicate_titles: Optional[Set[str]] = None,
        keep_unsuffixed_ids: Optional[Set[str]] = None,
        sequential_conflict_limit: int = DEFAULT_SEQUENTIAL_CONFLICT_LIMIT,
        auto_static_table: bool = False,
        static_table_max_rows: int = DEFAULT_STATIC_TABLE_MAX_ROWS,
        static_table_max_cols: int = DEFAULT_STATIC_TABLE_MAX_COLS,
        allow_external_download: bool = False,
        backward_resolve_scope: str = "all",
        skip_attachments: bool = False,
        notion_token: Optional[str] = None,
        api_backfill_dir: Optional[str] = None,
        backfill_in_step2: bool = False,
        backfill_workers: int = 4,
        backfill_rate_limit: float = 3.0,
        backfill_max_full_scan_rows: int = 1000,
    ):
        self.space_key = space_key
        self.checkpoint = checkpoint
        self.cancel_manager = cancel_manager
        self.telemetry = telemetry
        self.allow_external_download: bool = bool(allow_external_download)
        self.skip_attachments: bool = bool(skip_attachments)
        self.notion_token: str = str(notion_token or "").strip()
        self.api_backfill_dir: str = str(api_backfill_dir or "").strip()
        self.backfill_in_step2: bool = bool(backfill_in_step2)
        self.backfill_workers: int = max(1, int(backfill_workers or 1))
        self.backfill_rate_limit: float = float(backfill_rate_limit or 3.0)
        self.backfill_max_full_scan_rows: int = max(0, int(backfill_max_full_scan_rows if backfill_max_full_scan_rows is not None else 1000))
        self._backfill_lock = threading.Lock()
        self._backfill_pending_ids: Set[str] = set()
        self._backfill_ready_ids: Set[str] = set()
        self._backfill_deferred_dbs: Dict[str, Tuple[PageNode, Optional[str], bool, bool, int]] = {}
        self._backfill_done_queue: List[str] = []
        self._backfill_thread_done = threading.Event()
        self._backfill_active: bool = False
        scope_norm = str(backward_resolve_scope or "all").strip().lower()
        self.backward_resolve_scope: str = scope_norm if scope_norm in ("all", "current_run", "none") else "all"
        self.page_workers = max(1, page_workers)
        self.dashboard = dashboard
        self.user_mapper = user_mapper
        self.metadata_template = metadata_template
        self.private_mode = private_mode
        self.prune_blocks_on_pass2 = prune_blocks_on_pass2
        self.title_prefix = title_prefix or ""
        self.duplicate_title_threshold: int = max(0, int(duplicate_title_threshold or 0))
        self.flagged_duplicate_titles: Set[str] = {
            normalize_title_key(t, title_prefix=self.title_prefix)
            for t in (flagged_duplicate_titles or set())
            if str(t or "").strip()
        }
        self.keep_unsuffixed_ids: Set[str] = set()
        for kid in (keep_unsuffixed_ids or set()):
            s = str(kid or "").strip()
            if s:
                self.keep_unsuffixed_ids.add(s)
                nk = normalize_notion_id(s)
                if nk:
                    self.keep_unsuffixed_ids.add(nk)
        self.sequential_conflict_limit: int = max(
            1, int(sequential_conflict_limit or DEFAULT_SEQUENTIAL_CONFLICT_LIMIT)
        )
        self.auto_static_table: bool = bool(auto_static_table)
        self.static_table_max_rows: int = max(1, int(static_table_max_rows or DEFAULT_STATIC_TABLE_MAX_ROWS))
        self.static_table_max_cols: int = max(1, int(static_table_max_cols or DEFAULT_STATIC_TABLE_MAX_COLS))
        self._auto_static_table_ids: Optional[Set[str]] = None
        self.individual_db_child_threshold = max(0, int(individual_db_child_threshold or 0))
        self.max_db_create_cells: int = (
            MAX_CONFLUENCE_DB_CREATE_CELLS
            if max_db_create_cells is None
            else max(0, int(max_db_create_cells))
        )
        self.db_mode_overrides: Dict[str, str] = dict(db_mode_overrides) if db_mode_overrides else {}
        self.db_max_cells_overrides: Dict[str, int] = {
            (normalize_notion_id(k) or k): max(0, int(v))
            for k, v in (db_max_cells_overrides or {}).items()
            if k
        }
        self.db_consolidations: Dict[str, str] = dict(db_consolidations) if db_consolidations else {}
        self.aggregate_row_subpages: bool = bool(aggregate_row_subpages)
        self.row_subpage_max_blocks: int = max(1, int(row_subpage_max_blocks or 50))
        self.registry_path: Optional[str] = registry_path
        if isinstance(link_registry_paths, str):
            self.link_registry_paths: List[str] = [p.strip() for p in link_registry_paths.split(",") if p.strip()]
        else:
            self.link_registry_paths = list(link_registry_paths) if link_registry_paths else []
        self.fallback_db_view_table: bool = bool(fallback_db_view_table)
        self.only_unmigrated: bool = bool(only_unmigrated)
        self.skip_notion_ids: Set[str] = {
            normalize_notion_id(x) for x in (skip_notion_ids or ()) if x and normalize_notion_id(x)
        }
        self._skipped_existing_ids: Set[str] = set()
        self.external_migration_map: Dict[str, Dict[str, Any]] = {}
        self._external_db_updates: Dict[str, Dict[str, Any]] = {}
        self._external_db_views_fetched: Set[str] = set()
        self._external_db_view_attempted: Set[Tuple[str, str]] = set()
        self._registry_data: Dict[str, Any] = empty_registry()
        self._raw_titles_by_id: Dict[str, str] = {}
        self._resolved_references_log: List[Dict[str, Any]] = []
        self._resolved_consolidations: Dict[str, str] = {}
        self._consolidated_row_aliases: Dict[str, str] = {}
        self.verify_resume_remote = bool(verify_resume_remote)
        self._current_user_account_id: Optional[str] = None
        from src.timezone_util import resolve_timezone, format_iso_datetime
        self.timezone = resolve_timezone(timezone)
        self._lock = threading.RLock()
        self._slot_lock = threading.Lock()
        self._converter_lock = threading.Lock()
        self._defer_db_view_provisioning: bool = False
        self._pending_db_view_tasks: List[Dict[str, Any]] = []
        self._pass1_body_hashes: Dict[str, str] = {}
        self._pass1_emoji_ok: Set[str] = set()
        self._pass1_scheduler: Optional["_Pass1PriorityScheduler"] = None
        self._continue_on_pass1_error: bool = False
        self._subtree_weights: Dict[int, int] = {}
        self._direct_attachments: Dict[int, int] = {}
        self._peak_attachments: Dict[int, int] = {}
        self._subtree_attachments: Dict[int, int] = {}
        self._available_parallel_slots = self.page_workers
        self._parent_locks: Dict[str, threading.Lock] = {}
        self._reserved_titles: Set[str] = set()
        self._reserved_titles_cf: Set[str] = set()
        self._reserved_titles_sync_len: int = 0
        self._node_to_title: Dict[str, str] = {}
        self._attachment_page_titles: Dict[str, str] = {}
        self._attachment_progress: Dict[str, Dict[str, int]] = {}
        self._verified_resume_remote: Dict[str, bool] = {}
        self._db_view_requirements: Dict[str, Dict[str, Any]] = {}
        self._pending_db_csv_notices: Dict[str, List[Dict[str, Any]]] = {}
        self._pending_db_csv_notice_removals: Dict[str, List[Dict[str, Any]]] = {}
        self._row_subpage_agg_nodes: List[PageNode] = []
        self._recreated_db_id_map: Dict[str, Tuple[str, str]] = {}
        self._recreated_db_notion_ids: Set[str] = set()
        self.pass2_errors: List[Dict[str, str]] = []
        db_put_auth = (db_put_user, db_put_token) if (db_put_user and db_put_token) else None
        self.client = ConfluenceClient(
            api_url or url,
            username,
            token,
            web_url=url,
            db_put_base_url=db_put_url,
            db_put_auth=db_put_auth,
            cancel_manager=cancel_manager,
        )
        if self.private_mode:
            current_user = self.client.get_current_user()
            if current_user:
                self._current_user_account_id = current_user.get("accountId")
            if self._current_user_account_id:
                logger.info(f"Private mode active: Root page will be restricted to accountId: {self._current_user_account_id}")
            else:
                warn_msg = "Private mode active, but could not determine current user accountId. Will retry at root node creation."
                logger.warning(warn_msg)
                if self.telemetry:
                    self.telemetry.record_warning(warn_msg)
        conv_kwargs = {"timezone": self.timezone, "user_mapper": self.user_mapper}
        if self.metadata_template is not None:
            conv_kwargs["metadata_template"] = self.metadata_template
        self.converter = NotionToConfluenceConverter(**conv_kwargs)
        self.converter.confluence_base_url = self.client.web_url
        self.converter.space_key = self.space_key
        self.converter.external_migration_map = self.external_migration_map
        self.converter.fallback_db_view_table = self.fallback_db_view_table
        self.converter.skip_attachments = self.skip_attachments
        self.converter.emit_unresolved_markers = bool(self.registry_path)
        self.migration_map: Dict[str, Dict[str, Any]] = {}
        self._shell_created_claims: Dict[str, str] = {}
        self._resumed_remote_misses: Set[Tuple[str, str]] = set()
        self._resumed_remote_resolved: Dict[str, Dict[str, Any]] = {}

        if self.checkpoint:
            existing_map = self.checkpoint.get_migration_map()
            if existing_map:
                self.migration_map = existing_map
                for n_id, info in existing_map.items():
                    c_title = info.get("title")
                    if c_title:
                        self._reserved_titles.add(c_title)
                        self._node_to_title[n_id] = c_title
                logger.info(f"Initialized migration map with {len(existing_map)} nodes from checkpoint ({len(self._reserved_titles)} titles reserved).")
            get_shell_map = getattr(self.checkpoint, "get_shell_created_map", None)
            if callable(get_shell_map):
                shell_map = get_shell_map() or {}
                for n_id, info in shell_map.items():
                    if not isinstance(info, dict):
                        continue
                    c_title = info.get("title")
                    c_id = info.get("confluence_id")
                    if c_title:
                        self._reserved_titles.add(c_title)
                    if c_id:
                        norm_nid = normalize_notion_id(n_id) or n_id
                        self._shell_created_claims[norm_nid] = str(c_id)
                if shell_map:
                    logger.info(f"Reserved {len(shell_map)} shell_created page title(s)/ID(s) from checkpoint.")
            get_rrc = getattr(self.checkpoint, "get_remote_resolution_cache", None)
            if callable(get_rrc):
                try:
                    cached_misses, cached_resolved = get_rrc()
                    if isinstance(cached_misses, set):
                        self._resumed_remote_misses = set(cached_misses)
                    if isinstance(cached_resolved, dict):
                        self._resumed_remote_resolved = {
                            str(k): dict(v) for k, v in cached_resolved.items() if isinstance(v, dict)
                        }
                except Exception as e:
                    logger.debug(f"Could not load remote resolution cache from checkpoint: {e}")

        self._cached_space_id: Optional[str] = None
        if external_mapping:
            self._preload_external_mapping(external_mapping)

        if self.registry_path or self.link_registry_paths:
            self._preload_registries(self.registry_path, self.link_registry_paths)

    def _resolve_space_id_with_recovery(self) -> str:
        """ジョブ実行中に Confluence Space ID をキャッシュ付きで取得し、一時失敗時は回復待ちを継続する。"""
        with self._lock:
            if self._cached_space_id:
                return self._cached_space_id

        raw_cap = (os.environ.get("NOTION_MIG_SPACE_ID_MAX_WAIT_SEC") or "").strip()
        try:
            max_wait_sec = max(0.0, float(raw_cap)) if raw_cap else 0.0
        except ValueError:
            max_wait_sec = 0.0

        attempt = 0
        total_waited = 0.0
        started_at = time.monotonic()

        while True:
            if self.cancel_manager is not None:
                self.cancel_manager.check_cancelled()
            err_detail = ""
            try:
                space_id = self.client.get_space_id(self.space_key)
                if space_id:
                    sid_str = str(space_id)
                    with self._lock:
                        self._cached_space_id = sid_str
                    if attempt > 0:
                        logger.info(
                            f"[SPACE-ID-RECOVERED] Resolved Confluence Space ID for '{self.space_key}': "
                            f"{sid_str} (待機回数={attempt}回, 累計待機={total_waited:.0f}s)"
                        )
                    return sid_str
            except Exception as exc:
                if not isinstance(exc, _REQUEST_EXCEPTION_BASE) and not is_dns_resolution_error(exc):
                    raise
                err_detail = f": {exc}"

            wait_s = min(30.0, 5.0 * (2 ** min(attempt, 3)))
            elapsed = max(total_waited, time.monotonic() - started_at)
            if max_wait_sec > 0.0 and elapsed >= max_wait_sec:
                raise RuntimeError(f"Could not resolve Confluence Space ID for space key '{self.space_key}'.")
            logger.warning(
                f"[SPACE-ID-WAIT] Could not resolve Confluence Space ID for space key '{self.space_key}'; "
                f"retrying in {wait_s:.0f}s (待機回数={attempt + 1}, 累計={elapsed:.0f}s){err_detail}"
            )
            _sleep_cancelable(wait_s, cancel_manager=self.cancel_manager, sleep_fn=time.sleep)
            total_waited += wait_s
            attempt += 1

    def _web_base_url(self) -> str:
        """ブラウザ表示・リンク生成用の Confluence ベース URL を返す。"""
        w = getattr(self.client, "web_url", None)
        return w if isinstance(w, str) and w else self.client.base_url

    def _preload_registries(
        self, registry_path: Optional[str], link_registry_paths: List[str]
    ) -> int:
        """双方向レジストリ(--registry)および参照用レジストリ(--link-registry)を external_migration_map へ読み込む。"""
        if registry_path and os.path.exists(registry_path):
            try:
                self._registry_data = load_registry_file(registry_path, default_space_key=self.space_key)
            except Exception as e:
                logger.warning(f"Failed to load registry file {registry_path}: {e}")
                self._registry_data = empty_registry()

        all_paths: List[str] = []
        if registry_path and os.path.exists(registry_path):
            all_paths.append(registry_path)
        for p in link_registry_paths or []:
            if p and p not in all_paths:
                all_paths.append(p)

        ext_map, extra_unresolved = load_external_registry_maps(all_paths, default_space_key=self.space_key)
        for k, entry in ext_map.items():
            ext_entry = dict(entry)
            ext_entry["_is_external_registry"] = True
            self.external_migration_map[k] = ext_entry
            if hasattr(self, "converter") and ext_entry.get("title"):
                if not hasattr(self.converter, "id_to_title_map") or self.converter.id_to_title_map is None:
                    self.converter.id_to_title_map = {}
                self.converter.id_to_title_map.setdefault(k, ext_entry["title"])

        if not self._registry_data.get("unresolved_references") and extra_unresolved:
            self._registry_data["unresolved_references"] = extra_unresolved

        if hasattr(self, "converter"):
            self.converter.external_migration_map = self.external_migration_map
        return len(self.external_migration_map)

    @staticmethod
    def _build_title_lookup_index(
        entries: Any,
        *,
        include_raw_title: bool = False,
    ) -> Tuple[Dict[Tuple[str, str], Tuple[int, Dict[str, Any]]], Dict[Tuple[str, str], Tuple[int, Dict[str, Any]]]]:
        """マップエントリ群から (node_type, title)/(node_type, norm_title) -> (初出順, entry) のO(1)索引を構築する。"""
        exact_idx: Dict[Tuple[str, str], Tuple[int, Dict[str, Any]]] = {}
        norm_idx: Dict[Tuple[str, str], Tuple[int, Dict[str, Any]]] = {}
        norm_cache: Dict[str, str] = {}
        seq = 0
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            ntype = entry.get("node_type")
            if not ntype:
                continue
            cands = (entry.get("title", ""), entry.get("raw_title", "")) if include_raw_title else (entry.get("title", ""),)
            for cand in cands:
                if not cand:
                    continue
                ek = (ntype, cand)
                if ek not in exact_idx:
                    exact_idx[ek] = (seq, entry)
                nt = norm_cache.get(cand)
                if nt is None:
                    nt = normalize_db_title(cand)
                    norm_cache[cand] = nt
                if nt:
                    nk = (ntype, nt)
                    if nk not in norm_idx:
                        norm_idx[nk] = (seq, entry)
            seq += 1
        return exact_idx, norm_idx

    @staticmethod
    def _query_title_lookup_index(
        exact_idx: Dict[Tuple[str, str], Tuple[int, Dict[str, Any]]],
        norm_idx: Dict[Tuple[str, str], Tuple[int, Dict[str, Any]]],
        clean_t: str,
        allowed_types: Tuple[str, ...],
        norm_cache: Optional[Dict[str, str]] = None,
    ) -> Optional[Dict[str, Any]]:
        if not clean_t:
            return None
        if norm_cache is not None:
            norm_t = norm_cache.get(clean_t)
            if norm_t is None:
                norm_t = normalize_db_title(clean_t)
                norm_cache[clean_t] = norm_t
        else:
            norm_t = normalize_db_title(clean_t)
        best_seq: Optional[int] = None
        best_entry: Optional[Dict[str, Any]] = None
        for nt_type in allowed_types:
            hit_e = exact_idx.get((nt_type, clean_t))
            if hit_e is not None and (best_seq is None or hit_e[0] < best_seq):
                best_seq, best_entry = hit_e
            if norm_t:
                hit_n = norm_idx.get((nt_type, norm_t))
                if hit_n is not None and (best_seq is None or hit_n[0] < best_seq):
                    best_seq, best_entry = hit_n
        return best_entry

    def _lookup_external_entry(
        self,
        candidate_ids: Optional[List[str]] = None,
        candidate_title: Optional[str] = None,
        allowed_types: Tuple[str, ...] = ("database", "page"),
    ) -> Optional[Dict[str, Any]]:
        """external_migration_map から ID またはタイトル(title/raw_title)一致でエントリを検索する。"""
        if not self.external_migration_map:
            return None
        for cid in candidate_ids or []:
            if not cid:
                continue
            norm = normalize_notion_id(cid)
            entry = self.external_migration_map.get(cid) or self.external_migration_map.get(norm)
            if entry and entry.get("node_type") in allowed_types:
                return entry
        if candidate_title:
            clean_t = candidate_title.strip()
            fast_idx = getattr(self, "_fast_ref_lookup_indexes", None)
            if fast_idx is not None:
                return self._query_title_lookup_index(
                    fast_idx["ext_exact"],
                    fast_idx["ext_norm"],
                    clean_t,
                    allowed_types,
                    norm_cache=fast_idx["norm_cache"],
                )
            norm_t = normalize_db_title(clean_t)
            for entry in self.external_migration_map.values():
                if entry.get("node_type") not in allowed_types:
                    continue
                for cand in (entry.get("title", ""), entry.get("raw_title", "")):
                    if not cand:
                        continue
                    norm_m = normalize_db_title(cand)
                    if cand == clean_t or (norm_t and norm_m == norm_t):
                        return entry
        return None

    def _ensure_external_db_views(
        self, db_entry: Dict[str, Any], requested_views: List[Dict[str, Any]]
    ) -> None:
        """過去実行で移行済みの外部DBに対し、今回要求されたビュー(Board/Gallery/Group by等)が未作成なら動的に作成する。"""
        if not db_entry or not db_entry.get("confluence_id") or not requested_views:
            return
        db_conf_id = str(db_entry["confluence_id"])
        db_lock = self._get_parent_lock(f"ext_db_views:{db_conf_id}")
        with db_lock:
            self._ensure_external_db_views_for_db(db_entry, requested_views)

    def _ensure_external_db_views_for_db(
        self, db_entry: Dict[str, Any], requested_views: List[Dict[str, Any]]
    ) -> None:
        """DB単位ロック下で外部DBの不足ビュー確認・作成を行う（self._lockはメモリ状態読み書きのみに限定しDB間並列化を維持）。"""
        db_conf_id = str(db_entry["confluence_id"])
        with self._lock:
            conf_views = dict(db_entry.get("views") or {})
            views_info = list(db_entry.get("views_info") or [])
            fetched_dbs = getattr(self, "_external_db_views_fetched", None)
            if fetched_dbs is None:
                fetched_dbs = set()
                self._external_db_views_fetched = fetched_dbs
            attempted_views = getattr(self, "_external_db_view_attempted", None)
            if attempted_views is None:
                attempted_views = set()
                self._external_db_view_attempted = attempted_views
            need_fetch = (not views_info) and (db_conf_id not in fetched_dbs) and hasattr(self.client, "get_database_views")

        changed = False
        # リモートの最新ビュー一覧をDB単位で取得（一時エラー時は重複作成を防ぐため作成へ進まない）
        if need_fetch:
            try:
                remote_views = self.client.get_database_views(db_conf_id) or []
            except Exception as e:
                logger.warning(f"Could not fetch remote views for external DB {db_conf_id}; skipping view creation to avoid duplicates: {e}")
                return
            with self._lock:
                self._external_db_views_fetched.add(db_conf_id)
            for rv in remote_views:
                if isinstance(rv, dict) and rv.get("name") and rv.get("id"):
                    conf_views[rv["name"]] = rv["id"]
                    if rv not in views_info:
                        views_info.append(rv)
                        changed = True

        can_create = hasattr(self.client, "create_database_view")
        for req in requested_views:
            if not isinstance(req, dict):
                continue
            v_type = (req.get("type") or "table").lower()
            v_name = (req.get("name") or "").strip()
            v_cfg = req.get("configuration") or {}
            group_by = v_cfg.get("group_by") if isinstance(v_cfg, dict) else None
            prop_name = group_by.get("property_name") if isinstance(group_by, dict) else None

            if v_type == "board" or "ボード" in v_name:
                sig = (db_conf_id, "board")
                with self._lock:
                    if sig in self._external_db_view_attempted:
                        continue
                    has_board = any(v.get("type") == "board" for v in views_info if isinstance(v, dict)) or any(
                        "ボード" in k or "board" in k.lower() for k in conf_views
                    )
                    if has_board or not can_create:
                        continue
                    self._external_db_view_attempted.add(sig)
                target_name = v_name or (f"ボード ({prop_name})" if prop_name else "ボード")
                created = self.client.create_database_view(
                    db_conf_id,
                    view_name=target_name,
                    layout="board",
                    return_pending_on_put_ok=True,
                )
                if created and isinstance(created, dict) and created.get("id"):
                    conf_views[target_name] = created["id"]
                    views_info.append({"id": created["id"], "name": target_name, "type": "board"})
                    changed = True

            elif v_type == "gallery" or "ギャラリー" in v_name:
                sig = (db_conf_id, "gallery")
                with self._lock:
                    if sig in self._external_db_view_attempted:
                        continue
                    has_gallery = any(v.get("type") == "gallery" for v in views_info if isinstance(v, dict)) or any(
                        "ギャラリー" in k or "gallery" in k.lower() for k in conf_views
                    )
                    if has_gallery or not can_create:
                        continue
                    self._external_db_view_attempted.add(sig)
                target_name = v_name or "ギャラリー"
                created = self.client.create_database_view(
                    db_conf_id,
                    view_name=target_name,
                    layout="gallery",
                    return_pending_on_put_ok=True,
                )
                if created and isinstance(created, dict) and created.get("id"):
                    conf_views[target_name] = created["id"]
                    views_info.append({"id": created["id"], "name": target_name, "type": "gallery"})
                    changed = True

            elif prop_name:
                sig = (db_conf_id, f"group:{prop_name}")
                with self._lock:
                    if sig in self._external_db_view_attempted:
                        continue
                    has_grouped = any(k.startswith(f"{prop_name}: ") for k in conf_views)
                    if has_grouped or not can_create:
                        continue
                    self._external_db_view_attempted.add(sig)
                for gval in ("未着手", "進行中", "完了"):
                    g_view_name = f"{prop_name}: {gval}"
                    created = self.client.create_database_view(
                        db_conf_id,
                        view_name=g_view_name,
                        layout="table",
                        return_pending_on_put_ok=True,
                    )
                    if created and isinstance(created, dict) and created.get("id"):
                        conf_views[g_view_name] = created["id"]
                        views_info.append({"id": created["id"], "name": g_view_name, "type": "table"})
                        changed = True

        if changed:
            with self._lock:
                db_entry["views"] = conf_views
                db_entry["views_info"] = views_info
                nid = normalize_notion_id(db_entry.get("notion_id")) or db_conf_id
                self._external_db_updates[nid] = db_entry

    def _preload_external_mapping(self, external_mapping_paths: Union[str, List[str]]) -> int:
        """先行移行の実行結果マッピングファイル (migration_result.json 等) を読み込み、初期マップへ反映する。"""
        if not external_mapping_paths:
            return 0
        if isinstance(external_mapping_paths, str):
            paths = [p.strip() for p in external_mapping_paths.split(",") if p.strip()]
        else:
            paths = list(external_mapping_paths)

        loaded_count = 0
        for p in paths:
            if not os.path.exists(p):
                logger.warning(f"External mapping file not found: {p}")
                continue
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                mapping_dict = data.get("mapping", data) if isinstance(data, dict) else {}
                if not isinstance(mapping_dict, dict):
                    continue

                for nid, ninfo in mapping_dict.items():
                    if not isinstance(ninfo, dict):
                        continue
                    norm_id = str(nid).replace("-", "").lower()
                    title = ninfo.get("title") or ""
                    conf_id = str(ninfo.get("confluence_id")) if ninfo.get("confluence_id") is not None else ""
                    url = ninfo.get("url") or (f"{self._web_base_url()}/spaces/{self.space_key}/pages/{conf_id}" if conf_id else "")
                    node_type = ninfo.get("node_type", "page")

                    entry = {
                        "confluence_id": conf_id,
                        "title": title,
                        "url": url,
                        "node_type": node_type,
                    }
                    inferred_space = str(ninfo.get("space_key") or "").strip() or extract_space_key_from_url(
                        url or ninfo.get("aggregated_detail_page_url")
                    )
                    if inferred_space:
                        entry["space_key"] = inferred_space
                    if "views" in ninfo and isinstance(ninfo["views"], dict):
                        entry["views"] = ninfo["views"]
                    if "views_info" in ninfo and isinstance(ninfo["views_info"], list):
                        entry["views_info"] = ninfo["views_info"]
                    for extra_k in (
                        "aggregated_page_title",
                        "aggregated_anchor",
                        "wrapper_page_id",
                        "aggregated_detail_page_id",
                        "aggregated_detail_page_title",
                        "aggregated_detail_page_url",
                    ):
                        if ninfo.get(extra_k):
                            entry[extra_k] = ninfo[extra_k]

                    self.migration_map[nid] = entry
                    if norm_id != nid:
                        self.migration_map[norm_id] = entry
                    if title:
                        self._reserved_titles.add(title)
                        self._node_to_title[nid] = title
                        self._node_to_title[norm_id] = title
                        if hasattr(self, "converter"):
                            if not hasattr(self.converter, "id_to_title_map") or self.converter.id_to_title_map is None:
                                self.converter.id_to_title_map = {}
                            self.converter.id_to_title_map[nid] = title
                            self.converter.id_to_title_map[norm_id] = title

                    loaded_count += 1
                logger.info(f"Loaded {loaded_count} entries from external mapping: {p}")
            except Exception as e:
                logger.warning(f"Failed to load external mapping {p}: {e}")

        if hasattr(self, "converter"):
            self.converter.migration_map = self.migration_map
        return loaded_count

    def _resolve_remote_database(
        self,
        candidate_ids: Optional[List[str]] = None,
        candidate_title: Optional[str] = None,
        miss_cache: Optional[Set[Tuple[str, Tuple[str, ...], str]]] = None,
        allow_remote_api: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """未登録のデータベース参照について、Confluence API 経由で既存DB（およびそのビュー一覧）を検索・解決して migration_map に動的登録する。"""
        clean_t = (candidate_title or "").strip()
        cand_list = [cid for cid in (candidate_ids or []) if cid]
        miss_key = (
            ("database_title", clean_t)
            if clean_t
            else ("database_id", ",".join(sorted(c.replace("-", "").lower() for c in cand_list)))
        )
        lookup_titles: List[str] = []

        with self._lock:
            for cid in cand_list:
                norm = cid.replace("-", "").lower()
                if cid in self.migration_map and self.migration_map[cid].get("node_type") == "database":
                    return self.migration_map[cid]
                if norm in self.migration_map and self.migration_map[norm].get("node_type") == "database":
                    return self.migration_map[norm]

            if clean_t:
                fast_idx = getattr(self, "_fast_ref_lookup_indexes", None)
                if fast_idx is not None:
                    hit_mm = self._query_title_lookup_index(
                        fast_idx["mm_exact"],
                        fast_idx["mm_norm"],
                        clean_t,
                        ("database",),
                        norm_cache=fast_idx["norm_cache"],
                    )
                    if hit_mm is not None:
                        return hit_mm
                else:
                    norm_t = normalize_db_title(clean_t)
                    for mid, minfo in list(self.migration_map.items()):
                        if minfo.get("node_type") == "database":
                            m_title = minfo.get("title", "")
                            norm_m = normalize_db_title(m_title)
                            if m_title == clean_t or (norm_t and norm_m == norm_t):
                                return minfo

            ext_db = self._lookup_external_entry(
                candidate_ids=cand_list,
                candidate_title=candidate_title,
                allowed_types=("database",),
            )
            if ext_db:
                return ext_db

            if miss_cache is not None and miss_key in miss_cache:
                return None
            if not allow_remote_api:
                return None

            for cid in cand_list:
                known_title = getattr(self, "_node_to_title", {}).get(cid) or (
                    getattr(self.converter, "id_to_title_map", {}).get(cid) if hasattr(self, "converter") else None
                )
                if known_title and known_title != clean_t and known_title not in lookup_titles:
                    lookup_titles.append(known_title)

        # Confluence API による検索（ロック外で並行実行可能にする）
        found_db = None
        lookup_had_error = False
        had_err_fn = getattr(self.client, "had_last_lookup_error", None)
        if candidate_title:
            found_db = self.client.get_database_by_title(
                self.space_key, candidate_title, title_prefix=getattr(self, "title_prefix", ""), use_cache=True
            )
            if not found_db and callable(had_err_fn) and had_err_fn() is True:
                lookup_had_error = True

        if not found_db and lookup_titles:
            for known_title in lookup_titles:
                found_db = self.client.get_database_by_title(
                    self.space_key, known_title, title_prefix=getattr(self, "title_prefix", ""), use_cache=True
                )
                if found_db:
                    break
                if callable(had_err_fn) and had_err_fn() is True:
                    lookup_had_error = True

        if not found_db:
            if miss_cache is not None and not lookup_had_error:
                with self._lock:
                    miss_cache.add(miss_key)
            return None

        conf_id = str(found_db.get("id"))
        real_title = found_db.get("title") or candidate_title or "Remote Database"
        db_url = f"{self._web_base_url()}/spaces/{self.space_key}/database/{conf_id}"

        views_list = self.client.get_database_views(conf_id)
        views_dict = {v["name"]: v["id"] for v in views_list if v.get("name") and v.get("id")}

        db_entry = {
            "confluence_id": conf_id,
            "title": real_title,
            "url": db_url,
            "node_type": "database",
            "views": views_dict,
            "views_info": views_list,
            "_is_remote_resolved": True,
        }

        with self._lock:
            for cid in cand_list:
                self.migration_map[cid] = db_entry
                norm = cid.replace("-", "").lower()
                self.migration_map[norm] = db_entry
                self._node_to_title[cid] = real_title
                self._node_to_title[norm] = real_title
                if hasattr(self, "converter"):
                    if not hasattr(self.converter, "id_to_title_map") or self.converter.id_to_title_map is None:
                        self.converter.id_to_title_map = {}
                    self.converter.id_to_title_map[cid] = real_title
                    self.converter.id_to_title_map[norm] = real_title

            self._reserved_titles.add(real_title)
            if hasattr(self, "converter"):
                self.converter.migration_map = self.migration_map

        logger.info(f"Dynamically resolved remote database [{real_title}] (ID: {conf_id}, views: {list(views_dict.keys())})")
        return db_entry

    def _resolve_remote_page(
        self,
        candidate_ids: Optional[List[str]] = None,
        candidate_title: Optional[str] = None,
        miss_cache: Optional[Set[Tuple[str, Tuple[str, ...], str]]] = None,
        allow_remote_api: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """未登録のページ参照について、Confluence API 経由で既存ページを検索・解決して migration_map に動的登録する。"""
        clean_t = (candidate_title or "").strip()
        cand_list = [cid for cid in (candidate_ids or []) if cid]
        miss_key = (
            ("page_title", clean_t)
            if clean_t
            else ("page_id", ",".join(sorted(c.replace("-", "").lower() for c in cand_list)))
        )
        lookup_titles: List[str] = []

        with self._lock:
            for cid in cand_list:
                norm = cid.replace("-", "").lower()
                if cid in self.migration_map and self.migration_map[cid].get("node_type") in ("page", "database_row"):
                    return self.migration_map[cid]
                if norm in self.migration_map and self.migration_map[norm].get("node_type") in ("page", "database_row"):
                    return self.migration_map[norm]

            if clean_t:
                fast_idx = getattr(self, "_fast_ref_lookup_indexes", None)
                if fast_idx is not None:
                    hit_mm = self._query_title_lookup_index(
                        fast_idx["mm_exact"],
                        fast_idx["mm_norm"],
                        clean_t,
                        ("page", "database_row"),
                        norm_cache=fast_idx["norm_cache"],
                    )
                    if hit_mm is not None:
                        return hit_mm
                else:
                    norm_t = normalize_db_title(clean_t)
                    for mid, minfo in list(self.migration_map.items()):
                        if minfo.get("node_type") in ("page", "database_row"):
                            m_title = minfo.get("title", "")
                            norm_m = normalize_db_title(m_title)
                            if m_title == clean_t or (norm_t and norm_m == norm_t):
                                return minfo

            ext_page = self._lookup_external_entry(
                candidate_ids=cand_list,
                candidate_title=candidate_title,
                allowed_types=("page", "database_row"),
            )
            if ext_page:
                return ext_page

            if miss_cache is not None and miss_key in miss_cache:
                return None
            if not allow_remote_api:
                return None

            for cid in cand_list:
                known_title = getattr(self, "_node_to_title", {}).get(cid) or (
                    getattr(self.converter, "id_to_title_map", {}).get(cid) if hasattr(self, "converter") else None
                )
                if known_title and known_title != clean_t and known_title not in lookup_titles:
                    lookup_titles.append(known_title)

        found_p = None
        lookup_had_error = False
        had_err_fn = getattr(self.client, "had_last_lookup_error", None)
        if candidate_title:
            found_p = self.client.get_page_by_title(
                self.space_key, candidate_title, title_prefix=getattr(self, "title_prefix", ""), cql_fallback=True, use_cache=True
            )
            if not found_p and callable(had_err_fn) and had_err_fn() is True:
                lookup_had_error = True

        if not found_p and lookup_titles:
            for known_title in lookup_titles:
                found_p = self.client.get_page_by_title(
                    self.space_key, known_title, title_prefix=getattr(self, "title_prefix", ""), cql_fallback=True, use_cache=True
                )
                if found_p:
                    break
                if callable(had_err_fn) and had_err_fn() is True:
                    lookup_had_error = True

        if not found_p:
            if miss_cache is not None and not lookup_had_error:
                with self._lock:
                    miss_cache.add(miss_key)
            return None

        conf_id = str(found_p.get("id"))
        real_title = found_p.get("title") or candidate_title or ""
        p_url = f"{self._web_base_url()}/spaces/{self.space_key}/pages/{conf_id}"

        page_entry = {
            "confluence_id": conf_id,
            "title": real_title,
            "url": p_url,
            "node_type": "page",
            "_is_remote_resolved": True,
        }

        with self._lock:
            for cid in cand_list:
                self.migration_map[cid] = page_entry
                norm = cid.replace("-", "").lower()
                self.migration_map[norm] = page_entry
                self._node_to_title[cid] = real_title
                self._node_to_title[norm] = real_title
                if hasattr(self, "converter"):
                    if not hasattr(self.converter, "id_to_title_map") or self.converter.id_to_title_map is None:
                        self.converter.id_to_title_map = {}
                    self.converter.id_to_title_map[cid] = real_title
                    self.converter.id_to_title_map[norm] = real_title

            self._reserved_titles.add(real_title)
            if hasattr(self, "converter"):
                self.converter.migration_map = self.migration_map

        logger.info(f"Dynamically resolved remote page [{real_title}] (ID: {conf_id})")
        return page_entry

    def _resolve_external_and_remote_references(self, root_node: PageNode):
        """ツリー内の未解決 Linked Database View や外部参照について、Confluence上の既存リソースを検索して動的解決する。"""
        from src.converter import extract_uuids

        # 現在移行中のローカルツリー内に存在するDB・ページはリモート検索対象から除外する
        # (Pass 1 前に過去の別プレフィックス移行DBで _node_to_title / migration_map が上書きされるのを防止)
        local_db_ids: Set[str] = set()
        local_db_norm_titles: Set[str] = set()
        local_node_ids: Set[str] = set()
        local_node_norm_titles: Set[str] = set()
        prefix_str = getattr(self, "title_prefix", "") or ""

        def _collect_local_tree(n: PageNode):
            if not n:
                return
            if n.id:
                norm_nid = str(n.id).replace("-", "").lower()
                local_node_ids.add(n.id)
                local_node_ids.add(norm_nid)
                if n.node_type == "database":
                    local_db_ids.add(n.id)
                    local_db_ids.add(norm_nid)
            if n.title:
                raw_t = n.title.strip()
                unpref_t = raw_t[len(prefix_str):].strip() if (prefix_str and raw_t.startswith(prefix_str)) else raw_t
                for t_cand in (raw_t, unpref_t):
                    nt = normalize_db_title(t_cand)
                    if nt:
                        local_node_norm_titles.add(nt)
                        if n.node_type == "database":
                            local_db_norm_titles.add(nt)
            for c in n.children or []:
                _collect_local_tree(c)

        _collect_local_tree(root_node)

        def _is_local_db(c_ids: List[str], title_cand: Optional[str]) -> bool:
            for cid in c_ids or []:
                if cid and (cid in local_db_ids or str(cid).replace("-", "").lower() in local_db_ids):
                    return True
            if title_cand:
                nt = normalize_db_title(title_cand)
                if nt and nt in local_db_norm_titles:
                    return True
            return False

        def _is_local_node(c_ids: List[str], title_cand: Optional[str]) -> bool:
            for cid in c_ids or []:
                if cid and (cid in local_node_ids or str(cid).replace("-", "").lower() in local_node_ids):
                    return True
            if title_cand:
                nt = normalize_db_title(title_cand)
                if nt and nt in local_node_norm_titles:
                    return True
            return False

        miss_cache: Set[Tuple[str, str]] = set(getattr(self, "_resumed_remote_misses", set()) or set())
        prev_misses: Set[Tuple[str, str]] = set(miss_cache)
        prev_remote_count = 0
        resumed_resolved = getattr(self, "_resumed_remote_resolved", {}) or {}
        prev_resolved: Dict[str, Dict[str, Any]] = {
            str(k): dict(v) for k, v in resumed_resolved.items() if isinstance(v, dict)
        }
        if resumed_resolved:
            with self._lock:
                for r_cid, r_entry in resumed_resolved.items():
                    norm_rcid = str(r_cid).replace("-", "").lower()
                    if r_cid in local_node_ids or norm_rcid in local_node_ids:
                        continue
                    if not isinstance(r_entry, dict) or not r_entry.get("confluence_id"):
                        continue
                    restored_entry = dict(r_entry)
                    self.migration_map.setdefault(r_cid, restored_entry)
                    if norm_rcid:
                        self.migration_map.setdefault(norm_rcid, restored_entry)
                    r_title = restored_entry.get("title")
                    if r_title:
                        self._node_to_title.setdefault(r_cid, r_title)
                        if norm_rcid:
                            self._node_to_title.setdefault(norm_rcid, r_title)
                        self._reserved_titles.add(r_title)
                        if hasattr(self, "converter"):
                            if not hasattr(self.converter, "id_to_title_map") or self.converter.id_to_title_map is None:
                                self.converter.id_to_title_map = {}
                            self.converter.id_to_title_map.setdefault(r_cid, r_title)
                            if norm_rcid:
                                self.converter.id_to_title_map.setdefault(norm_rcid, r_title)
                    prev_remote_count += 1
            if hasattr(self, "converter"):
                self.converter.migration_map = self.migration_map
        if prev_misses or prev_remote_count:
            logger.info(
                f"[RESUME] Restored remote resolution cache from checkpoint: "
                f"resolved={prev_remote_count}, misses={len(prev_misses)}"
            )

        pending_lookups: Dict[Tuple[str, str], Tuple[str, List[str], Optional[str]]] = {}

        def _make_lookup_key(kind: str, c_ids: List[str], title_str: Optional[str]) -> Tuple[str, str]:
            clean_s = (title_str or "").strip()
            if clean_s:
                return (f"{kind}_title", clean_s)
            return (f"{kind}_id", ",".join(sorted(str(x).replace("-", "").lower() for x in c_ids if x)))

        def _collect_block_lookups(blocks: List[Dict[str, Any]]) -> None:
            for b in blocks or []:
                b_type = b.get("type", "")
                if b_type == "child_database":
                    c_ids = []
                    if b.get("database_id"):
                        c_ids.append(b["database_id"])
                    if b.get("id"):
                        c_ids.append(b["id"])
                    src_name = b.get("database_title") or (b.get("child_database") or {}).get("title", "")
                    for ds in b.get("data_sources", []):
                        if isinstance(ds, dict):
                            if ds.get("id"):
                                c_ids.append(ds["id"])
                            if not src_name and ds.get("name"):
                                src_name = ds["name"]
                    if not _is_local_db(c_ids, src_name):
                        key = _make_lookup_key("database", c_ids, src_name)
                        if key not in pending_lookups and key not in miss_cache:
                            pending_lookups[key] = ("database", c_ids, src_name)

                elif b_type == "child_page" and b.get("_is_unresolved_external_page"):
                    c_title = (b.get("child_page") or {}).get("title")
                    c_id = b.get("id")
                    c_ids = [c_id] if c_id else []
                    if not _is_local_node(c_ids, c_title):
                        key = _make_lookup_key("page", c_ids, c_title)
                        if key not in pending_lookups and key not in miss_cache:
                            pending_lookups[key] = ("page", c_ids, c_title)

                elif b_type == "link_to_page":
                    lp = b.get("link_to_page", {}) or {}
                    t_id = lp.get("database_id") or lp.get("page_id")
                    t_title = lp.get("title") or b.get("link_title") or b.get("title")
                    if t_id and not (_is_local_db([t_id], t_title) or _is_local_node([t_id], t_title)):
                        for k_kind in ("database", "page"):
                            key = _make_lookup_key(k_kind, [t_id], t_title)
                            if key not in pending_lookups and key not in miss_cache:
                                pending_lookups[key] = (k_kind, [t_id], t_title)

                data = b.get(b_type, {})
                if isinstance(data, dict):
                    rts = data.get("rich_text", [])
                    if isinstance(rts, list):
                        for rt in rts:
                            if not isinstance(rt, dict) or not rt.get("_is_unresolved_external_page"):
                                continue
                            p_id = rt.get("page_id")
                            plain = str(rt.get("plain_text") or (rt.get("text") or {}).get("content", "") or "").strip()
                            link_obj = (rt.get("text") or {}).get("link") if isinstance(rt.get("text"), dict) else None
                            href = (link_obj.get("url") if isinstance(link_obj, dict) else None) or rt.get("href") or ""
                            uuids = extract_uuids(href) if href else []
                            candidate_ids = ([p_id] if p_id else []) + uuids
                            if not _is_local_node(candidate_ids, plain):
                                key = _make_lookup_key("page", candidate_ids, plain)
                                if key not in pending_lookups and key not in miss_cache:
                                    pending_lookups[key] = ("page", candidate_ids, plain)

                if b.get("children_blocks"):
                    _collect_block_lookups(b["children_blocks"])

        nodes_with_blocks: List[PageNode] = []

        def _collect_all_lookups(n: PageNode) -> None:
            if n.blocks:
                nodes_with_blocks.append(n)
                _collect_block_lookups(n.blocks)
            for c in n.children:
                _collect_all_lookups(c)

        _collect_all_lookups(root_node)

        if pending_lookups:
            lookup_items = list(pending_lookups.values())
            total_lookups = len(lookup_items)
            if self.dashboard:
                self.dashboard.set_main_task(f"事前解決中: 外部参照・リモート検索 (0/{total_lookups} 件)")

            def _run_lookup(item: Tuple[str, List[str], Optional[str]]) -> None:
                kind, c_ids, c_title = item
                if kind == "database":
                    self._resolve_remote_database(candidate_ids=c_ids, candidate_title=c_title, miss_cache=miss_cache)
                else:
                    self._resolve_remote_page(candidate_ids=c_ids, candidate_title=c_title, miss_cache=miss_cache)

            lookup_workers = min(max(1, getattr(self, "page_workers", 1)), total_lookups)
            if lookup_workers > 1:
                done_cnt = 0
                with concurrent.futures.ThreadPoolExecutor(max_workers=lookup_workers) as executor:
                    futs = [executor.submit(_run_lookup, it) for it in lookup_items]
                    for fut in concurrent.futures.as_completed(futs):
                        fut.result()
                        done_cnt += 1
                        if self.dashboard and (done_cnt % 10 == 0 or done_cnt == total_lookups):
                            self.dashboard.set_main_task(
                                f"事前解決中: 外部参照・リモート検索 ({done_cnt}/{total_lookups} 件)"
                            )
            else:
                for done_cnt, it in enumerate(lookup_items, 1):
                    _run_lookup(it)
                    if self.dashboard and (done_cnt % 10 == 0 or done_cnt == total_lookups):
                        self.dashboard.set_main_task(
                            f"事前解決中: 外部参照・リモート検索 ({done_cnt}/{total_lookups} 件)"
                        )

        pending_ext_db_views: Dict[str, Tuple[Dict[str, Any], List[Dict[str, Any]]]] = {}

        def _scan_blocks(blocks: List[Dict[str, Any]]) -> bool:
            changed = False
            for b in blocks or []:
                b_type = b.get("type", "")
                if b_type == "child_database":
                    c_ids = []
                    if b.get("database_id"):
                        c_ids.append(b["database_id"])
                    if b.get("id"):
                        c_ids.append(b["id"])
                    src_name = b.get("database_title") or (b.get("child_database") or {}).get("title", "")
                    for ds in b.get("data_sources", []):
                        if isinstance(ds, dict):
                            if ds.get("id"):
                                c_ids.append(ds["id"])
                            if not src_name and ds.get("name"):
                                src_name = ds["name"]

                    if _is_local_db(c_ids, src_name):
                        if b.pop("_is_unresolved_external_db", None) is not None:
                            changed = True
                        continue
                    resolved = self._resolve_remote_database(
                        candidate_ids=c_ids,
                        candidate_title=src_name,
                        miss_cache=miss_cache,
                        allow_remote_api=False,
                    )
                    if resolved:
                        if b.pop("_is_unresolved_external_db", None) is not None:
                            changed = True
                        if resolved.get("_is_external_registry") and b.get("views"):
                            db_cid = str(resolved.get("confluence_id") or "")
                            if db_cid:
                                entry_pair = pending_ext_db_views.setdefault(db_cid, (resolved, []))
                                entry_pair[1].extend(b.get("views", []))

                elif b_type == "child_page":
                    c_title = (b.get("child_page") or {}).get("title")
                    c_id = b.get("id")
                    if b.get("_is_unresolved_external_page"):
                        if _is_local_node([c_id] if c_id else [], c_title):
                            b.pop("_is_unresolved_external_page", None)
                            changed = True
                            continue
                        resolved_p = self._resolve_remote_page(
                            candidate_ids=[c_id] if c_id else [],
                            candidate_title=c_title,
                            miss_cache=miss_cache,
                            allow_remote_api=False,
                        )
                        if resolved_p:
                            b.pop("_is_unresolved_external_page", None)
                            changed = True

                elif b_type == "link_to_page":
                    lp = b.get("link_to_page", {}) or {}
                    t_id = lp.get("database_id") or lp.get("page_id")
                    t_title = lp.get("title") or b.get("link_title") or b.get("title")
                    if t_id:
                        if _is_local_db([t_id], t_title) or _is_local_node([t_id], t_title):
                            if b.pop("_is_unresolved_external_db", None) is not None:
                                changed = True
                            if b.pop("_is_unresolved_external_page", None) is not None:
                                changed = True
                            continue
                        resolved_db = self._resolve_remote_database(
                            candidate_ids=[t_id],
                            candidate_title=t_title,
                            miss_cache=miss_cache,
                            allow_remote_api=False,
                        )
                        if resolved_db:
                            if b.pop("_is_unresolved_external_db", None) is not None:
                                changed = True
                        else:
                            resolved_p = self._resolve_remote_page(
                                candidate_ids=[t_id],
                                candidate_title=t_title,
                                miss_cache=miss_cache,
                                allow_remote_api=False,
                            )
                            if resolved_p:
                                if b.pop("_is_unresolved_external_page", None) is not None:
                                    changed = True

                # rich_text 内のリンク・参照の動的解決
                data = b.get(b_type, {})
                if isinstance(data, dict):
                    rts = data.get("rich_text", [])
                    if isinstance(rts, list):
                        for rt in rts:
                            if not isinstance(rt, dict):
                                continue
                            if rt.get("_is_unresolved_external_page"):
                                p_id = rt.get("page_id")
                                plain = str(rt.get("plain_text") or (rt.get("text") or {}).get("content", "") or "").strip()
                                link_obj = (rt.get("text") or {}).get("link") if isinstance(rt.get("text"), dict) else None
                                href = (link_obj.get("url") if isinstance(link_obj, dict) else None) or rt.get("href") or ""
                                uuids = extract_uuids(href) if href else []
                                candidate_ids = ([p_id] if p_id else []) + uuids
                                if _is_local_node(candidate_ids, plain):
                                    rt.pop("_is_unresolved_external_page", None)
                                    changed = True
                                    continue
                                resolved_p = self._resolve_remote_page(
                                    candidate_ids=candidate_ids,
                                    candidate_title=plain,
                                    miss_cache=miss_cache,
                                    allow_remote_api=False,
                                )
                                if resolved_p:
                                    rt.pop("_is_unresolved_external_page", None)
                                    changed = True

                if b.get("children_blocks"):
                    if _scan_blocks(b["children_blocks"]):
                        changed = True
            return changed

        total_scan = len(nodes_with_blocks)
        if self.dashboard and total_scan > 0:
            self.dashboard.set_main_task(f"事前解決中: 参照フラグ反映中 (0/{total_scan} ページ)")
        # 参照フラグ反映中は migration_map / external_migration_map を更新しないため、
        # O(1) タイトル索引を1回だけ構築して線形走査・重複正規化を排除する
        with self._lock:
            mm_exact, mm_norm = self._build_title_lookup_index(
                self.migration_map.values(), include_raw_title=False
            )
            ext_exact, ext_norm = self._build_title_lookup_index(
                (self.external_migration_map or {}).values(), include_raw_title=True
            )
        prev_fast_idx = getattr(self, "_fast_ref_lookup_indexes", None)
        self._fast_ref_lookup_indexes = {
            "mm_exact": mm_exact,
            "mm_norm": mm_norm,
            "ext_exact": ext_exact,
            "ext_norm": ext_norm,
            "norm_cache": {},
        }
        try:
            for idx, n in enumerate(nodes_with_blocks, 1):
                # 2パス走査: 1パス目で解決があった場合のみ2パス目でIDのみのlink_to_page等を再解消（API呼び出しなし）
                if _scan_blocks(n.blocks):
                    _scan_blocks(n.blocks)
                if self.dashboard and (idx % 50 == 0 or idx == total_scan):
                    self.dashboard.set_main_task(f"事前解決中: 参照フラグ反映中 ({idx}/{total_scan} ページ)")
        finally:
            self._fast_ref_lookup_indexes = prev_fast_idx

        # 外部レジストリ DB の不足ビュー確認・作成は、DB単位に重複排除して最後に1回ずつ（並列可）実行
        if pending_ext_db_views:
            ext_db_items = list(pending_ext_db_views.values())
            total_ext_dbs = len(ext_db_items)
            if self.dashboard:
                self.dashboard.set_main_task(f"事前解決中: 外部DBビュー確認 (0/{total_ext_dbs} 件)")
            ext_workers = min(max(1, getattr(self, "page_workers", 1)), total_ext_dbs)
            if ext_workers > 1:
                done_ext = 0
                with concurrent.futures.ThreadPoolExecutor(max_workers=ext_workers) as executor:
                    futs = [executor.submit(self._ensure_external_db_views, ent, vlist) for ent, vlist in ext_db_items]
                    for fut in concurrent.futures.as_completed(futs):
                        fut.result()
                        done_ext += 1
                        if self.dashboard and (done_ext % 5 == 0 or done_ext == total_ext_dbs):
                            self.dashboard.set_main_task(f"事前解決中: 外部DBビュー確認 ({done_ext}/{total_ext_dbs} 件)")
            else:
                for done_ext, (ent, vlist) in enumerate(ext_db_items, 1):
                    self._ensure_external_db_views(ent, vlist)
                    if self.dashboard and (done_ext % 5 == 0 or done_ext == total_ext_dbs):
                        self.dashboard.set_main_task(f"事前解決中: 外部DBビュー確認 ({done_ext}/{total_ext_dbs} 件)")

        set_rrc = getattr(self.checkpoint, "set_remote_resolution_cache", None) if self.checkpoint else None
        if callable(set_rrc):
            with self._lock:
                remote_resolved = {
                    str(mid): dict(minfo)
                    for mid, minfo in self.migration_map.items()
                    if isinstance(minfo, dict) and minfo.get("_is_remote_resolved")
                }
            if miss_cache != prev_misses or remote_resolved != prev_resolved:
                try:
                    set_rrc(miss_cache, remote_resolved, force_save=True)
                except CheckpointWriteError:
                    raise
                except Exception as e:
                    logger.debug(f"Could not save remote resolution cache: {e}")

    @staticmethod
    def _extract_db_field_values(db_node: PageNode, field_name: str) -> List[str]:
        """データベースノードの子行から指定フィールドのユニーク値一覧をソート済みで抽出する。"""
        field_vals: Set[str] = set()
        for child in getattr(db_node, "children", []) or []:
            p_val = getattr(child, "properties", {}).get(field_name)
            if isinstance(p_val, dict):
                val = p_val.get("value")
                if isinstance(val, list):
                    for item in val:
                        lbl = (item.get("label") or item.get("name")) if isinstance(item, dict) else str(item)
                        if lbl:
                            field_vals.add(str(lbl).strip())
                elif val is not None and str(val).strip():
                    field_vals.add(str(val).strip())
            elif p_val is not None and str(p_val).strip():
                field_vals.add(str(p_val).strip())
        return sorted(v for v in field_vals if v)

    @staticmethod
    def _analyze_database_view_requirements(root_node: PageNode) -> Dict[str, Dict[str, Any]]:
        """ツリー全体を事前スキャンし、各データベースに対して他ページから参照されているビュー要件を収集する。"""
        db_by_norm_id: Dict[str, str] = {}
        db_by_title: Dict[str, str] = {}

        def _collect_dbs(n: PageNode):
            if n.node_type == "database":
                norm_id = n.id.replace("-", "").lower()
                db_by_norm_id[norm_id] = norm_id
                if n.title:
                    s_title = str(n.title).strip()
                    db_by_title[s_title] = norm_id
                    norm_t = normalize_db_title(s_title)
                    if norm_t and norm_t not in db_by_title:
                        db_by_title[norm_t] = norm_id
            for c in n.children:
                _collect_dbs(c)

        _collect_dbs(root_node)
        if not db_by_norm_id:
            return {}

        reqs: Dict[str, Dict[str, Any]] = {}

        def _ensure_req(db_norm_id: str) -> Dict[str, Any]:
            if db_norm_id not in reqs:
                reqs[db_norm_id] = {
                    "needs_board": False,
                    "board_fields": set(),
                    "needs_gallery": False,
                    "group_by_fields": set(),
                    "requested_contexts": set(),
                    "embedded_views": [],
                }
            return reqs[db_norm_id]

        def _resolve_db_norm_id(candidate_ids: List[str], candidate_title: str = "") -> Optional[str]:
            for cid in candidate_ids:
                if cid:
                    nid = str(cid).replace("-", "").lower()
                    if nid in db_by_norm_id:
                        return nid
            if candidate_title:
                if candidate_title in db_by_title:
                    return db_by_title[candidate_title]
                norm_c = normalize_db_title(candidate_title)
                if norm_c and norm_c in db_by_title:
                    return db_by_title[norm_c]
                for m_title, nid in db_by_title.items():
                    norm_m = normalize_db_title(m_title)
                    if norm_m and (norm_m.endswith(norm_c) or norm_c.endswith(norm_m)):
                        return nid
            return None

        def _extract_plain(rt_list: List[Dict[str, Any]]) -> str:
            return "".join(t.get("plain_text", "") or t.get("text", {}).get("content", "") for t in (rt_list or [])).strip()

        def _scan_blocks(blocks: List[Dict[str, Any]], page_title: str, inherited_heading: str = ""):
            current_heading = inherited_heading
            for b in blocks or []:
                b_type = b.get("type", "")
                if b_type in ("heading_1", "heading_2", "heading_3"):
                    h_txt = _extract_plain(b.get(b_type, {}).get("rich_text", []))
                    if h_txt:
                        current_heading = h_txt
                elif b_type == "toggle":
                    t_txt = _extract_plain(b.get("toggle", {}).get("rich_text", []))
                    if b.get("children_blocks"):
                        _scan_blocks(b["children_blocks"], page_title, inherited_heading=(t_txt or current_heading))
                    continue

                if b_type == "child_database" and b.get("is_linked_database"):
                    c_ids = []
                    if b.get("database_id"):
                        c_ids.append(b["database_id"])
                    if b.get("id"):
                        c_ids.append(b["id"])
                    data_sources = b.get("data_sources", [])
                    src_name = ""
                    for ds in data_sources:
                        if isinstance(ds, dict):
                            if ds.get("id"):
                                c_ids.append(ds["id"])
                            if not src_name and ds.get("name"):
                                src_name = ds["name"]
                    target_db = _resolve_db_norm_id(c_ids, src_name)
                    if target_db:
                        r = _ensure_req(target_db)
                        if page_title:
                            r["requested_contexts"].add(page_title)
                        if current_heading:
                            r["requested_contexts"].add(current_heading)
                        for v in b.get("views", []) or []:
                            v_name = v.get("name", "") or ""
                            v_type = (v.get("type") or "").lower()
                            v_cfg = v.get("configuration", {}) or {}
                            gb = v_cfg.get("group_by")
                            gb_prop = gb.get("property_name") if isinstance(gb, dict) else None
                            if v_name:
                                r["requested_contexts"].add(v_name)
                                if v_type != "board" and "ボード" not in v_name and "board" not in v_name.lower() and "カンバン" not in v_name:
                                    ev_layout = "gallery" if (v_type == "gallery" or "ギャラリー" in v_name or "gallery" in v_name.lower()) else "table"
                                    if not any(ev["name"] == v_name for ev in r["embedded_views"]):
                                        r["embedded_views"].append({"name": v_name, "layout": ev_layout})
                            if v_type == "board" or "ボード" in v_name or "board" in v_name.lower() or "カンバン" in v_name:
                                r["needs_board"] = True
                                if gb_prop:
                                    r["board_fields"].add(gb_prop)
                            elif v_type == "gallery" or "ギャラリー" in v_name or "gallery" in v_name.lower():
                                r["needs_gallery"] = True
                            if gb_prop and v_type != "board":
                                r["group_by_fields"].add(gb_prop)

                elif b_type == "link_to_page":
                    lp = b.get("link_to_page", {}) or {}
                    target_id = lp.get("page_id") or lp.get("database_id")
                    target_db = _resolve_db_norm_id([target_id] if target_id else [])
                    if target_db:
                        r = _ensure_req(target_db)
                        if page_title:
                            r["requested_contexts"].add(page_title)
                        if current_heading:
                            r["requested_contexts"].add(current_heading)
                        ctx_lower = f"{current_heading} {page_title}".lower()
                        if any(kw in ctx_lower for kw in ("ボード", "カンバン", "board")):
                            r["needs_board"] = True
                        if any(kw in ctx_lower for kw in ("ギャラリー", "カード", "gallery")):
                            r["needs_gallery"] = True

                if b.get("children_blocks"):
                    _scan_blocks(b["children_blocks"], page_title, inherited_heading=current_heading)

        def _traverse_pages(n: PageNode):
            if n.blocks:
                _scan_blocks(n.blocks, n.title or "")
            for c in n.children:
                _traverse_pages(c)

        _traverse_pages(root_node)
        return reqs

    @staticmethod
    def _extract_notion_view_filters(
        view_cfg: Dict[str, Any],
        prop_id_to_name: Dict[str, str],
        multi_props: List[str],
        sanitize_fn: Optional[Any] = None,
        id_to_title_map: Optional[Dict[str, str]] = None,
        migration_map: Optional[Dict[str, Dict[str, Any]]] = None,
        relation_props: Optional[Set[str]] = None,
        select_props: Optional[Set[str]] = None,
        valid_field_names: Optional[Set[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Notion Views API の filter / quick_filters を Confluence add_filter 形式へ変換する。"""
        op_map = {
            "equals": "=",
            "does_not_equal": "!=",
            "contains": "contains",
            "does_not_contain": "!=",
            "greater_than": ">",
            "less_than": "<",
            "greater_than_or_equal_to": ">=",
            "less_than_or_equal_to": "<=",
            "before": "<",
            "after": ">",
            "on_or_before": "<=",
            "on_or_after": ">=",
        }
        results: List[Dict[str, Any]] = []
        rel_props = relation_props or set()

        def _resolve_field_name(raw_key: str) -> str:
            name = prop_id_to_name.get(raw_key, raw_key)
            if sanitize_fn:
                name = sanitize_fn(name) or name
            return name

        def _resolve_relation_value(raw_val: Any) -> Optional[str]:
            if isinstance(raw_val, dict):
                raw_val = raw_val.get("id") or raw_val.get("value") or raw_val.get("name")
            if raw_val is None:
                return None
            s_val = str(raw_val).strip()
            if not s_val:
                return None
            norm_val = s_val.replace("-", "").lower()
            if migration_map:
                m = migration_map.get(s_val) or migration_map.get(norm_val)
                if not m:
                    for k, v in migration_map.items():
                        if str(k).replace("-", "").lower() == norm_val:
                            m = v
                            break
                if isinstance(m, dict) and m.get("title"):
                    return str(m["title"])
            if id_to_title_map:
                t = id_to_title_map.get(s_val) or id_to_title_map.get(norm_val)
                if not t:
                    for k, v in id_to_title_map.items():
                        if str(k).replace("-", "").lower() == norm_val:
                            t = v
                            break
                if t:
                    return str(t)
            return s_val

        def _parse_condition(field_key: str, cond_body: Dict[str, Any]) -> None:
            if not isinstance(cond_body, dict) or not field_key:
                return
            field_name = _resolve_field_name(field_key)
            if str(field_name).startswith("notion://"):
                return
            if valid_field_names is not None and field_name not in valid_field_names:
                return
            is_rel_field = field_name in rel_props or field_key in rel_props
            sel_set = select_props or set()
            for p_type, spec in cond_body.items():
                if p_type in ("property", "timestamp") or not isinstance(spec, dict):
                    continue
                is_relation = (p_type == "relation") or is_rel_field
                is_select_like = (
                    p_type in ("select", "multi_select", "status")
                    or field_name in sel_set
                    or field_key in sel_set
                    or field_name in multi_props
                )
                for notion_op, val in spec.items():
                    if notion_op == "is_empty" and val is True:
                        # Confluence Cloud の select/multi_select/status は空値フィルタを HTTP 400 で拒否する
                        if not is_select_like:
                            results.append({"field": field_name, "operator": "=", "value": ""})
                        continue
                    if notion_op == "is_not_empty" and val is True:
                        if not is_select_like:
                            results.append({"field": field_name, "operator": "!=", "value": ""})
                        continue
                    if notion_op not in op_map or val is None:
                        continue
                    conf_op = op_map[notion_op]
                    if p_type == "multi_select" or field_name in multi_props:
                        if notion_op in ("equals", "contains"):
                            conf_op = "contains"
                    if is_relation:
                        items = val if isinstance(val, list) else [val]
                        for item_val in items:
                            resolved_title = _resolve_relation_value(item_val)
                            if resolved_title is not None and (resolved_title != "" or not is_select_like):
                                results.append({"field": field_name, "operator": conf_op, "value": resolved_title})
                        continue
                    if isinstance(val, (dict, list)):
                        continue
                    val_str = str(val).lower() if isinstance(val, bool) else str(val)
                    if is_select_like and val_str == "":
                        continue
                    results.append({"field": field_name, "operator": conf_op, "value": val_str})

        def _walk_filter(node: Any) -> None:
            if not isinstance(node, dict):
                return
            if "and" in node and isinstance(node["and"], list):
                for item in node["and"]:
                    _walk_filter(item)
                return
            if "or" in node and isinstance(node["or"], list):
                for item in node["or"]:
                    _walk_filter(item)
                return
            prop_key = node.get("property") or node.get("timestamp")
            if prop_key:
                _parse_condition(str(prop_key), node)

        _v_cfg = view_cfg.get("configuration") or {}
        _walk_filter(view_cfg.get("filter") or _v_cfg.get("filter"))
        quick_filters = view_cfg.get("quick_filters") or _v_cfg.get("quick_filters")
        if isinstance(quick_filters, dict):
            for q_key, q_cond in quick_filters.items():
                if isinstance(q_cond, dict):
                    _parse_condition(str(q_key), q_cond)
                elif isinstance(q_cond, list):
                    for item in q_cond:
                        if isinstance(item, dict):
                            _parse_condition(str(q_key), item)
        return results

    def _apply_api_views_config(
        self,
        confluence_page_id: str,
        node: PageNode,
        views_config: List[Dict[str, Any]],
        existing_views: List[Dict[str, Any]],
        single_props: List[str],
        multi_props: List[str],
    ) -> None:
        """--enrich-via-api で取得した Notion Views API 定義を Confluence データベースへ反映する。"""
        schema = node.properties.get("schema") or {}
        prop_id_to_name: Dict[str, str] = {}
        relation_props: Set[str] = set()
        for pname, pinfo in schema.items():
            if isinstance(pinfo, dict):
                if pinfo.get("id"):
                    prop_id_to_name[str(pinfo["id"])] = pname
                if pinfo.get("type") == "relation":
                    relation_props.add(pname)
                    if sanitize_fn := getattr(self.converter, "_sanitize_db_field_name", None):
                        s_name = sanitize_fn(pname)
                        if s_name:
                            relation_props.add(s_name)
                    if pinfo.get("id"):
                        relation_props.add(str(pinfo["id"]))
        for vc in views_config:
            for cp in (vc.get("configuration") or {}).get("properties") or []:
                if isinstance(cp, dict) and cp.get("property_id") and cp.get("property_name"):
                    prop_id_to_name[str(cp["property_id"])] = str(cp["property_name"])

        sanitize_fn = getattr(self.converter, "_sanitize_db_field_name", None)
        valid_field_names: Optional[Set[str]] = None
        select_like_props: Set[str] = set(single_props) | set(multi_props)
        if schema:
            valid_field_names = set()
            for pname, pinfo in schema.items():
                raw_n = str(pname).strip()
                if not raw_n:
                    continue
                san_n = sanitize_fn(raw_n) if sanitize_fn else raw_n
                valid_field_names.add(raw_n)
                if san_n:
                    valid_field_names.add(san_n)
                if isinstance(pinfo, dict) and pinfo.get("type") in ("select", "multi_select", "status"):
                    select_like_props.add(raw_n)
                    if san_n:
                        select_like_props.add(san_n)
            title_col = node.properties.get("title_column")
            if title_col:
                raw_tc = str(title_col).strip()
                valid_field_names.add(raw_tc)
                if sanitize_fn:
                    san_tc = sanitize_fn(raw_tc)
                    if san_tc:
                        valid_field_names.add(san_tc)
            valid_field_names.update(single_props)
            valid_field_names.update(multi_props)

        existing_names = {(v.get("name") or "").strip() for v in existing_views if v.get("name")}
        existing_board_names = {(v.get("name") or "").strip() for v in existing_views if v.get("type") == "board"}
        existing_sort_fields_by_view: Dict[str, Set[str]] = {}
        for ev in existing_views:
            ev_name = (ev.get("name") or "").strip()
            if not ev_name:
                continue
            s_set: Set[str] = set()
            for es in ev.get("sorts") or ev.get("sort") or []:
                if isinstance(es, dict):
                    sf = es.get("field") or es.get("fieldName") or es.get("property")
                    if sf:
                        s_set.add(str(sf).strip())
            if s_set:
                existing_sort_fields_by_view[ev_name] = s_set
        has_gallery_view = any(v.get("type") == "gallery" or "ギャラリー" in v.get("name", "") for v in existing_views)
        skipped_invalid_sorts = 0
        skipped_dup_sorts = 0
        pending_batch_views: List[Dict[str, Any]] = []
        DB_VIEW_BATCH_SIZE = 50

        def _record_view_warning(msg: str) -> None:
            logger.warning(msg)
            if self.telemetry:
                self.telemetry.record_warning(msg)
            if self.dashboard:
                self.dashboard.record_warning(msg)

        def _apply_filters_sorts_to_existing_view(
            view_name: str,
            view_filters: List[Dict[str, Any]],
            view_sorts: List[Dict[str, Any]],
        ) -> None:
            already_sorted = existing_sort_fields_by_view.get(view_name, set())
            eff_sorts = [s for s in view_sorts if str(s.get("field") or "").strip() not in already_sorted]
            if not view_filters and not eff_sorts:
                return
            v_cell = _escape_db_csv_cell(view_name)
            metadata_lines = ["<metadata>"]
            if view_filters:
                dedup_f: List[Dict[str, Any]] = []
                seen_fk: Set[Tuple[str, str, str]] = set()
                for f in view_filters:
                    fk = (str(f["field"]), str(f.get("operator", "=")), str(f.get("value", "")))
                    if fk not in seen_fk:
                        seen_fk.add(fk)
                        dedup_f.append(f)
                filter_exprs = [
                    f"['{_escape_db_expr_token(f['field'])}' {f.get('operator', '=')} '{_escape_db_expr_token(f['value'])}']"
                    for f in dedup_f
                ]
                metadata_lines.append(
                    f"add_filter,{v_cell},{_escape_db_csv_cell(dedup_f[0]['field'])},{_quote_db_csv_expr(','.join(filter_exprs))}"
                )
            seen_sf: Set[str] = set()
            for s in eff_sorts:
                sf = str(s["field"]).strip()
                if not sf or sf in seen_sf:
                    continue
                seen_sf.add(sf)
                direction = "desc" if s.get("direction") == "desc" else "asc"
                expr = f"['{_escape_db_expr_token(sf)}' {direction}]"
                metadata_lines.append(f"add_sort,{v_cell},{_escape_db_csv_cell(sf)},{_quote_db_csv_expr(expr)}")
            metadata_lines.append("</metadata>")
            csv_body = "\n".join(metadata_lines + ["<data>", "operation_type,entry_index", "</data>"])
            if isinstance(self.client, ConfluenceClient):
                r_put, get_err_status = self.client.put_database_csv_metadata(confluence_page_id, csv_body, timeout=60)
                if r_put is None:
                    _record_view_warning(
                        f"DB [{node.title}] ({confluence_page_id}) の既存ビュー [{view_name}] へのフィルタ/ソート適用に失敗しました "
                        f"(DB取得 HTTP {get_err_status})"
                    )
                    return
            else:
                url_get = f"{self.client._db_put_base_url}/api/v2/databases/{confluence_page_id}"
                r_get = _request_db_v2_with_retry("GET", url_get, auth=self.client._db_put_auth, timeout=30)
                if not r_get.ok:
                    _record_view_warning(
                        f"DB [{node.title}] ({confluence_page_id}) の既存ビュー [{view_name}] へのフィルタ/ソート適用に失敗しました "
                        f"(DB取得 HTTP {r_get.status_code})"
                    )
                    return
                cur_v = r_get.json().get("version", {}).get("number", 1)
                r_put = _request_db_v2_with_retry(
                    "PUT",
                    url_get,
                    auth=self.client._db_put_auth,
                    json={"id": str(confluence_page_id), "version": {"number": cur_v + 1}, "body": {"representation": "csv", "value": csv_body}},
                    timeout=60,
                )
            if r_put.ok:
                existing_sort_fields_by_view.setdefault(view_name, set()).update(seen_sf)
                logger.info(
                    f"Applied filters/sorts to existing view [{view_name}] on DB [{node.title}] "
                    f"({confluence_page_id}): filters={view_filters}, sorts={eff_sorts}"
                )
            elif "Sort already exists" in (r_put.text or ""):
                logger.info(
                    f"Skipped duplicate sort on existing view [{view_name}] on DB [{node.title}] ({confluence_page_id})."
                )
            else:
                _record_view_warning(
                    f"DB [{node.title}] ({confluence_page_id}) の既存ビュー [{view_name}] へのフィルタ/ソート適用に失敗しました: "
                    f"HTTP {r_put.status_code} - {r_put.text}"
                )

        def _is_non_empty_single_prop(field_name: str) -> bool:
            rows = [
                ch for ch in (getattr(node, "children", None) or [])
                if getattr(ch, "node_type", "") == "database_row" and not self.is_empty_database_row(ch)
            ]
            if not rows:
                return True
            for ch in rows:
                props = getattr(ch, "properties", None) or {}
                pobj = props.get(field_name)
                if not isinstance(pobj, dict):
                    return False
                val = pobj.get("value")
                if val is None or str(val).strip() == "":
                    return False
            return True

        logger.info(f"Applying {len(views_config)} API view configs for [{node.title}]")
        for vc in views_config:
            v_name = (vc.get("name") or "").strip() or "Untitled"
            v_type = (vc.get("type") or "table").strip().lower()
            v_cfg = vc.get("configuration") or {}
            filters = self._extract_notion_view_filters(
                vc,
                prop_id_to_name,
                multi_props,
                sanitize_fn=sanitize_fn,
                id_to_title_map=getattr(self.converter, "id_to_title_map", None),
                migration_map=self.migration_map,
                relation_props=relation_props,
                select_props=select_like_props,
                valid_field_names=valid_field_names,
            )

            sorts: List[Dict[str, Any]] = []
            seen_sort_fields: Set[str] = set()
            for s in (vc.get("sorts") or v_cfg.get("sorts") or []):
                if not isinstance(s, dict):
                    continue
                raw_prop = s.get("property_name") or s.get("property")
                if not raw_prop:
                    continue
                f_name = prop_id_to_name.get(str(raw_prop), str(raw_prop))
                if sanitize_fn:
                    f_name = sanitize_fn(f_name) or f_name
                if str(f_name).startswith("notion://"):
                    skipped_invalid_sorts += 1
                    continue
                if valid_field_names is not None and f_name not in valid_field_names:
                    skipped_invalid_sorts += 1
                    continue
                if f_name in seen_sort_fields:
                    skipped_dup_sorts += 1
                    continue
                seen_sort_fields.add(f_name)
                direction = "desc" if s.get("direction") == "descending" else "asc"
                sorts.append({"field": f_name, "direction": direction})

            hidden_fields: List[str] = []
            for cp in v_cfg.get("properties") or []:
                if isinstance(cp, dict) and cp.get("visible") is False:
                    raw_pname = cp.get("property_name") or prop_id_to_name.get(str(cp.get("property_id") or ""))
                    if raw_pname:
                        h_name = sanitize_fn(str(raw_pname)) if sanitize_fn else str(raw_pname)
                        if valid_field_names is not None and h_name not in valid_field_names:
                            continue
                        if h_name and h_name not in hidden_fields:
                            hidden_fields.append(h_name)

            if v_name in ("Untitled", "Default view") and v_type == "table":
                if (filters or sorts) and "すべてのデータ" in existing_names:
                    _apply_filters_sorts_to_existing_view("すべてのデータ", filters, sorts)
                    continue
                if not filters:
                    continue

            if v_type == "board":
                gb = v_cfg.get("group_by")
                gb_field = None
                if isinstance(gb, dict):
                    gb_raw = gb.get("property_name") or gb.get("property_id") or gb.get("property")
                    if gb_raw:
                        gb_field = prop_id_to_name.get(str(gb_raw), str(gb_raw))
                elif isinstance(gb, str) and gb:
                    gb_field = prop_id_to_name.get(gb, gb)
                if gb_field and sanitize_fn:
                    gb_field = sanitize_fn(gb_field) or gb_field
                if single_props and gb_field not in single_props:
                    non_empty_single = [sp for sp in single_props if _is_non_empty_single_prop(sp)]
                    gb_field = (non_empty_single[0] if non_empty_single else single_props[0])
                elif not gb_field:
                    non_empty_single = [sp for sp in single_props if _is_non_empty_single_prop(sp)]
                    gb_field = (non_empty_single[0] if non_empty_single else (single_props[0] if single_props else None))
                board_view_name = v_name
                if board_view_name in ("Untitled", "Default view") or (
                    board_view_name in existing_names and board_view_name not in existing_board_names
                ):
                    board_view_name = f"{gb_field}別ボード" if gb_field else "ボード"
                if not gb_field:
                    _record_view_warning(
                        f"DB [{node.title}] のボードビュー [{board_view_name}] はグループ化可能な select/status 列がないため作成をスキップしました。"
                    )
                    continue
                if board_view_name not in existing_board_names:
                    def _put_board_meta(with_filters_sorts: bool):
                        b_meta = ["<metadata>"] + _build_db_view_metadata_lines(
                            board_view_name,
                            "board",
                            group_by=gb_field,
                            filters=(filters if with_filters_sorts else None),
                            sorts=(sorts if with_filters_sorts else None),
                        ) + ["</metadata>"]
                        b_csv = "\n".join(b_meta + ["<data>", "operation_type,entry_index", "</data>"])
                        if isinstance(self.client, ConfluenceClient):
                            return self.client.put_database_csv_metadata(confluence_page_id, b_csv, timeout=60)
                        url_get = f"{self.client._db_put_base_url}/api/v2/databases/{confluence_page_id}"
                        r_get = _request_db_v2_with_retry("GET", url_get, auth=self.client._db_put_auth, timeout=30)
                        if r_get.ok:
                            cur_v = r_get.json().get("version", {}).get("number", 1)
                            rp = _request_db_v2_with_retry(
                                "PUT",
                                url_get,
                                auth=self.client._db_put_auth,
                                json={"id": str(confluence_page_id), "version": {"number": cur_v + 1}, "body": {"representation": "csv", "value": b_csv}},
                                timeout=60,
                            )
                            return rp, None
                        return None, r_get.status_code

                    r_put, get_err_status = _put_board_meta(True)
                    if r_put is not None and not r_put.ok and (filters or sorts):
                        logger.warning(
                            f"Retrying board view [{board_view_name}] on DB [{node.title}] without filters/sorts "
                            f"(previous HTTP {r_put.status_code}: {r_put.text[:200]})."
                        )
                        r_put, get_err_status = _put_board_meta(False)
                    if r_put is not None and r_put.ok:
                        existing_names.add(board_view_name)
                        existing_board_names.add(board_view_name)
                        logger.info(
                            f"Created API board view [{board_view_name}] on database [{node.title}] "
                            f"(filters={filters}, sorts={sorts})"
                        )
                    elif r_put is not None and "empty" in (r_put.text or "").lower():
                        # group_by 列の空値制約で board 作成不可な場合は table ビューへフォールバック
                        logger.warning(
                            f"Board view [{board_view_name}] rejected due to empty group_by values on [{gb_field}] "
                            f"for DB [{node.title}]; falling back to 'table' layout."
                        )
                        fb_created = self.client.create_database_view(
                            confluence_page_id,
                            view_name=board_view_name,
                            layout="table",
                            filters=filters or None,
                            sorts=sorts or None,
                            hidden_fields=hidden_fields or None,
                            return_pending_on_put_ok=True,
                        )
                        if fb_created:
                            existing_names.add(board_view_name)
                        else:
                            _record_view_warning(
                                f"DB [{node.title}] のボードビュー [{board_view_name}] 作成および table フォールバックに失敗しました: HTTP {r_put.status_code} - {r_put.text}"
                            )
                    elif r_put is not None:
                        _record_view_warning(
                            f"DB [{node.title}] のボードビュー [{board_view_name}] 作成に失敗しました: HTTP {r_put.status_code} - {r_put.text}"
                        )
                    else:
                        _record_view_warning(
                            f"DB [{node.title}] のボードビュー [{board_view_name}] 作成に失敗しました (DB取得 HTTP {get_err_status})"
                        )
                elif filters or sorts:
                    _apply_filters_sorts_to_existing_view(board_view_name, filters, sorts)
                continue

            if v_name in existing_names:
                if filters or sorts:
                    _apply_filters_sorts_to_existing_view(v_name, filters, sorts)
                continue

            if v_type == "gallery":
                target_layout = "gallery"
            else:
                target_layout = "table"
                if v_type != "table":
                    logger.info(
                        f"View [{v_name}] on [{node.title}] has Notion type '{v_type}'; falling back to Confluence 'table' layout."
                    )
            existing_names.add(v_name)
            if target_layout == "gallery":
                has_gallery_view = True
            pending_batch_views.append({
                "view_name": v_name,
                "v_type": v_type,
                "layout": target_layout,
                "filters": filters,
                "sorts": sorts,
                "hidden_fields": hidden_fields,
            })

        def _create_single_view_with_fallback(spec: Dict[str, Any]) -> None:
            v_name = spec["view_name"]
            v_type = spec["v_type"]
            target_layout = spec["layout"]
            filters = spec["filters"]
            sorts = spec["sorts"]
            hidden_fields = spec["hidden_fields"]
            logger.info(
                f"Creating Confluence view [{v_name}] on DB [{node.title}] ({confluence_page_id}): "
                f"layout={target_layout}, filters={filters}, sorts={sorts}, hidden_fields={hidden_fields}"
            )
            created = self.client.create_database_view(
                confluence_page_id,
                view_name=v_name,
                layout=target_layout,
                filters=filters or None,
                sorts=sorts or None,
                hidden_fields=hidden_fields or None,
                return_pending_on_put_ok=True,
            )
            if not created and (filters or sorts or hidden_fields):
                # 非同期反映遅れで既に作成済みになっていないか再確認し、重複作成を防ぐ
                refreshed = self.client.get_database_views(confluence_page_id)
                if any((rv.get("name") or "").strip() == v_name for rv in refreshed):
                    logger.info(
                        f"View [{v_name}] on DB [{node.title}] ({confluence_page_id}) confirmed in refreshed /views."
                    )
                    created = {"name": v_name}
                else:
                    logger.warning(
                        f"Retrying {target_layout} view [{v_name}] on DB [{node.title}] ({confluence_page_id}) "
                        f"without filters/sorts/hidden_fields (existing views={len(refreshed)})."
                    )
                    created = self.client.create_database_view(
                        confluence_page_id,
                        view_name=v_name,
                        layout=target_layout,
                        return_pending_on_put_ok=True,
                    )
                    if not created:
                        refreshed2 = self.client.get_database_views(confluence_page_id)
                        if any((rv.get("name") or "").strip() == v_name for rv in refreshed2):
                            logger.info(
                                f"View [{v_name}] on DB [{node.title}] ({confluence_page_id}) confirmed in second /views refresh."
                            )
                            created = {"name": v_name}
            if not created:
                _record_view_warning(
                    f"DB [{node.title}] ({confluence_page_id}) の{'ギャラリー' if target_layout == 'gallery' else ''}ビュー [{v_name}] "
                    f"(Notion type: {v_type} -> {target_layout}, filters={filters}, sorts={sorts}, hidden_fields={hidden_fields}) の作成に失敗しました。"
                )

        if len(pending_batch_views) == 1:
            _create_single_view_with_fallback(pending_batch_views[0])
        elif len(pending_batch_views) > 1:
            batches = [
                pending_batch_views[i : i + DB_VIEW_BATCH_SIZE]
                for i in range(0, len(pending_batch_views), DB_VIEW_BATCH_SIZE)
            ]
            total_batches = len(batches)
            total_pending = len(pending_batch_views)
            logger.info(
                f"Batching {total_pending} view(s) for DB [{node.title}] ({confluence_page_id}) "
                f"into {total_batches} PUT request(s) (batch_size={DB_VIEW_BATCH_SIZE})."
            )
            for b_idx, batch in enumerate(batches, start=1):
                meta_lines = ["<metadata>"]
                for spec in batch:
                    meta_lines.extend(
                        _build_db_view_metadata_lines(
                            spec["view_name"],
                            spec["layout"],
                            filters=spec["filters"] or None,
                            sorts=spec["sorts"] or None,
                            hidden_fields=spec["hidden_fields"] or None,
                        )
                    )
                meta_lines.append("</metadata>")
                csv_body = "\n".join(meta_lines + ["<data>", "operation_type,entry_index", "</data>"])
                if isinstance(self.client, ConfluenceClient):
                    r_put, get_err_status = self.client.put_database_csv_metadata(confluence_page_id, csv_body, timeout=60)
                else:
                    url_get = f"{self.client._db_put_base_url}/api/v2/databases/{confluence_page_id}"
                    r_get = _request_db_v2_with_retry("GET", url_get, auth=self.client._db_put_auth, timeout=30)
                    if r_get.ok:
                        cur_v = r_get.json().get("version", {}).get("number", 1)
                        r_put = _request_db_v2_with_retry(
                            "PUT",
                            url_get,
                            auth=self.client._db_put_auth,
                            json={"id": str(confluence_page_id), "version": {"number": cur_v + 1}, "body": {"representation": "csv", "value": csv_body}},
                            timeout=60,
                        )
                        get_err_status = None
                    else:
                        r_put = None
                        get_err_status = r_get.status_code

                if r_put is not None and r_put.ok:
                    logger.info(
                        f"Applied view batch {b_idx}/{total_batches} ({len(batch)} view(s)) "
                        f"on DB [{node.title}] ({confluence_page_id})."
                    )
                else:
                    err_info = (
                        f"HTTP {r_put.status_code} - {(r_put.text or '')[:200]}"
                        if r_put is not None
                        else f"DB GET HTTP {get_err_status}"
                    )
                    logger.warning(
                        f"View batch {b_idx}/{total_batches} ({len(batch)} view(s)) failed on DB [{node.title}] ({confluence_page_id}): "
                        f"{err_info}; falling back to per-view creation for this batch."
                    )
                    for spec in batch:
                        _create_single_view_with_fallback(spec)

        if skipped_invalid_sorts or skipped_dup_sorts:
            logger.info(
                f"Sanitized sorts for DB [{node.title}] ({confluence_page_id}): "
                f"skipped_invalid_fields={skipped_invalid_sorts}, skipped_duplicates={skipped_dup_sorts}"
            )

    def _prefetch_resume_remote_verification(self, root_node: PageNode) -> None:
        """--resume 時（verify_resume_remote=True）に pass1_done ノードのサーバー生存確認を並列プリフェッチする。"""
        self._verified_resume_remote = {}
        if not self.checkpoint or not self.verify_resume_remote or not root_node:
            return
        targets: List[Tuple[str, str, str]] = []
        seen_nids: Set[str] = set()

        def _collect(n: PageNode) -> None:
            if not n:
                return
            if not getattr(n, "_is_virtual_container", False):
                nid = getattr(n, "id", None)
                if nid and nid not in seen_nids:
                    norm_nid = normalize_notion_id(nid)
                    skip_ext = self.only_unmigrated or (norm_nid and norm_nid in self.skip_notion_ids)
                    if not (skip_ext and self._lookup_external_entry([nid], allowed_types=("page", "database", "database_row"))):
                        if self.checkpoint.is_pass1_done(nid):
                            cached = self.checkpoint.get_node_info(nid) or {}
                            cid = cached.get("confluence_id")
                            if cid:
                                seen_nids.add(nid)
                                targets.append((nid, getattr(n, "node_type", "page"), str(cid)))
            for ch in getattr(n, "children", None) or []:
                _collect(ch)

        _collect(root_node)
        if len(targets) < 2:
            return

        total = len(targets)
        if self.dashboard:
            self.dashboard.set_main_task(f"レジューム確認中: 移行済みノードの生存確認 (0/{total} 件)")

        def _check_one(item: Tuple[str, str, str]) -> Tuple[str, Optional[bool]]:
            if self.cancel_manager:
                self.cancel_manager.check_cancelled()
            nid, ntype, cid = item
            try:
                remote = (
                    self.client.get_database_by_id(cid)
                    if ntype == "database"
                    else self.client.get_page_by_id(cid)
                )
                if remote:
                    return nid, True
                had_err_fn = getattr(self.client, "had_last_lookup_error", None)
                if callable(had_err_fn) and had_err_fn() is True:
                    return nid, None
                return nid, False
            except Exception:
                return nid, None

        workers = min(8, max(2, getattr(self, "page_workers", 4)), total)
        done_cnt = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            futs = [executor.submit(_check_one, it) for it in targets]
            for fut in concurrent.futures.as_completed(futs):
                if self.cancel_manager:
                    self.cancel_manager.check_cancelled()
                nid, exists = fut.result()
                if exists is not None:
                    self._verified_resume_remote[nid] = exists
                done_cnt += 1
                if self.dashboard and (done_cnt % 50 == 0 or done_cnt == total):
                    self.dashboard.set_main_task(
                        f"レジューム確認中: 移行済みノードの生存確認 ({done_cnt}/{total} 件)"
                    )

    def _handle_pass1_task_error(
        self,
        err: Exception,
        *,
        node_id: str = "",
        title: str = "",
        node_type: str = "",
        err_msg: str = "",
    ) -> bool:
        """Pass 1 タスク失敗時の処理。continue_on_pass1_error=True かつ非キャンセル例外なら記録して True（継続可）を返す。"""
        if isinstance(err, MigrationCancelledException):
            return False
        msg = err_msg or str(err)
        if getattr(self, "_continue_on_pass1_error", False):
            logger.error(msg)
            with self._lock:
                if not hasattr(self, "pass1_errors") or self.pass1_errors is None:
                    self.pass1_errors = []
                self.pass1_errors.append({
                    "node_id": str(node_id or ""),
                    "title": str(title or ""),
                    "node_type": str(node_type or ""),
                    "error": str(err),
                })
            if self.telemetry:
                self.telemetry.record_error(err, context=msg)
            return True
        logger.error(msg)
        if self.telemetry:
            self.telemetry.record_warning(msg)
        if self.cancel_manager:
            self.cancel_manager.trigger_error_halt(msg)
        return False

    def _get_client_views_error_status(self, db_id: str) -> Optional[int]:
        lock = getattr(self.client, "_cache_lock", None)
        with (lock if lock is not None else contextlib.nullcontext()):
            err_map = getattr(self.client, "_last_views_error_status", None)
            if isinstance(err_map, dict):
                return err_map.get(db_id)
        return None

    def _import_or_update_sub_root(
        self,
        sub_root: PageNode,
        parent_id: Optional[str],
        overwrite: bool,
    ) -> Optional[str]:
        """仮想コンテナ直下のサブルートを処理する（既存 Confluence ID が明示された更新ページは直接更新し、別名新規作成を防止）。"""
        existing_cid = str(getattr(sub_root, "_existing_confluence_id", "") or "").strip()
        if existing_cid and getattr(sub_root, "node_type", "") != "database":
            reg_ent = getattr(sub_root, "_existing_reg_entry", None)
            remote_p = self.client.get_page_by_id(existing_cid, expand="space,version,title,ancestors")
            if isinstance(remote_p, dict) and remote_p.get("id"):
                cur_ver = int(((remote_p.get("version") or {}).get("number")) or 1)
                cur_space = str(((remote_p.get("space") or {}).get("key")) or self.space_key).strip() or self.space_key
                cur_title = str(remote_p.get("title") or (reg_ent or {}).get("title") or sub_root.title)
                ancestors = remote_p.get("ancestors") or []
                cur_parent = (
                    str(ancestors[-1].get("id") or "").strip()
                    if (isinstance(ancestors, list) and ancestors and isinstance(ancestors[-1], dict))
                    else ""
                ) or parent_id
                try:
                    if getattr(sub_root, "blocks", None):
                        with self._lock:
                            self._attachment_page_titles[existing_cid] = cur_title
                        self._process_attachments(sub_root.blocks, existing_cid)
                    if getattr(sub_root, "cover", None):
                        self._process_cover(sub_root, existing_cid)
                finally:
                    if hasattr(self.client, "clear_page_attachments_cache"):
                        self.client.clear_page_attachments_cache(existing_cid)
                blocks_to_render = getattr(sub_root, "blocks", None) or []
                self.converter.current_node_id = sub_root.id
                self.converter.current_page_title = cur_title
                self.converter.current_page_headings = set()
                self.converter.current_page_block_anchors = {}
                self.converter.referenced_anchors = set()
                self.converter._unresolved_seq = 0
                if hasattr(self.converter, "_collect_page_anchors"):
                    self.converter._collect_page_anchors(blocks_to_render)
                new_body = self.converter.blocks_to_storage_format(blocks_to_render)
                body_cmp = new_body if new_body.strip() else "<p>（本文なし）</p>"
                body_sha1 = hashlib.sha1(body_cmp.encode("utf-8")).hexdigest()
                upd_kwargs: Dict[str, Any] = {
                    "page_id": existing_cid,
                    "space_key": cur_space,
                    "title": cur_title,
                    "body": new_body,
                    "current_version": cur_ver,
                }
                if cur_parent:
                    upd_kwargs["parent_id"] = cur_parent
                self.client.update_page(**upd_kwargs)
                web_base = str(getattr(self.client, "web_url", None) or self._web_base_url()).rstrip("/")
                page_url = str((reg_ent or {}).get("url") or f"{web_base}/spaces/{cur_space}/pages/{existing_cid}")
                minfo: Dict[str, Any] = {
                    **(reg_ent if isinstance(reg_ent, dict) else {}),
                    "confluence_id": existing_cid,
                    "title": cur_title,
                    "space_key": cur_space,
                    "node_type": str((reg_ent or {}).get("node_type") or sub_root.node_type or "page"),
                    "url": page_url,
                }
                with self._lock:
                    self.migration_map[sub_root.id] = minfo
                    norm_sid = normalize_notion_id(sub_root.id)
                    if norm_sid:
                        self.migration_map[norm_sid] = minfo
                    self._node_to_title[sub_root.id] = cur_title
                    self._raw_titles_by_id.setdefault(sub_root.id, str(sub_root.title))
                    self._reserved_titles.add(cur_title)
                    self._pass1_body_hashes[sub_root.id] = body_sha1
                if self.checkpoint:
                    self.checkpoint.record_pass1(
                        node_id=sub_root.id,
                        confluence_id=existing_cid,
                        title=cur_title,
                        url=page_url,
                        node_type=minfo["node_type"],
                    )
                if self.dashboard:
                    self.dashboard.record_pass1_done(cur_title, node_type=minfo["node_type"])
                # 配下にネストされた新規子ページ/新規DBがあれば親確定後に処理
                if getattr(sub_root, "children", None):
                    self._import_children_concurrently(
                        parent_node=sub_root,
                        children=sub_root.children,
                        parent_id=existing_cid,
                        overwrite=False,
                        allow_sub_parallel=True,
                        depth=1,
                    )
                logger.info(f"[Pass 1] Direct updated existing page [{cur_title}] ({sub_root.id} -> {existing_cid})")
                return existing_cid

        eff_overwrite = getattr(sub_root, "_overwrite_override", overwrite)
        return self._import_node_recursive(
            sub_root,
            parent_id=parent_id,
            overwrite=bool(eff_overwrite),
            allow_sub_parallel=True,
            depth=0,
        )

    def import_tree(
        self,
        root_node: PageNode,
        parent_id: Optional[str] = None,
        overwrite: bool = True,
    ) -> Dict[str, Dict[str, str]]:
        """PageNodeのツリーをConfluenceへ階層構造を維持して再帰的にインポートする。"""
        root_node._is_root = True
        self.pass1_errors: List[Dict[str, Any]] = []
        self.pass2_errors = []
        self._resolved_consolidations, self._consolidated_row_aliases = apply_db_consolidations(
            root_node,
            self.db_consolidations,
        )
        if self._resolved_consolidations:
            logger.info(
                f"[DB Triage] Consolidated {len(self._resolved_consolidations)} copy database(s) into target DB(s) "
                f"(newest records & union of deleted records preserved)."
            )
        if self.auto_static_table:
            self._auto_static_table_ids = collect_static_table_candidate_ids(
                root_node,
                max_rows=self.static_table_max_rows,
                max_cols=self.static_table_max_cols,
            )
            if self._auto_static_table_ids:
                logger.info(
                    f"[DB Triage] Auto-selected {len(self._auto_static_table_ids)} small unreferenced database(s) "
                    f"for static_table migration (max_rows={self.static_table_max_rows}, max_cols={self.static_table_max_cols})."
                )
        self._pre_resolve_duplicate_titles(root_node)
        # 全ノードのNotion ID -> Title マップを構築（リレーションのスマートリンク解決用）
        id_title_map = {}
        def collect_titles(n: PageNode):
            if not getattr(n, "_is_virtual_container", False):
                id_title_map[n.id] = n.title
            for c in n.children:
                collect_titles(c)
        collect_titles(root_node)

        # 外部マッピングや事前解決済みのタイトルをマージ
        with self._lock:
            for mid, mtitle in list(getattr(self, "_node_to_title", {}).items()):
                if mid not in id_title_map:
                    id_title_map[mid] = mtitle

        self.converter.id_to_title_map = id_title_map
        self.converter.migration_map = self.migration_map

        # ダッシュボードを早期開始し、事前外部参照解決の進捗も表示できるようにする (Task B.10)
        _count_skip_ids: Set[str] = set(self.skip_notion_ids)
        if self.only_unmigrated:
            _count_skip_ids.update(self.external_migration_map.keys())
        total_nodes = count_migratable_nodes(
            root_node,
            individual_db_child_threshold=self.individual_db_child_threshold,
            db_mode_overrides=self.db_mode_overrides,
            aggregate_row_subpages=self.aggregate_row_subpages,
            row_subpage_max_blocks=self.row_subpage_max_blocks,
            skip_notion_ids=(_count_skip_ids or None),
        )
        if self.dashboard:
            self.dashboard.start(total_nodes)
            self.dashboard.set_main_task("Pass 1: 事前マッピング・外部参照解決中...")

        # 未解決の外部参照・クロスZIP参照についてConfluenceリモートリソースを動的解決
        self._resolve_external_and_remote_references(root_node)

        # ツリー全体を事前スキャンし、他ページから参照されているDBビュー要件（ボード/ギャラリー/カテゴリ等）を収集
        if self.dashboard:
            self.dashboard.set_main_task("Pass 1: データベースビュー要件を解析中...")
        self._db_view_requirements = self._analyze_database_view_requirements(root_node)

        # リモート解決されたDBに対して必要なビュー（board / gallery等）が存在しなければ自動作成
        for db_norm_id, req in (self._db_view_requirements or {}).items():
            for mid, minfo in list(self.migration_map.items()):
                if minfo.get("node_type") == "database" and str(mid).replace("-", "").lower() == db_norm_id:
                    views = minfo.get("views") or {}
                    db_conf_id = minfo.get("confluence_id")
                    if req.get("needs_board") and not any("ボード" in vn or "board" in vn.lower() for vn in views):
                        if self.dashboard:
                            self.dashboard.set_main_task(f"Pass 1: リモートDBビュー補完中 [{minfo.get('title')}]")
                        try:
                            created_v = self.client.create_database_view(db_conf_id, "ボード", layout="board")
                            if created_v and created_v.get("id"):
                                minfo.setdefault("views", {})["ボード"] = created_v["id"]
                                logger.info(f"Created missing board view for remote database [{minfo.get('title')}]")
                        except Exception as e:
                            logger.debug(f"Could not auto-create board view for DB {db_conf_id}: {e}")
                    if req.get("needs_gallery") and not any("ギャラリー" in vn or "gallery" in vn.lower() for vn in views):
                        if self.dashboard:
                            self.dashboard.set_main_task(f"Pass 1: リモートDBビュー補完中 [{minfo.get('title')}]")
                        try:
                            created_v = self.client.create_database_view(db_conf_id, "ギャラリー", layout="gallery")
                            if created_v and created_v.get("id"):
                                minfo.setdefault("views", {})["ギャラリー"] = created_v["id"]
                                logger.info(f"Created missing gallery view for remote database [{minfo.get('title')}]")
                        except Exception as e:
                            logger.debug(f"Could not auto-create gallery view for DB {db_conf_id}: {e}")

        if self.dashboard:
            self.dashboard.set_main_task("Pass 1: 事前マッピング・タイトル初期化中...")

        self._defer_db_view_provisioning = True
        with self._lock:
            self._pending_db_view_tasks = []
        self._prefetch_resume_remote_verification(root_node)
        self._subtree_weights = _compute_subtree_weights(root_node)
        (
            self._direct_attachments,
            self._peak_attachments,
            self._subtree_attachments,
        ) = _compute_attachment_priority_stats(root_node)
        continue_on_err = bool(getattr(root_node, "_continue_on_sub_root_error", False))
        self._continue_on_pass1_error = continue_on_err
        scheduler: Optional[_Pass1PriorityScheduler] = None
        if self.page_workers > 1:
            scheduler = _Pass1PriorityScheduler(
                self,
                max_workers=self.page_workers,
                continue_on_error=continue_on_err,
            )
            self._pass1_scheduler = scheduler
        self._backfill_active = False
        backfill_thread: Optional[threading.Thread] = None
        if self.backfill_in_step2 and self.api_backfill_dir and self.notion_token:
            from src.api_backfill import (
                NotionBackfillClient,
                backfill_database_rows,
                collect_backfill_candidate_dbs,
                overlay_backfill_onto_tree,
            )

            bf_cands = collect_backfill_candidate_dbs(
                root_node,
                db_mode_overrides=self.db_mode_overrides,
            )
            if bf_cands:
                bf_node_by_norm: Dict[str, PageNode] = {}

                def _idx_bf_dbs(n: PageNode) -> None:
                    if n is None:
                        return
                    if getattr(n, "node_type", "") == "database":
                        nm = normalize_notion_id(getattr(n, "id", "") or "")
                        if nm:
                            bf_node_by_norm.setdefault(nm, n)
                    for ch in (getattr(n, "children", None) or []):
                        _idx_bf_dbs(ch)

                _idx_bf_dbs(root_node)
                bf_cands = [c for c in bf_cands if c["norm_id"] in bf_node_by_norm]
                if bf_cands:
                    with self._backfill_lock:
                        self._backfill_pending_ids = {c["norm_id"] for c in bf_cands}
                        self._backfill_ready_ids = set()
                        self._backfill_deferred_dbs = {}
                        self._backfill_done_queue = []
                    self._backfill_thread_done.clear()
                    self._backfill_active = True
                    use_dash_bf = bool(self.dashboard and getattr(self.dashboard, "enabled", False))

                    def _bf_progress_cb(msg: str) -> None:
                        clean = str(msg or "").strip()
                        if not clean:
                            return
                        logger.info(f"[Step 2 Backfill] {clean}")
                        if self.dashboard:
                            self.dashboard.set_backfill_status(detail=clean)
                        if not use_dash_bf:
                            print(msg, flush=True)

                    bf_client = NotionBackfillClient(
                        token=self.notion_token,
                        rate_limit=self.backfill_rate_limit,
                        progress_cb=_bf_progress_cb,
                    )
                    bf_client.show_heartbeat = True
                    logger.info(
                        f"Starting Step 2 background api_backfill for {len(bf_cands)} DB(s) "
                        f"(workers={self.backfill_workers}, rate={self.backfill_rate_limit}/s, dir={self.api_backfill_dir})"
                    )
                    if self.dashboard:
                        self.dashboard.set_backfill_status(
                            "補完準備中...",
                            done_dbs=0,
                            total_dbs=len(bf_cands),
                            detail=f"workers={self.backfill_workers}, rate={self.backfill_rate_limit}/s",
                            active=True,
                        )
                    if not use_dash_bf:
                        print(
                            f"🔀 [Step 2 並列パイプライン] Notion API 補完をバックグラウンド開始: "
                            f"対象={len(bf_cands)} DB (workers={self.backfill_workers}, rate={self.backfill_rate_limit}/s)",
                            flush=True,
                        )

                    def _run_bf_worker() -> None:
                        done_count = 0
                        deferred_large_count = 0
                        err_count = 0
                        try:
                            for idx_bf, cand in enumerate(bf_cands, start=1):
                                if self.cancel_manager:
                                    try:
                                        self.cancel_manager.check_cancelled()
                                    except Exception:
                                        break
                                norm_db_id = cand["norm_id"]
                                if self.dashboard:
                                    self.dashboard.set_backfill_status(
                                        f"{cand['title']} (欠落候補={cand['without_html_rows']}行)",
                                        done_dbs=done_count,
                                        total_dbs=len(bf_cands),
                                        detail=f"ZIP={cand['total_rows']}行 / HTMLなし={cand['without_html_rows']}行",
                                        active=True,
                                    )
                                if not use_dash_bf:
                                    print(
                                        f"  🔀 [Backfill {idx_bf}/{len(bf_cands)}] {cand['title']} "
                                        f"(ZIP={cand['total_rows']}行, HTMLなし={cand['without_html_rows']}行)",
                                        flush=True,
                                    )
                                try:
                                    res_bf = backfill_database_rows(
                                        cand,
                                        backfill_dir=self.api_backfill_dir,
                                        client=bf_client,
                                        max_full_scan_rows=self.backfill_max_full_scan_rows,
                                        dry_run=False,
                                        show_progress=True,
                                        workers=self.backfill_workers,
                                        progress_cb=_bf_progress_cb,
                                    )
                                    if res_bf["status"] == "DEFERRED_LARGE_DB":
                                        deferred_large_count += 1
                                        logger.warning(
                                            f"[Step 2 Backfill] DEFERRED_LARGE_DB [{cand['title']}] ({cand['db_id']}): "
                                            f"未確認欠落行が max_full_scan_rows={self.backfill_max_full_scan_rows} を超過したためスキップし既存ZIP行で継続します。"
                                        )
                                        if self.dashboard:
                                            self.dashboard.set_backfill_status(
                                                f"保留(DEFERRED_LARGE_DB): {cand['title']}",
                                                detail=f"上限 {self.backfill_max_full_scan_rows} 行超過のため既存ZIP行で継続",
                                            )
                                        if not use_dash_bf:
                                            print(
                                                f"  ⚠️ [Backfill {idx_bf}/{len(bf_cands)}] DEFERRED_LARGE_DB: {cand['title']} "
                                                f"(上限 {self.backfill_max_full_scan_rows} 行超過のため保留・既存ZIP行で継続。全件取得は --backfill-max-full-scan-rows 0 または個別実行)",
                                                flush=True,
                                            )
                                    else:
                                        logger.info(
                                            f"[Step 2 Backfill] Done [{cand['title']}]: {res_bf['status']} "
                                            f"(body={res_bf['fetched_body_rows']}, child={res_bf.get('fetched_child_nodes', 0)}, "
                                            f"empty={res_bf['fetched_empty_rows']}, err={res_bf['error_rows']})"
                                        )
                                        if not use_dash_bf:
                                            print(
                                                f"  🔀 [Backfill {idx_bf}/{len(bf_cands)}] 完了: {cand['title']} -> "
                                                f"{res_bf['status']} (本文={res_bf['fetched_body_rows']}, "
                                                f"子={res_bf.get('fetched_child_nodes', 0)}, 空={res_bf['fetched_empty_rows']}, "
                                                f"err={res_bf['error_rows']})",
                                                flush=True,
                                            )
                                except Exception as bf_err:
                                    err_count += 1
                                    logger.warning(f"[Step 2 Backfill] Failed DB [{cand['title']}] ({cand['db_id']}): {bf_err}")
                                    if not use_dash_bf:
                                        print(f"  ⚠️ [Backfill] {cand['title']} 補完エラー（既存ZIP行で継続）: {bf_err}", flush=True)
                                done_count += 1
                                # DB単位でローカルキャッシュを該当ノードへ即時オーバーレイ
                                db_obj = bf_node_by_norm.get(norm_db_id)
                                if db_obj is not None:
                                    try:
                                        ov = overlay_backfill_onto_tree(db_obj, self.api_backfill_dir)
                                        logger.info(
                                            f"[Step 2 Backfill] Overlaid [{cand['title']}]: "
                                            f"id={ov['rows_replaced_id']}, body={ov['rows_hydrated_body']}, child={ov.get('children_restored', 0)}"
                                        )
                                        # 置換後の実UUIDおよび復元された子ページIDをタイトルマップへ補完
                                        def _reg_bf_titles(n_bf: PageNode) -> None:
                                            if n_bf is None:
                                                return
                                            nid_bf = getattr(n_bf, "id", None)
                                            if nid_bf:
                                                self.converter.id_to_title_map.setdefault(nid_bf, n_bf.title)
                                                nid_norm = normalize_notion_id(nid_bf)
                                                if nid_norm:
                                                    self.converter.id_to_title_map.setdefault(nid_norm, n_bf.title)
                                            for ch_bf in (getattr(n_bf, "children", None) or []):
                                                _reg_bf_titles(ch_bf)
                                        with self._lock:
                                            _reg_bf_titles(db_obj)
                                    except Exception as ov_err:
                                        logger.warning(f"[Step 2 Backfill] Overlay failed for [{cand['title']}]: {ov_err}")
                                with self._backfill_lock:
                                    self._backfill_pending_ids.discard(norm_db_id)
                                    self._backfill_ready_ids.add(norm_db_id)
                                    self._backfill_done_queue.append(norm_db_id)
                                if self.dashboard:
                                    self.dashboard.set_backfill_status(
                                        f"DB完了: {cand['title']}",
                                        done_dbs=done_count,
                                        total_dbs=len(bf_cands),
                                    )
                        finally:
                            if self.dashboard:
                                summary_parts = ["完了"]
                                if deferred_large_count:
                                    summary_parts.append(f"保留={deferred_large_count}")
                                if err_count:
                                    summary_parts.append(f"err={err_count}")
                                self.dashboard.set_backfill_status(
                                    " / ".join(summary_parts),
                                    done_dbs=done_count,
                                    total_dbs=len(bf_cands),
                                    detail="",
                                    active=False,
                                )
                            with self._backfill_lock:
                                # 中断・予期せぬ終了時も待機側がハングしないよう全pendingをreadyへ解放
                                for rem_id in list(self._backfill_pending_ids):
                                    self._backfill_pending_ids.discard(rem_id)
                                    self._backfill_ready_ids.add(rem_id)
                                    self._backfill_done_queue.append(rem_id)
                            self._backfill_thread_done.set()

                    backfill_thread = threading.Thread(target=_run_bf_worker, name="api-backfill-step2", daemon=True)
                    backfill_thread.start()

        def _drain_ready_backfill_dbs() -> int:
            dispatched = 0
            while True:
                to_run: List[Tuple[str, PageNode, Optional[str], bool, bool, int]] = []
                with self._backfill_lock:
                    if not self._backfill_done_queue:
                        break
                    ready_now = list(self._backfill_done_queue)
                    self._backfill_done_queue.clear()
                    for nid_r in ready_now:
                        spec = self._backfill_deferred_dbs.pop(nid_r, None)
                        if spec is not None:
                            to_run.append((nid_r, *spec))
                if not to_run:
                    break
                for nid_r, db_n, db_pid, db_ow, db_sub_par, db_depth in to_run:
                    dispatched += 1
                    def _make_bf_db_task(n=db_n, p=db_pid, ow=db_ow, sp=db_sub_par, dp=db_depth):
                        def _run_bf_db():
                            try:
                                if self.dashboard:
                                    self.dashboard.set_main_task(f"Pass 1: 補完完了DB移行中 [{n.title}]")
                                self._import_node_recursive(n, parent_id=p, overwrite=ow, allow_sub_parallel=sp, depth=dp)
                            except Exception as db_err:
                                if not self._handle_pass1_task_error(
                                    db_err,
                                    node_id=n.id,
                                    title=n.title,
                                    node_type=n.node_type,
                                    err_msg=f"Pass 1 deferred backfill DB error [{n.title}] ({n.id}): {db_err}",
                                ):
                                    raise
                        return _run_bf_db

                    if scheduler is not None:
                        scheduler.submit(
                            _make_bf_db_task(),
                            depth=db_depth,
                            weight=max(1, len(getattr(db_n, "children", None) or [])),
                            label=db_n.title,
                            node_type=db_n.node_type,
                            has_shell=bool(getattr(db_n, "_existing_confluence_id", None)),
                        )
                    else:
                        _make_bf_db_task()()
            return dispatched

        try:
            try:
                if getattr(root_node, "_is_virtual_container", False):
                    parallel_sub_roots = bool(getattr(root_node, "_parallel_sub_roots", False)) and scheduler is not None
                    if parallel_sub_roots:
                        for sub_root in root_node.children:
                            sub_root._is_root = True
                            sub_parent_id = getattr(sub_root, "_resolved_parent_id", None) or parent_id
                            sr_weight = self._subtree_weights.get(id(sub_root), 1)
                            sr_sub_att = self._subtree_attachments.get(id(sub_root), 0)
                            sr_dir_att = self._direct_attachments.get(id(sub_root), 0)
                            sr_peak_att = self._peak_attachments.get(id(sub_root), sr_dir_att)

                            def _make_sr_task(sr=sub_root, spid=sub_parent_id):
                                def _run_sr():
                                    try:
                                        self._import_or_update_sub_root(sr, parent_id=spid, overwrite=overwrite)
                                    except Exception as sr_err:
                                        if not self._handle_pass1_task_error(
                                            sr_err,
                                            node_id=sr.id,
                                            title=sr.title,
                                            node_type=sr.node_type,
                                            err_msg=f"Pass 1 sub-root error [{sr.title}] ({sr.id}): {sr_err}",
                                        ):
                                            raise
                                return _run_sr

                            if not scheduler.submit(
                                _make_sr_task(),
                                depth=0,
                                weight=sr_weight,
                                label=sub_root.title,
                                node_type=sub_root.node_type,
                                attachment_count=sr_sub_att,
                                direct_attachment_count=sr_dir_att,
                                peak_attachment_count=sr_peak_att,
                                has_shell=bool(getattr(sub_root, "_existing_confluence_id", None)),
                            ):
                                break
                    else:
                        for sub_root in root_node.children:
                            sub_root._is_root = True
                            sub_parent_id = getattr(sub_root, "_resolved_parent_id", None) or parent_id
                            if self.dashboard:
                                self.dashboard.set_main_task(f"Pass 1: サブツリー移行中 [{sub_root.title}]")
                            try:
                                self._import_or_update_sub_root(sub_root, parent_id=sub_parent_id, overwrite=overwrite)
                            except Exception as sr_err:
                                if not self._handle_pass1_task_error(
                                    sr_err,
                                    node_id=sub_root.id,
                                    title=sub_root.title,
                                    node_type=sub_root.node_type,
                                    err_msg=f"Pass 1 sub-root error [{sub_root.title}] ({sub_root.id}): {sr_err}",
                                ):
                                    raise
                else:
                    if self.dashboard:
                        self.dashboard.set_main_task(f"Pass 1: ルートノード移行中 [{root_node.title}]")
                    self._import_node_recursive(root_node, parent_id=parent_id, overwrite=overwrite, allow_sub_parallel=True, depth=0)

                if scheduler is not None:
                    scheduler.wait_until_done(
                        shutdown_when_done=(backfill_thread is None),
                        on_poll=(_drain_ready_backfill_dbs if backfill_thread is not None else None),
                    )

                # バックグラウンド api_backfill 完了を待ち、完了済みDBから順に Pass 1 キューへ投入する
                if backfill_thread is not None:
                    while True:
                        dispatched_now = _drain_ready_backfill_dbs()
                        if scheduler is not None and dispatched_now > 0:
                            scheduler.wait_until_done(
                                shutdown_when_done=False,
                                on_poll=_drain_ready_backfill_dbs,
                            )
                        with self._backfill_lock:
                            has_deferred = bool(self._backfill_deferred_dbs)
                            has_queued = bool(self._backfill_done_queue)
                        if self._backfill_thread_done.is_set() and not has_queued and not has_deferred:
                            break
                        if self._backfill_thread_done.is_set() and not has_queued and has_deferred:
                            # スレッド終了後に未投入のまま残った遅延DBがあればそのまま解放
                            with self._backfill_lock:
                                self._backfill_done_queue.extend(list(self._backfill_deferred_dbs.keys()))
                            continue
                        if not has_queued:
                            self._backfill_thread_done.wait(timeout=0.5)
                    backfill_thread.join(timeout=5.0)
                    if scheduler is not None:
                        scheduler.wait_until_done(shutdown_when_done=False, on_poll=_drain_ready_backfill_dbs)
            finally:
                self._backfill_active = False
                self._pass1_scheduler = None
                self._continue_on_pass1_error = False
                if scheduler is not None:
                    scheduler.shutdown()

            self._defer_db_view_provisioning = False
            resolved_db_view_ids = self._flush_pending_database_views()

            # Pass 2: 全ページのリンク解決と更新 (データベースビュー・相互リンクの完全同期)
            logger.info("Executing Pass 2: Resolving embedded database views, pending row views and cross-page links...")
            if self.dashboard:
                self.dashboard.set_main_task("Pass 1 完了: 未解決DB行ビューの非同期解決中...")
            # 1. 未解決のデータベース行ビューを非同期解決 (Approach B / Resume)
            self.resolve_pending_database_row_views(root_node)

            # Pass 2 直前にも未解決参照を再度動的解決
            self._resolve_external_and_remote_references(root_node)

            # 2. データベースの最新ビュー一覧を再取得して確実に migration_map を補完（遅延一括取得済みのDBはスキップ）
            with self._lock:
                db_items = [
                    (nid, ninfo)
                    for nid, ninfo in list(self.migration_map.items())
                    if ninfo.get("node_type") == "database" and nid not in resolved_db_view_ids
                ]
            if db_items:
                if self.dashboard:
                    self.dashboard.set_main_task(f"Pass 2: データベース最新ビュー再取得中 ({len(db_items)} 件)")
                def _refresh_one_db_views(item: Tuple[str, Dict[str, Any]]) -> None:
                    nid, ninfo = item
                    db_conf_id = ninfo["confluence_id"]
                    views = self.client.get_database_views(db_conf_id)
                    if views:
                        with self._lock:
                            ninfo["views"] = {v["name"]: v["id"] for v in views if v.get("name") and v.get("id")}
                            ninfo["views_info"] = views
                        logger.info(f"Refreshed views for database [{ninfo['title']}]: {list(ninfo['views'].keys())}")

                refresh_workers = min(self.page_workers, len(db_items))
                if refresh_workers > 1:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=refresh_workers) as executor:
                        futs = [executor.submit(_refresh_one_db_views, it) for it in db_items]
                        for fut in concurrent.futures.as_completed(futs):
                            fut.result()
                else:
                    for it in db_items:
                        _refresh_one_db_views(it)

            self._populate_consolidated_aliases(root_node)
            self.converter.migration_map = self.migration_map
            with self._lock:
                for nid_k, t_val in list(getattr(self, "_node_to_title", {}).items()):
                    if nid_k and t_val:
                        self._set_id_to_title_variants(nid_k, t_val)
                for nid_k, minfo in list(self.migration_map.items()):
                    if nid_k and isinstance(minfo, dict) and minfo.get("title"):
                        self._set_id_to_title_variants(nid_k, str(minfo["title"]))

            if self.dashboard:
                self.dashboard.set_main_task("Pass 2: 相互リンク・バックリンク構造を解析中...")
            # Task B.9: 受信リンク（バックリンク）関係を解析・構築
            self.incoming_links_map = self._build_incoming_links_map(root_node)
            logger.info(f"Built incoming links map for {len(self.incoming_links_map)} target pages.")

            self._resolve_and_update_page_links(root_node)

            # ページ内アンカー欠落リンクの検知レポートを出力
            self._flush_pending_db_csv_notices()
            self.save_inpage_repair_candidates()

            # 7.2 逆方向の自動更新（過去未解決参照の事後リンク解決）およびレジストリ保存
            self.resolve_pending_external_references()
            self.save_registry()

            if self.dashboard:
                self.dashboard.set_main_task("全ノードの移行完了")
                self.dashboard.finish()

            return self.migration_map
        except Exception:
            if self.dashboard and getattr(self.dashboard, "live", None):
                try:
                    self.dashboard.live.stop()
                except Exception:
                    pass
            raise
        finally:
            self._defer_db_view_provisioning = False

    def get_unresolved_references(self) -> List[Dict[str, Any]]:
        """今回実行中に未解決マークとして出力された参照リスト（source_confluence_id 付与済み）を返す。"""
        emitted = getattr(self.converter, "unresolved_references_emitted", None) or {}
        out: List[Dict[str, Any]] = []
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        for marker_id, meta in emitted.items():
            rec = dict(meta)
            src_nid = rec.get("source_notion_id") or ""
            src_info = self.migration_map.get(src_nid)
            if not src_info and src_nid:
                for mid, minfo in list(self.migration_map.items()):
                    if normalize_notion_id(mid) == normalize_notion_id(src_nid):
                        src_info = minfo
                        break
            if src_info and src_info.get("confluence_id"):
                rec["source_confluence_id"] = str(src_info["confluence_id"])
                rec["source_title"] = rec.get("source_title") or src_info.get("title", "")
            rec.setdefault("created_at", now_iso)
            out.append(rec)
        return out

    @staticmethod
    def _build_registry_lookup_index(
        stores: Tuple[Optional[Dict[str, Dict[str, Any]]], ...]
    ) -> Tuple[Dict[str, Dict[str, Any]], List[Tuple[str, str, str, Dict[str, Any]]]]:
        """migration_map / external_migration_map 群から O(1) ID辞書とDBタイトル一覧を一度だけ構築する。"""
        by_norm_id: Dict[str, Dict[str, Any]] = {}
        db_entries: List[Tuple[str, str, str, Dict[str, Any]]] = []
        for store in stores:
            if not store:
                continue
            for mid, minfo in store.items():
                if not isinstance(minfo, dict) or not minfo.get("confluence_id"):
                    continue
                nid = normalize_notion_id(minfo.get("notion_id") or mid)
                if nid and nid not in by_norm_id:
                    by_norm_id[nid] = minfo
                if minfo.get("node_type") == "database":
                    raw_t = str(minfo.get("raw_title") or "")
                    title_t = str(minfo.get("title") or "")
                    norm_raw = normalize_db_title(raw_t) if raw_t else ""
                    norm_t = normalize_db_title(title_t) if title_t else ""
                    db_entries.append((norm_raw or norm_t, raw_t, title_t, minfo))
        return by_norm_id, db_entries

    def _match_registry_target(
        self,
        ref: Dict[str, Any],
        lookup_index: Optional[Tuple[Dict[str, Dict[str, Any]], List[Tuple[str, str, str, Dict[str, Any]]]]] = None,
        stores: Optional[Tuple[Optional[Dict[str, Dict[str, Any]]], ...]] = None,
    ) -> Optional[Dict[str, Any]]:
        """未解決参照エントリに対し、指定ストア群から解決先ノードを高速検索する。"""
        target_nid = normalize_notion_id(ref.get("target_notion_id"))
        target_raw = (ref.get("target_raw_title") or "").strip()
        ref_type = ref.get("ref_type") or ""
        is_db_ref = ref_type in ("db_view", "link_to_page_db")

        if lookup_index is not None:
            by_norm_id, db_entries = lookup_index
            if target_nid:
                hit = by_norm_id.get(target_nid)
                if hit is not None:
                    return hit
            if is_db_ref and target_raw:
                norm_raw = normalize_db_title(target_raw)
                for _norm_key, raw_t, title_t, minfo in db_entries:
                    for cand in (raw_t, title_t):
                        if not cand:
                            continue
                        norm_c = normalize_db_title(cand)
                        if cand == target_raw or (
                            norm_raw and (norm_c == norm_raw or norm_c.endswith(norm_raw) or norm_raw.endswith(norm_c))
                        ):
                            return minfo
            return None

        target_stores = stores if stores is not None else (self.migration_map, self.external_migration_map)
        for store in target_stores:
            if not store:
                continue
            if target_nid:
                direct = store.get(target_nid)
                if direct and direct.get("confluence_id"):
                    return direct
                for mid, minfo in store.items():
                    if normalize_notion_id(mid) == target_nid and minfo.get("confluence_id"):
                        return minfo

        if is_db_ref and target_raw:
            norm_raw = normalize_db_title(target_raw)
            for store in target_stores:
                if not store:
                    continue
                for minfo in store.values():
                    if minfo.get("node_type") != "database" or not minfo.get("confluence_id"):
                        continue
                    for cand in (minfo.get("raw_title", ""), minfo.get("title", "")):
                        if not cand:
                            continue
                        norm_c = normalize_db_title(cand)
                        if cand == target_raw or (
                            norm_raw and (norm_c == norm_raw or norm_c.endswith(norm_raw) or norm_raw.endswith(norm_c))
                        ):
                            return minfo
        return None

    def _render_resolved_reference_html(
        self,
        ref: Dict[str, Any],
        target_info: Dict[str, Any],
        source_space_key: Optional[str] = None,
    ) -> str:
        """解決済みターゲット情報から、未解決マーカーを置換する Confluence Storage Format HTML を生成する。"""
        ref_type = ref.get("ref_type") or ""
        src_space_key = str(
            source_space_key if source_space_key is not None else (self.space_key or "")
        ).strip()
        tgt_space_key = resolve_target_space_key(target_info) or self.space_key
        if ref_type == "db_view":
            db_url = target_info.get("url") or (
                f"{self._web_base_url()}/spaces/{tgt_space_key}/database/{target_info['confluence_id']}"
            )
            view_spec = ref.get("view_spec") or {}
            v_type = (view_spec.get("type") or "").lower()
            v_name = view_spec.get("name") or ""
            gb = view_spec.get("group_by") or ""
            if v_type or v_name or gb:
                req_view = {
                    "name": v_name,
                    "type": v_type or "table",
                    "configuration": {"group_by": {"property_name": gb}} if gb else {},
                }
                self._ensure_external_db_views(target_info, [req_view])

            conf_views = target_info.get("views", {}) or {}
            views_info = target_info.get("views_info", []) or []
            if gb:
                open_groups = []
                collapsed_groups = []
                for cv_name, cv_id in conf_views.items():
                    if cv_name.startswith(f"{gb}: "):
                        gval = cv_name[len(f"{gb}: "):]
                        if any(dw in gval for dw in ("完了", "Done", "Closed", "アーカイブ")):
                            collapsed_groups.append((gval, cv_id))
                        else:
                            open_groups.append((gval, cv_id))
                if open_groups or collapsed_groups:
                    parts = []
                    for gval, vid in open_groups:
                        card = self.converter.generate_database_view_embed(db_url, vid)
                        parts.append(f"<h3>📌 {html.escape(gb)}: {html.escape(gval)} (常時展開)</h3>\n{card}")
                    for gval, vid in collapsed_groups:
                        card = self.converter.generate_database_view_embed(db_url, vid)
                        t_txt = html.escape(f"📂 {gb}: {gval} (折りたたみ保管)")
                        parts.append(
                            f'<ac:structured-macro ac:name="expand">'
                            f'<ac:parameter ac:name="title">{t_txt}</ac:parameter>'
                            f'<ac:rich-text-body>{card}</ac:rich-text-body>'
                            f'</ac:structured-macro>'
                        )
                    return "\n".join(parts)

            target_view_id = None
            if v_type == "board" or "ボード" in v_name:
                target_view_id = next((v["id"] for v in views_info if isinstance(v, dict) and v.get("type") == "board"), None)
                if not target_view_id:
                    target_view_id = next((vid for name, vid in conf_views.items() if "ボード" in name or "board" in name.lower()), None)
            elif v_type == "gallery" or "ギャラリー" in v_name:
                target_view_id = next((v["id"] for v in views_info if isinstance(v, dict) and v.get("type") == "gallery"), None)
                if not target_view_id:
                    target_view_id = next((vid for name, vid in conf_views.items() if "ギャラリー" in name or "gallery" in name.lower()), None)
            elif v_name and v_name in conf_views:
                target_view_id = conf_views[v_name]
            elif conf_views:
                target_view_id = next(iter(conf_views.values()), None)
            return self.converter.generate_database_view_embed(db_url, target_view_id)

        if ref_type == "link_to_page_db":
            if ref.get("is_simple_link") and hasattr(self, "converter"):
                simple_html = self.converter._render_database_simple_link(
                    target_info,
                    candidate_ids=[ref.get("target_notion_id")] if ref.get("target_notion_id") else None,
                    label=ref.get("link_label") or ref.get("target_raw_title"),
                    current_space_key=src_space_key,
                )
                if simple_html:
                    return f"<p>{simple_html}</p>"
            db_url = target_info.get("url") or (
                f"{self._web_base_url()}/spaces/{tgt_space_key}/database/{target_info['confluence_id']}"
            )
            conf_views = target_info.get("views", {}) or {}
            saved_vid = next(iter(conf_views.values()), None) if conf_views else None
            return self.converter.generate_database_view_embed(db_url, saved_vid)

        if ref_type in ("link_to_page", "mention", "page_link") and target_info.get("node_type") == "database" and hasattr(self, "converter"):
            simple_html = self.converter._render_database_simple_link(
                target_info,
                candidate_ids=[ref.get("target_notion_id")] if ref.get("target_notion_id") else None,
                label=ref.get("link_label") or ref.get("target_raw_title"),
                current_space_key=src_space_key,
            )
            if simple_html:
                return f"<p>{simple_html}</p>" if ref_type == "link_to_page" else simple_html

        if hasattr(self, "converter") and self.converter._is_aggregated_row_entry(target_info):
            agg_html = self.converter._render_aggregated_row_link(
                target_info,
                label=ref.get("link_label") or target_info.get("title") or ref.get("target_raw_title"),
                current_space_key=src_space_key,
            )
            return f"<p>{agg_html}</p>" if ref_type == "link_to_page" else agg_html

        # page_link / mention / link_to_page
        target_title = target_info.get("title") or ref.get("link_label") or ref.get("target_raw_title") or "Page"
        raw_link_label = ref.get("link_label") or target_title
        link_label = html.escape(raw_link_label)
        anchor_name = ref.get("anchor") or ""
        anchor_attr = f' ac:anchor="{html.escape(anchor_name)}"' if anchor_name else ""
        src_nid = normalize_notion_id(ref.get("source_notion_id"))
        tgt_nid = normalize_notion_id(ref.get("target_notion_id"))
        raw_tgt_space = resolve_target_space_key(target_info)
        is_cross_space = bool(src_space_key and raw_tgt_space and raw_tgt_space != src_space_key)
        is_self_page = bool(not is_cross_space and src_nid and tgt_nid and src_nid == tgt_nid)
        is_self_anchor = bool(anchor_name and is_self_page)
        card_attr = (
            ' ac:card-appearance="inline"'
            if should_use_inline_card_for_link(raw_link_label, target_title, is_in_page_link=bool(anchor_name or is_self_page))
            else ""
        )
        ri_page_xml = (
            ""
            if is_self_anchor
            else format_ri_page(
                target_title,
                target_info=target_info,
                current_space_key=src_space_key,
            )
        )
        link_xml = (
            f'<ac:link{card_attr}{anchor_attr}>'
            f'{ri_page_xml}'
            f'<ac:link-body>{link_label}</ac:link-body>'
            f'</ac:link>'
        )
        return f"<p>{link_xml}</p>" if ref_type == "link_to_page" else link_xml

    def resolve_pending_external_references(self, scope: Optional[str] = None) -> int:
        """レジストリに蓄積された過去実行の未解決参照を、移行済みノード等で事後自動更新（方式A）する。
        - scope="all" (既定): migration_map + external_migration_map の全ノードをターゲット候補にする
        - scope="current_run": 今回移行した migration_map 内のノード宛て参照のみを対象にする（redo-subtree 向け高速化）
        - scope="none": 事後自動更新をスキップする
        """
        eff_scope = str(scope or getattr(self, "backward_resolve_scope", "all") or "all").strip().lower()
        if eff_scope not in ("all", "current_run", "none"):
            eff_scope = "all"
        if eff_scope == "none":
            logger.info("Skipping backward reference resolution (scope=none).")
            return 0

        pending = list(self._registry_data.get("unresolved_references") or [])
        if not pending:
            return 0
        if eff_scope == "current_run" and not self.migration_map:
            logger.info(
                f"Backward reference resolution skipped: 0 nodes migrated in current run "
                f"(pending_total={len(pending)}, scope=current_run)."
            )
            return 0

        target_stores: Tuple[Optional[Dict[str, Dict[str, Any]]], ...] = (
            (self.migration_map,) if eff_scope == "current_run" else (self.migration_map, self.external_migration_map)
        )
        lookup_index = self._build_registry_lookup_index(target_stores)

        by_norm_id, _ = lookup_index
        matched_by_page: Dict[str, List[Tuple[Dict[str, Any], Dict[str, Any]]]] = {}
        still_unresolved: List[Dict[str, Any]] = []
        remapped_src_count = 0
        for ref in pending:
            stored_src_cid = str(ref.get("source_confluence_id") or "").strip()
            src_nid = normalize_notion_id(ref.get("source_notion_id"))
            live_src_info = by_norm_id.get(src_nid) if src_nid else None
            live_src_cid = str((live_src_info or {}).get("confluence_id") or "").strip()
            if live_src_cid and stored_src_cid and live_src_cid != stored_src_cid:
                remapped_src_count += 1
            src_page_id = live_src_cid or stored_src_cid
            marker_id = str(ref.get("marker_id") or ref.get("id") or "").strip()
            target_info = self._match_registry_target(ref, lookup_index=lookup_index)
            if src_page_id and marker_id and target_info:
                matched_by_page.setdefault(src_page_id, []).append((ref, target_info))
            else:
                still_unresolved.append(ref)
        if remapped_src_count:
            logger.info(
                f"Backward reference resolution: remapped {remapped_src_count} stale source_confluence_id(s) via source_notion_id."
            )

        if not matched_by_page:
            logger.info(
                f"Backward reference resolution: 0/{len(pending)} pending reference(s) matched (scope={eff_scope})."
            )
            return 0

        total_pages = len(matched_by_page)
        matched_refs_total = sum(len(v) for v in matched_by_page.values())
        logger.info(
            f"Backward-resolving {matched_refs_total} pending reference(s) across {total_pages} page(s) "
            f"(scope={eff_scope}, pending_total={len(pending)})..."
        )
        if self.dashboard:
            self.dashboard.set_main_task(
                f"Pass 2 後処理: 過去ページの未解決参照を解決中 ({total_pages} ページ / scope={eff_scope})..."
            )

        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        resolved_history = list(self._registry_data.get("resolved_references") or [])

        def _process_one_page(
            src_page_id: str, pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]]
        ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int]:
            if self.cancel_manager:
                self.cancel_manager.check_cancelled()
            local_resolved: List[Dict[str, Any]] = []
            local_unresolved: List[Dict[str, Any]] = []
            local_stale = 0
            try:
                page_obj = self.client.get_page_by_id(src_page_id, expand="body.storage,version,title,space")
                if not page_obj:
                    return local_resolved, [ref for ref, _ in pairs], local_stale

                body_container = page_obj.get("body")
                storage_container = body_container.get("storage") if isinstance(body_container, dict) else None
                has_valid_body = isinstance(storage_container, dict) and isinstance(storage_container.get("value"), str)
                body_val = storage_container.get("value") if has_valid_body else ""
                current_version = (page_obj.get("version") or {}).get("number", 1)
                page_title = page_obj.get("title") or ""
                space_key = (
                    ((page_obj.get("space") or {}).get("key"))
                    or extract_space_key_from_url(((page_obj.get("_links") or {}).get("webui")))
                    or self.space_key
                )

                updated_body = body_val
                page_resolved_refs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
                for ref, target_info in pairs:
                    marker_id = str(ref.get("marker_id") or ref.get("id") or "").strip()
                    if f"unresolved-start:{marker_id}" not in updated_body:
                        if has_valid_body:
                            # 既に別実行・上書き等でマーカーが消失しているため再試行対象から除去
                            local_stale += 1
                        else:
                            local_unresolved.append(ref)
                        continue
                    pattern = re.compile(
                        rf'<ac:structured-macro[^>]*ac:name="anchor"[^>]*>\s*'
                        rf'<ac:parameter[^>]*>unresolved-start:{re.escape(marker_id)}</ac:parameter>\s*'
                        rf'</ac:structured-macro>.*?'
                        rf'<ac:structured-macro[^>]*ac:name="anchor"[^>]*>\s*'
                        rf'<ac:parameter[^>]*>unresolved-end:{re.escape(marker_id)}</ac:parameter>\s*'
                        rf'</ac:structured-macro>',
                        re.DOTALL,
                    )
                    if not pattern.search(updated_body):
                        if has_valid_body:
                            local_stale += 1
                        else:
                            local_unresolved.append(ref)
                        continue
                    replacement_html = self._render_resolved_reference_html(
                        ref,
                        target_info,
                        source_space_key=space_key,
                    )
                    updated_body = pattern.sub(lambda _m, r=replacement_html: r, updated_body)
                    page_resolved_refs.append((ref, target_info))

                if page_resolved_refs and updated_body != body_val:
                    self.client.update_page(
                        page_id=src_page_id,
                        space_key=space_key,
                        title=page_title,
                        body=updated_body,
                        current_version=current_version,
                    )
                    for ref, target_info in page_resolved_refs:
                        res_rec = dict(ref)
                        res_rec["resolved_at"] = now_iso
                        res_rec["resolved_confluence_id"] = str(target_info.get("confluence_id") or "")
                        res_rec["resolved_url"] = str(target_info.get("url") or "")
                        local_resolved.append(res_rec)
                    logger.info(
                        f"Backward-resolved {len(page_resolved_refs)} reference(s) on past page [{page_title}] (ID: {src_page_id})."
                    )
                elif has_valid_body and not page_resolved_refs:
                    # すべてマーカー消失（解決済み・上書き済み）だった場合
                    pass
                else:
                    for ref, _ in pairs:
                        if ref not in local_unresolved:
                            local_unresolved.append(ref)
            except Exception as e:
                logger.warning(f"Failed to backward-resolve references on page {src_page_id}: {e}")
                for ref, _ in pairs:
                    if ref not in local_unresolved:
                        local_unresolved.append(ref)
            return local_resolved, local_unresolved, local_stale

        resolved_count = 0
        stale_dropped = 0
        done_pages = 0
        last_prog_ts = time.monotonic()
        workers = min(max(1, int(self.page_workers or 1)), total_pages)
        items_list = list(matched_by_page.items())

        if workers > 1:
            results_by_idx: Dict[int, Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int]] = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
                fut_to_idx = {
                    executor.submit(_process_one_page, pid, pairs): idx
                    for idx, (pid, pairs) in enumerate(items_list)
                }
                for fut in concurrent.futures.as_completed(fut_to_idx):
                    idx = fut_to_idx[fut]
                    l_res, l_unres, l_stale = fut.result()
                    results_by_idx[idx] = (l_res, l_unres, l_stale)
                    resolved_count += len(l_res)
                    stale_dropped += l_stale
                    done_pages += 1
                    now_ts = time.monotonic()
                    if done_pages % 25 == 0 or (now_ts - last_prog_ts >= 10.0):
                        last_prog_ts = now_ts
                        logger.info(
                            f"  [BackwardResolve] {done_pages}/{total_pages} page(s) processed "
                            f"(resolved={resolved_count}, stale_cleaned={stale_dropped})"
                        )
            for idx in range(len(items_list)):
                l_res, l_unres, _ = results_by_idx[idx]
                resolved_history.extend(l_res)
                still_unresolved.extend(l_unres)
        else:
            for pid, pairs in items_list:
                l_res, l_unres, l_stale = _process_one_page(pid, pairs)
                resolved_history.extend(l_res)
                still_unresolved.extend(l_unres)
                resolved_count += len(l_res)
                stale_dropped += l_stale
                done_pages += 1
                now_ts = time.monotonic()
                if done_pages % 25 == 0 or (now_ts - last_prog_ts >= 10.0):
                    last_prog_ts = now_ts
                    logger.info(
                        f"  [BackwardResolve] {done_pages}/{total_pages} page(s) processed "
                        f"(resolved={resolved_count}, stale_cleaned={stale_dropped})"
                    )

        logger.info(
            f"Backward reference resolution completed: resolved={resolved_count}, "
            f"stale_cleaned={stale_dropped}, remaining={len(still_unresolved)} (scope={eff_scope})."
        )
        self._registry_data["unresolved_references"] = still_unresolved
        self._registry_data["resolved_references"] = resolved_history
        self._resolved_references_log = resolved_history
        return resolved_count

    def save_registry(self) -> Optional[str]:
        """現在の移行結果・外部DB更新・未解決参照リストを --registry ファイルへマージ保存する。"""
        if not self.registry_path:
            return None
        merge_nodes_into_registry(
            self._registry_data,
            migration_map=self.migration_map,
            space_key=self.space_key,
            raw_titles_by_id=self._raw_titles_by_id,
            external_updates=self._external_db_updates,
        )
        existing_unresolved = list(self._registry_data.get("unresolved_references") or [])
        seen_ids = {str(r.get("marker_id") or r.get("id") or "") for r in existing_unresolved}
        for ref in self.get_unresolved_references():
            mid = str(ref.get("marker_id") or ref.get("id") or "")
            if mid and mid in seen_ids:
                continue
            if mid:
                seen_ids.add(mid)
            existing_unresolved.append(ref)
        self._registry_data["unresolved_references"] = existing_unresolved
        save_registry_file(self.registry_path, self._registry_data)
        logger.info(
            f"Saved migration registry to {self.registry_path} "
            f"(nodes={len(self._registry_data.get('nodes', {}))}, "
            f"unresolved={len(existing_unresolved)}, "
            f"resolved={len(self._registry_data.get('resolved_references', []))})."
        )
        return self.registry_path

    @staticmethod
    def _strip_db_csv_notice_panels(
        body: str,
        db_titles: Iterable[str],
        filenames: Iterable[str] = (),
    ) -> str:
        """ページ本文から指定DBのAPI上限CSV添付案内infoマクロを削除する。"""
        if not body:
            return body
        from html import escape as _xml_escape

        title_variants: Set[str] = set()
        safe_names: Set[str] = set()
        for raw_t in (db_titles or ()):
            t = str(raw_t or "").strip()
            if not t:
                continue
            title_variants.add(t)
            title_variants.add(_xml_escape(t))
            safe_n = re.sub(r'[\\/:*?"<>|]+', "_", t).strip()
            if safe_n:
                safe_names.add(safe_n)
                safe_names.add(_xml_escape(safe_n))
        exact_fnames: Set[str] = set()
        for fn in (filenames or ()):
            f = str(fn or "").strip()
            if f:
                exact_fnames.add(f)
                exact_fnames.add(_xml_escape(f))

        if not title_variants and not safe_names and not exact_fnames:
            return body

        overflow_fname_pats = [
            re.compile(rf'ri:filename="{re.escape(sn)}_(?:webui_import|delta)_remaining_\d+rows\.csv"')
            for sn in safe_names
        ]
        exact_fname_pats = [f'ri:filename="{ef}"' for ef in exact_fnames]

        def _is_target_notice(macro_xml: str) -> bool:
            if "API 作成上限" not in macro_xml and "remaining_" not in macro_xml:
                return False
            for tv in title_variants:
                if f"データベース「{tv}」は API 作成上限" in macro_xml:
                    return True
            for ep in exact_fname_pats:
                if ep in macro_xml:
                    return True
            for pat in overflow_fname_pats:
                if pat.search(macro_xml):
                    return True
            return False

        # ネストを避けて info マクロ単位で置換（非貪欲）
        macro_pat = re.compile(
            r'<ac:structured-macro\b[^>]*ac:name="info"[^>]*>.*?</ac:structured-macro>',
            re.DOTALL,
        )
        return macro_pat.sub(lambda m: "" if _is_target_notice(m.group(0)) else m.group(0), body)

    def _cleanup_old_db_overflow_csv_attachments(
        self,
        page_id: str,
        db_titles: Iterable[str],
        keep_filename: Optional[str] = None,
    ) -> int:
        """指定ページ上に残っている対象DBの古い残余行CSV添付ファイルを削除する。"""
        if not page_id or not hasattr(self.client, "get_page_attachments") or not hasattr(self.client, "delete_attachment"):
            return 0
        safe_names: List[str] = []
        seen_sn: Set[str] = set()
        for raw_t in (db_titles or ()):
            t = str(raw_t or "").strip()
            if not t:
                continue
            sn = re.sub(r'[\\/:*?"<>|]+', "_", t).strip()
            if sn and sn not in seen_sn:
                seen_sn.add(sn)
                safe_names.append(sn)
        if not safe_names:
            return 0
        patterns = [
            re.compile(rf"^{re.escape(sn)}_(?:webui_import|delta)_remaining_\d+rows\.csv$")
            for sn in safe_names
        ]
        keep_norm = str(keep_filename or "").strip()
        deleted = 0
        try:
            atts = self.client.get_page_attachments(str(page_id)) or []
        except Exception as e:
            logger.debug(f"Could not list attachments for overflow CSV cleanup on page {page_id}: {e}")
            return 0
        for att in atts:
            if not isinstance(att, dict):
                continue
            att_id = str(att.get("id") or "").strip()
            att_title = str(att.get("title") or "").strip()
            if not att_id or not att_title or (keep_norm and att_title == keep_norm):
                continue
            if not any(p.match(att_title) for p in patterns):
                continue
            try:
                if self.client.delete_attachment(att_id):
                    deleted += 1
                    if hasattr(self.client, "_page_attachments_cache") and hasattr(self.client, "_cache_lock"):
                        with self.client._cache_lock:
                            cmap = self.client._page_attachments_cache.get(str(page_id))
                            if isinstance(cmap, dict):
                                cmap.pop(att_title, None)
                    logger.info(f"Deleted obsolete overflow CSV attachment [{att_title}] (ID: {att_id}) from page {page_id}.")
            except Exception as e:
                logger.warning(f"Failed to delete obsolete overflow CSV attachment [{att_title}] (ID: {att_id}) from page {page_id}: {e}")
        return deleted

    def _flush_pending_db_csv_notices(self) -> None:
        """600件超DBのWebUIインポート用CSVを添付したページの本文先頭に、ダウンロードリンク付き案内パネルを追記（古い案内は削除）する。"""
        with self._lock:
            add_items = dict(self._pending_db_csv_notices)
            self._pending_db_csv_notices.clear()
            rem_items = dict(self._pending_db_csv_notice_removals)
            self._pending_db_csv_notice_removals.clear()
        page_ids = list(dict.fromkeys([*add_items.keys(), *rem_items.keys()]))
        if not page_ids:
            return

        from html import escape as _xml_escape

        for page_id in page_ids:
            notices = add_items.get(page_id, [])
            removals = rem_items.get(page_id, [])
            try:
                latest = self.client.get_page_by_id(page_id, expand="version,body.storage,space")
                if not latest:
                    continue
                cur_ver = (latest.get("version") or {}).get("number", 1)
                cur_title = latest.get("title") or ""
                cur_body = ((latest.get("body") or {}).get("storage") or {}).get("value") or ""
                cur_space = ((latest.get("space") or {}).get("key")) or self.space_key

                strip_titles: List[str] = []
                strip_fnames: List[str] = []
                for entry in (*removals, *notices):
                    if entry.get("db_title"):
                        strip_titles.append(str(entry["db_title"]))
                    for dt in (entry.get("db_titles") or ()):
                        if dt:
                            strip_titles.append(str(dt))
                    if entry.get("filename"):
                        strip_fnames.append(str(entry["filename"]))
                    for fn in (entry.get("filenames") or ()):
                        if fn:
                            strip_fnames.append(str(fn))

                cleaned_body = self._strip_db_csv_notice_panels(cur_body, strip_titles, strip_fnames)

                panel_parts: List[str] = []
                for n in notices:
                    fname = str(n.get("filename") or "")
                    if not fname:
                        continue
                    db_title = _xml_escape(str(n.get("db_title") or ""))
                    row_count = int(n.get("rows") or 0)
                    rem_count = int(n.get("remaining_rows") or max(0, row_count - MAX_CONFLUENCE_DB_CREATE_ROWS))
                    created_count = int(n.get("created_rows") or max(0, row_count - rem_count))
                    cell_cap = int(n.get("max_cells") if n.get("max_cells") is not None else self.max_db_create_cells)
                    limit_label = (
                        f"{MAX_CONFLUENCE_DB_CREATE_ROWS}件 / {cell_cap}セル"
                        if cell_cap > 0
                        else f"{MAX_CONFLUENCE_DB_CREATE_ROWS}件"
                    )
                    esc_fname = _xml_escape(fname)
                    panel_parts.append(
                        f'<ac:structured-macro ac:name="info"><ac:rich-text-body>'
                        f"<p><strong>データベース「{db_title}」は API 作成上限（{limit_label}）を超えるため（全{row_count}件）、"
                        f"先頭 {created_count} 件で作成しました。</strong></p>"
                        f"<p>既存レコードがあるため、Web UI から残り {rem_count} 件の CSV ファイルをインポートすると View・カラム型を保持したままレコード追加できます: "
                        f'<ac:link><ri:attachment ri:filename="{esc_fname}" />'
                        f"<ac:plain-text-link-body><![CDATA[{fname}]]></ac:plain-text-link-body></ac:link></p>"
                        f"</ac:rich-text-body></ac:structured-macro>"
                    )
                new_body = "".join(panel_parts) + cleaned_body
                if new_body == cur_body:
                    continue
                self.client.update_page(
                    page_id=page_id,
                    space_key=cur_space,
                    title=cur_title,
                    body=new_body,
                    current_version=cur_ver,
                )
                if panel_parts:
                    logger.info(f"Updated WebUI import CSV download notice on page [{cur_title}] (ID: {page_id}, v{cur_ver + 1}).")
                else:
                    logger.info(f"Removed obsolete WebUI import CSV download notice from page [{cur_title}] (ID: {page_id}, v{cur_ver + 1}).")
            except Exception as e:
                logger.warning(f"Failed updating WebUI import CSV notice on page {page_id}: {e}")

    def save_inpage_repair_candidates(self, output_path: str = "reports/inpage_link_repair_candidates.json") -> Optional[str]:
        """移行中に検出されたアンカー欠落の可能性のある自ページリンク一覧をJSONレポートとして出力する。"""
        candidates = getattr(self.converter, "inpage_repair_candidates", [])
        if not candidates:
            return None

        with self._lock:
            for c in candidates:
                p_id = c.get("page_id")
                m_info = None
                if p_id:
                    m_info = self.migration_map.get(p_id) or self.migration_map.get(normalize_notion_id(p_id))
                if m_info:
                    if self._is_aggregated_registry_entry(m_info):
                        c.pop("confluence_page_id", None)
                        c["is_aggregated_target"] = True
                        c["status"] = "skipped_aggregated_target"
                        continue
                    c["confluence_page_id"] = m_info.get("confluence_id")
                    if not c.get("page_title"):
                        c["page_title"] = m_info.get("title", "")

        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        try:
            with open(output_path, "w", encoding="utf-8") as f:
                json.dump(candidates, f, ensure_ascii=False, indent=2)
            logger.info(f"📋 アンカー欠落の可能性のある自ページリンク修復候補リスト ({len(candidates)}件) を出力しました: {output_path}")
            print(f"\n💡 [In-Page Links] アンカー欠落の可能性のある自ページリンクを {len(candidates)} 件検出しました。")
            print(f"   修復候補リスト: {output_path}")
            print(f"   Notion API による自動修復を実行する場合: python migrate.py --repair-inpage-links --notion-token <YOUR_NOTION_TOKEN>\n")
            return output_path
        except Exception as e:
            logger.warning(f"修復候補リスト保存失敗 ({output_path}): {e}")
            return None

    def _extract_referenced_node_ids(self, blocks: List[Dict[str, Any]]) -> Set[str]:
        """ブロックリストから参照されている他のNotionノードID（UUID正規化形式）を抽出する。"""
        referenced_ids = set()
        uuid_pattern = re.compile(r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}")

        def _scan_rich_text(rts: List[Dict[str, Any]]):
            for t in rts:
                if not isinstance(t, dict):
                    continue
                text_obj = t.get("text") or {}
                link_obj = text_obj.get("link") or {}
                href = t.get("href") or link_obj.get("url") or ""
                if href:
                    matches = uuid_pattern.findall(href)
                    for m in matches:
                        referenced_ids.add(m.replace("-", "").lower())
                mention = t.get("mention") or {}
                m_type = mention.get("type")
                if m_type == "page":
                    p_id = (mention.get("page") or {}).get("id")
                    if p_id:
                        referenced_ids.add(p_id.replace("-", "").lower())
                elif m_type == "database":
                    d_id = (mention.get("database") or {}).get("id")
                    if d_id:
                        referenced_ids.add(d_id.replace("-", "").lower())

        for b in blocks:
            b_type = b.get("type", "")
            data = b.get(b_type, {})
            if isinstance(data, dict):
                rts = data.get("rich_text", [])
                if isinstance(rts, list):
                    _scan_rich_text(rts)

            if b_type == "link_to_page":
                link_data = b.get("link_to_page", {})
                t_id = link_data.get("page_id") or link_data.get("database_id")
                if t_id:
                    referenced_ids.add(t_id.replace("-", "").lower())

            if b.get("children_blocks"):
                referenced_ids.update(self._extract_referenced_node_ids(b["children_blocks"]))

        return referenced_ids

    def _build_incoming_links_map(self, root_node: PageNode) -> Dict[str, List[Dict[str, Any]]]:
        """全ノードを走査し、各ターゲットノードに対する受信リンク（リンク元一覧）を構築する (Task B.9)。"""
        incoming_map: Dict[str, List[Dict[str, Any]]] = {}
        seen_sources: Dict[str, Set[str]] = {}

        norm_to_node_id: Dict[str, str] = {}
        def _index_node_ids(n: PageNode):
            norm = n.id.replace("-", "").lower()
            norm_to_node_id[norm] = n.id
            norm_to_node_id[n.id] = n.id
            for c in n.children:
                _index_node_ids(c)
        _index_node_ids(root_node)

        skipped_rows = getattr(self.converter, "skipped_db_rows", None) or {}
        ext_map = getattr(self, "external_migration_map", None) or {}

        def _resolve_source_entry(n: PageNode) -> Optional[Dict[str, Any]]:
            norm_id = n.id.replace("-", "").lower()
            source_info = (
                self.migration_map.get(n.id)
                or self.migration_map.get(norm_id)
                or ext_map.get(n.id)
                or ext_map.get(norm_id)
                or {}
            )
            source_url = source_info.get("url")
            source_title = source_info.get("title") or n.title
            if not source_url:
                skipped_info = skipped_rows.get(n.id) or skipped_rows.get(norm_id) or {}
                if skipped_info.get("url"):
                    source_url = skipped_info.get("url")
                    source_title = skipped_info.get("title") or source_title
            if not source_url:
                # URL 未解決のノードをそのまま入れると <ri:page> タイトル解決になり UNDEFINED リンク化するため除外する
                return None
            entry: Dict[str, Any] = {
                "id": n.id,
                "title": source_title,
                "url": source_url,
            }
            if source_info.get("confluence_id"):
                entry["confluence_id"] = source_info["confluence_id"]
            if source_info.get("space_key"):
                entry["space_key"] = source_info["space_key"]
            return entry

        def _traverse(n: PageNode):
            if n.blocks:
                ref_norms = self._extract_referenced_node_ids(n.blocks)
                if ref_norms:
                    source_entry = _resolve_source_entry(n)
                    if source_entry is not None:
                        for ref in ref_norms:
                            target_id = norm_to_node_id.get(ref)
                            if target_id and target_id != n.id:
                                src_set = seen_sources.get(target_id)
                                if src_set is None:
                                    src_set = set()
                                    seen_sources[target_id] = src_set
                                    incoming_map[target_id] = []
                                if n.id not in src_set:
                                    src_set.add(n.id)
                                    incoming_map[target_id].append(source_entry)

            for c in n.children:
                _traverse(c)

        _traverse(root_node)
        return incoming_map

    def _resolve_and_update_single_node(self, node: PageNode) -> bool:
        """パス2: 単一ノードの相互リンクおよび埋め込みDBビューを解決して更新する。実際に更新した場合 True を返す。"""
        updated_remote = False
        if self.cancel_manager:
            self.cancel_manager.check_cancelled()

        if self.checkpoint and self.checkpoint.is_pass2_done(node.id):
            logger.debug(f"[RESUME] Skipping Pass 2 update for [{node.title}] (already completed)")
            if self.dashboard:
                self.dashboard.record_pass2_skip(node.title)
            if self.prune_blocks_on_pass2:
                node.blocks = []
                node.properties = {}
            return False

        if node.node_type in ("page", "database_row") and (node.blocks or node.properties):
            with self._lock:
                page_info = self.migration_map.get(node.id)
                pass1_body_sha1 = self._pass1_body_hashes.get(node.id)
                pass1_emoji_done = node.id in self._pass1_emoji_ok
            if page_info:
                if self._is_aggregated_registry_entry(page_info):
                    logger.debug(
                        f"Pass 2 skipped aggregated entry [{node.title}] "
                        f"(target aggregation page ID: {page_info.get('confluence_id')})"
                    )
                    if self.checkpoint:
                        self.checkpoint.record_pass2(node.id)
                    if self.dashboard:
                        self.dashboard.record_pass2_skip(node.title)
                    return False
                conf_id = page_info["confluence_id"]
                try:
                    if self.dashboard:
                        self.dashboard.set_worker_busy(node.title, node_type=node.node_type)
                    incoming = getattr(self, "incoming_links_map", {}).get(node.id, [])
                    db_url = getattr(node, "parent_db_url", None)
                    entry_id = getattr(node, "entry_id", None)
                    new_body = self.converter.generate_page_content(
                        node, db_url=db_url, entry_id=entry_id, incoming_links=incoming
                    )
                    new_body_cmp = new_body if new_body.strip() else "<p>（本文なし）</p>"
                    if self.telemetry:
                        for m in re.findall(r'<ac:structured-macro ac:name="([^"]+)"', new_body_cmp):
                            self.telemetry.record_macro(m)

                    new_body_sha1 = hashlib.sha1(new_body_cmp.encode("utf-8")).hexdigest()
                    if pass1_body_sha1 is not None and pass1_body_sha1 == new_body_sha1:
                        if node.icon and not pass1_emoji_done:
                            self.client.set_page_emoji(conf_id, node.icon)
                        logger.debug(f"Pass 2 skipped unchanged page [{node.title}] (ID: {conf_id})")
                        if self.checkpoint:
                            self.checkpoint.record_pass2(node.id)
                        if self.dashboard:
                            self.dashboard.record_pass2_done(node.title)
                    else:
                        latest = self.client.get_page_by_id(conf_id, expand="version")
                        if latest:
                            current_ver = latest.get("version", {}).get("number", 1)
                            title_to_update = page_info.get("title") or node.title
                            self.client.update_page(
                                page_id=conf_id,
                                space_key=str(page_info.get("space_key") or self.space_key),
                                title=title_to_update,
                                body=new_body_cmp,
                                current_version=current_ver,
                            )
                            # アイコンが未設定またはPass 1で失敗していた場合の確実な再設定
                            if node.icon and not pass1_emoji_done:
                                self.client.set_page_emoji(conf_id, node.icon)
                            logger.info(f"Pass 2 updated page [{node.title}] (ID: {conf_id}, v{current_ver + 1}) with resolved views & links")
                            updated_remote = True
                            if self.checkpoint:
                                self.checkpoint.record_pass2(node.id)
                            if self.dashboard:
                                self.dashboard.record_pass2_done(node.title)
                except CheckpointWriteError as ce:
                    if self.cancel_manager:
                        self.cancel_manager.trigger_error_halt(f"Checkpoint write error during Pass 2 for [{node.title}]: {ce}")
                    raise
                except Exception as e:
                    logger.error(f"Pass 2 update error for page {node.title} ({conf_id}): {e}")
                    with self._lock:
                        self.pass2_errors.append({
                            "node_id": str(node.id),
                            "title": str(node.title),
                            "confluence_id": str(conf_id),
                            "error": str(e),
                        })
                    if self.telemetry:
                        self.telemetry.record_error(e, context=f"Pass 2 update [{node.title}] ({conf_id})")
                    if self.dashboard:
                        self.dashboard.record_error(f"Pass 2 update error: {node.title}")
                finally:
                    if self.dashboard:
                        self.dashboard.set_worker_idle()
        else:
            if self.checkpoint:
                try:
                    self.checkpoint.record_pass2(node.id)
                except CheckpointWriteError as ce:
                    if self.cancel_manager:
                        self.cancel_manager.trigger_error_halt(f"Checkpoint write error during Pass 2 for [{node.title}]: {ce}")
                    raise
            if self.dashboard:
                self.dashboard.record_pass2_skip(node.title)

        if self.prune_blocks_on_pass2:
            node.blocks = []
            node.properties = {}
        return updated_remote

    def _get_db_migration_mode(self, db_node: PageNode) -> str:
        """DBノードの移行方式 ('aggregated' / 'individual' / 'skip' / 'csv_only' / 'static_table' 等) を返す。"""
        return resolve_db_migration_mode(
            db_node,
            individual_db_child_threshold=self.individual_db_child_threshold,
            mode_overrides=self.db_mode_overrides,
            auto_static_table=self.auto_static_table,
            static_table_max_rows=self.static_table_max_rows,
            static_table_max_cols=self.static_table_max_cols,
            static_table_candidate_ids=self._auto_static_table_ids,
        )

    def _is_aggregated_db(self, db_node: PageNode) -> bool:
        """DBが1ページ集約方式（本文あり行あり、かつ aggregated / csv_only / static_table）かを判定する。"""
        if analyze_database_child_page_stats(db_node)["skip_child_pages"]:
            return False
        return self._get_db_migration_mode(db_node) in ("aggregated", "csv_only", "static_table")

    def _get_db_max_create_cells(self, db_node: PageNode) -> int:
        """DBごとの max_db_create_cells 上書き値（未指定時は全体設定）を返す。"""
        if self.db_max_cells_overrides:
            norm_id = normalize_notion_id(getattr(db_node, "id", "") or "")
            if norm_id in self.db_max_cells_overrides:
                return self.db_max_cells_overrides[norm_id]
            raw_id = getattr(db_node, "id", "") or ""
            if raw_id in self.db_max_cells_overrides:
                return self.db_max_cells_overrides[raw_id]
        return self.max_db_create_cells

    def _import_database_as_csv_page(
        self,
        node: PageNode,
        parent_id: Optional[str],
        overwrite: bool,
        allow_sub_parallel: bool = True,
        existing_agg_pages_meta: Optional[List[Dict[str, Any]]] = None,
        skip_nested_children: bool = False,
        render_mode: str = "csv_only",
    ) -> str:
        """Confluence DBを作成せず、通常ページ (HTML固定テーブル static_table または CSV添付 csv_only)＋必要時の集約詳細ページを作成する。"""
        is_static = (render_mode == "static_table")
        target_title, existing_page = self._resolve_unique_page_title(
            base_title=node.title,
            notion_node_id=node.id,
            allow_existing_overwrite=overwrite,
            is_database=False,
        )
        node.title = target_title

        db_props = getattr(node, "properties", None) or {}
        db_desc = str(db_props.get("_db_description") or "").strip()
        has_explicit_icon = bool(db_props.get("_db_has_explicit_icon")) or (
            bool(getattr(node, "icon", None)) and node.icon != "🗄️"
        )
        db_stats = analyze_database_child_page_stats(node)
        skip_row_pages = bool(db_stats["skip_child_pages"])
        is_aggregated_mode = not skip_row_pages
        node._skipped_row_child_pages = skip_row_pages
        node._aggregated_mode = is_aggregated_mode

        desc_html = (
            "<p>" + "<br/>".join(html.escape(ln) for ln in db_desc.splitlines()) + "</p>"
            if db_desc
            else ""
        )

        # static_table かつ本文なしレコードのみ (1 DB = 1 ページ新規作成) の場合は
        # 初期 create_page 1 回でテーブル本文まで書き切り、get_page_by_id + update_page を省略する
        single_shot_static = is_static and skip_row_pages and not (existing_page and overwrite)
        if single_shot_static:
            table_html = self.converter.generate_database_static_table_html(node, {})
            full_body = f"{desc_html}{table_html}"
            confluence_page_id, _ = self._create_or_update_page(
                title=target_title,
                body=full_body,
                parent_id=parent_id,
                overwrite=False,
            )
            webui = f"/spaces/{self.space_key}/pages/{confluence_page_id}"
            confluence_url = f"{self._web_base_url()}{webui}"
            self._apply_root_private_restriction(node, confluence_page_id)
            if has_explicit_icon and getattr(node, "icon", None):
                self.client.set_page_emoji(confluence_page_id, node.icon)
            if getattr(node, "cover", None):
                self._process_cover(node, confluence_page_id)
            self._register_skipped_db_rows(node, confluence_url)
            logger.info(
                f"[DB Triage] Migrated database [{node.title}] (ID: {node.id}) as static_table page in single shot "
                f"(Confluence Page ID: {confluence_page_id}, rows: {db_stats['total_rows']})"
            )
            with self._lock:
                self.migration_map[node.id] = {
                    "confluence_id": confluence_page_id,
                    "title": node.title,
                    "url": confluence_url,
                    "node_type": "page",
                }
                if self.checkpoint:
                    self.checkpoint.record_pass1(
                        node_id=node.id,
                        confluence_id=confluence_page_id,
                        title=node.title,
                        url=confluence_url,
                        node_type="page",
                    )
            if self.dashboard:
                self.dashboard.record_pass1_done(node.title, node_type="page")
            return confluence_page_id

        if existing_page and overwrite:
            confluence_page_id = str(existing_page["id"])
            webui = existing_page.get("_links", {}).get("webui", f"/spaces/{self.space_key}/pages/{confluence_page_id}")
        else:
            placeholder_body = "<p>テーブルを生成中...</p>" if is_static else "<p>CSVデータを生成中...</p>"
            confluence_page_id, _ = self._create_or_update_page(
                title=target_title,
                body=placeholder_body,
                parent_id=parent_id,
                overwrite=False,
            )
            webui = f"/spaces/{self.space_key}/pages/{confluence_page_id}"
        confluence_url = f"{self._web_base_url()}{webui}"

        self._apply_root_private_restriction(node, confluence_page_id)
        if has_explicit_icon and getattr(node, "icon", None):
            self.client.set_page_emoji(confluence_page_id, node.icon)
        if getattr(node, "cover", None):
            self._process_cover(node, confluence_page_id)

        child_link_map: Dict[str, str] = {}
        agg_pages_meta: List[Dict[str, Any]] = []
        agg_page_id: Optional[str] = None
        agg_page_title: Optional[str] = None
        agg_page_url: Optional[str] = None

        if skip_row_pages:
            self._register_skipped_db_rows(node, confluence_url)
        else:
            self._register_skipped_db_rows(node, confluence_url, skip_only_bodyless=True)
            body_children: List[PageNode] = []
            nested_children_by_row: List[Tuple[PageNode, List[PageNode]]] = []
            for c in (node.children or []):
                if self.is_empty_database_row(c):
                    continue
                agg_subs, rem_subs = self._prepare_row_subpage_aggregation(c)
                if database_row_has_substantive_body(c) or agg_subs:
                    body_children.append(c)
                if rem_subs:
                    nested_children_by_row.append((c, rem_subs))
            if existing_agg_pages_meta is not None:
                agg_pages_meta = existing_agg_pages_meta
            else:
                agg_pages_meta = self._provision_aggregated_detail_pages(
                    db_node=node,
                    body_children=body_children,
                    parent_id=confluence_page_id,
                    overwrite=overwrite,
                    child_link_map=child_link_map,
                )
            row_to_agg_page_id: Dict[str, str] = {}
            if agg_pages_meta:
                first_agg = agg_pages_meta[0]
                agg_page_id = first_agg["confluence_id"]
                agg_page_title = first_agg["title"]
                agg_page_url = first_agg["url"]
                for pm in agg_pages_meta:
                    pm_cid = str(pm.get("confluence_id") or "")
                    for rid in (pm.get("row_ids") or []):
                        if pm_cid:
                            row_to_agg_page_id[rid] = pm_cid
            if nested_children_by_row and not skip_nested_children:
                grouped_nested: Dict[Optional[str], List[PageNode]] = {}
                for row_c, rem_subs in nested_children_by_row:
                    target_pid = row_to_agg_page_id.get(row_c.id) or agg_page_id or confluence_page_id
                    if row_to_agg_page_id.get(row_c.id):
                        setattr(row_c, "_aggregated_detail_page_id", row_to_agg_page_id[row_c.id])
                    grouped_nested.setdefault(target_pid, []).extend(rem_subs)
                for target_pid, group_children in grouped_nested.items():
                    self._import_children_concurrently(
                        parent_node=node,
                        children=group_children,
                        parent_id=target_pid,
                        overwrite=overwrite,
                        allow_sub_parallel=allow_sub_parallel,
                    )

        body_parts: List[str] = []
        if desc_html:
            body_parts.append(desc_html)

        if is_static:
            total_data_rows = db_stats["total_rows"]
            body_parts.append(self.converter.generate_database_static_table_html(node, child_link_map))
        else:
            csv_body = self.converter.generate_database_csv(
                node,
                child_link_map,
                use_text_title=True,
                add_hidden_link_col=is_aggregated_mode,
            )
            plain_csv, total_data_rows = _extract_plain_csv_from_structured_db_csv(csv_body)
            safe_db_name = re.sub(r'[\\/:*?"<>|]+', "_", (node.title or "database")).strip() or "database"
            csv_filename = f"{safe_db_name}.csv"
            csv_bytes = (plain_csv or "").encode("utf-8-sig")

            attached_ok = False
            try:
                att_res = self.client.upload_attachment(
                    confluence_page_id,
                    csv_filename,
                    csv_bytes,
                    mime_type="text/csv",
                )
                attached_ok = bool(att_res)
            except Exception as att_err:
                logger.warning(f"Failed to attach CSV [{csv_filename}] for csv_only DB [{node.title}]: {att_err}")

            esc_title = html.escape(node.title)
            esc_fname = html.escape(csv_filename)
            if attached_ok:
                body_parts.append(
                    f'<ac:structured-macro ac:name="info"><ac:rich-text-body>'
                    f"<p><strong>データベース「{esc_title}」（全 {total_data_rows} 件）のCSVデータ</strong></p>"
                    f"<p>このデータベースはConfluenceデータベースを作成せず、CSVファイルとして移行しました: "
                    f'<ac:link><ri:attachment ri:filename="{esc_fname}" />'
                    f"<ac:plain-text-link-body><![CDATA[{csv_filename}]]></ac:plain-text-link-body></ac:link></p>"
                    f"</ac:rich-text-body></ac:structured-macro>"
                )
            else:
                body_parts.append(
                    f'<ac:structured-macro ac:name="warning"><ac:rich-text-body>'
                    f"<p>データベース「{esc_title}」のCSVファイル（{esc_fname}）の添付に失敗しました。</p>"
                    f"</ac:rich-text-body></ac:structured-macro>"
                )

        if agg_pages_meta and not is_static:
            links_li = "".join(
                f'<li><a href="{html.escape(pm["url"])}">{html.escape(pm["title"])}</a></li>'
                for pm in agg_pages_meta
            )
            body_parts.append(f"<p><strong>レコード詳細ページ一覧</strong></p><ul>{links_li}</ul>")

        latest_p = self.client.get_page_by_id(confluence_page_id, expand="version")
        cur_ver = latest_p.get("version", {}).get("number", 1) if latest_p else 1
        self.client.update_page(
            page_id=confluence_page_id,
            space_key=self.space_key,
            title=target_title,
            body="".join(body_parts),
            current_version=cur_ver,
            parent_id=parent_id,
        )

        mode_label = "static_table page" if is_static else "CSV attachment page"
        logger.info(
            f"[DB Triage] Migrated database [{node.title}] (ID: {node.id}) as {mode_label} "
            f"(Confluence Page ID: {confluence_page_id}, rows: {total_data_rows}, aggregated_pages: {len(agg_pages_meta)})"
        )

        with self._lock:
            db_map_entry: Dict[str, Any] = {
                "confluence_id": confluence_page_id,
                "title": node.title,
                "url": confluence_url,
                "node_type": "page",
            }
            if is_aggregated_mode and agg_page_id:
                db_map_entry["aggregated_detail_page_id"] = agg_page_id
                db_map_entry["aggregated_detail_page_title"] = agg_page_title
                db_map_entry["aggregated_detail_page_url"] = agg_page_url
                if getattr(node, "_aggregated_detail_pages", None):
                    db_map_entry["aggregated_detail_pages"] = node._aggregated_detail_pages
            self.migration_map[node.id] = db_map_entry
            if self.checkpoint:
                self.checkpoint.record_pass1(
                    node_id=node.id,
                    confluence_id=confluence_page_id,
                    title=node.title,
                    url=confluence_url,
                    node_type="page",
                )
        if self.dashboard:
            self.dashboard.record_pass1_done(node.title, node_type="page")
        return confluence_page_id

    def _recreate_database_on_413(
        self,
        node: PageNode,
        confluence_page_id: str,
        recreate_ctx: Dict[str, Any],
    ) -> Tuple[str, List[Dict[str, Any]]]:
        """get_database_views が HTTP 413 を返した際、投入行数を半減させてDBを再作成し 413 解消を試みる。"""
        csv_body = recreate_ctx.get("csv_body") or ""
        cur_rows = int(recreate_ctx.get("created_rows") or 0)
        if not csv_body or cur_rows <= 1:
            return confluence_page_id, []

        space_id = self._resolve_space_id_with_recovery()
        if not space_id:
            return confluence_page_id, []

        cur_db_id = confluence_page_id
        orig_db_url = recreate_ctx.get("old_db_url") or ""
        db_parent_id = recreate_ctx.get("db_parent_id")
        parent_id = recreate_ctx.get("parent_id")
        agg_page_id = recreate_ctx.get("agg_page_id")
        wrapper_page_id = recreate_ctx.get("wrapper_page_id")
        wrapper_title = recreate_ctx.get("wrapper_title")
        db_desc = recreate_ctx.get("db_desc") or ""
        single_props = recreate_ctx.get("single_props") or []
        multi_props = recreate_ctx.get("multi_props") or []
        skip_row_pages = bool(recreate_ctx.get("skip_row_pages"))
        is_aggregated_mode = bool(recreate_ctx.get("is_aggregated_mode"))

        latest_views: List[Dict[str, Any]] = []
        new_overflow_csv = ""
        total_data_rows = int(recreate_ctx.get("total_rows") or cur_rows)
        new_created_rows = cur_rows
        new_db_url = orig_db_url
        individual_children: List[PageNode] = []
        if not is_aggregated_mode and not skip_row_pages:
            with self._lock:
                individual_children = [
                    c for c in (node.children or [])
                    if c.id in self.migration_map and not self.is_empty_database_row(c)
                ]
            if individual_children and db_parent_id:
                for c in individual_children:
                    c.entry_id = None
                self._reparent_pending_children_concurrently(individual_children, orig_db_url, db_parent_id)

        for attempt in range(1, 4):
            next_rows = max(1, cur_rows // 2)
            if next_rows >= cur_rows:
                break
            new_create_csv, new_overflow_csv, total_data_rows = _split_database_csv_for_row_limit(
                csv_body,
                max_rows=next_rows,
                max_cells=0,
            )
            remaining_rows = max(0, len(new_overflow_csv.splitlines()) - 1) if new_overflow_csv else 0
            new_created_rows = max(0, total_data_rows - remaining_rows)
            logger.warning(
                f"HTTP 413 detected on get_database_views for [{node.title}] (ID: {cur_db_id}, rows={cur_rows}). "
                f"Deleting and recreating DB with reduced rows={new_created_rows} (attempt {attempt}/3)..."
            )
            try:
                self.client.delete_database(cur_db_id)
            except Exception as del_err:
                logger.warning(f"Failed to delete oversized DB {cur_db_id} during 413 recovery: {del_err}")

            with self._get_parent_lock(db_parent_id):
                db_res = self.client.create_database(
                    space_id=space_id,
                    title=node.title,
                    parent_id=db_parent_id,
                    csv_body=new_create_csv,
                )
            cur_db_id = str(db_res["id"])
            webui = db_res.get("_links", {}).get("webui", f"/spaces/{self.space_key}/database/{cur_db_id}")
            new_db_url = f"{self._web_base_url()}{webui}"
            self._apply_root_private_restriction(node, cur_db_id)
            if single_props or multi_props:
                self.client.update_database_field_options(
                    cur_db_id,
                    single_select_fields=single_props,
                    multi_select_fields=multi_props,
                )
            latest_views = self.client.get_database_views(cur_db_id)
            err_status = self._get_client_views_error_status(cur_db_id)
            cur_rows = new_created_rows
            if err_status != 413:
                break

        # 分割CSV・ラッパーページ・migration_map・checkpointを新DBに合わせて更新
        if new_overflow_csv:
            remaining_rows = max(0, len(new_overflow_csv.splitlines()) - 1)
            safe_db_name = re.sub(r'[\\/:*?"<>|]+', "_", (node.title or "database")).strip() or "database"
            csv_filename = f"{safe_db_name}_webui_import_remaining_{remaining_rows}rows.csv"
            csv_bytes = new_overflow_csv.encode("utf-8")
            os.makedirs("reports", exist_ok=True)
            local_csv_path = os.path.join("reports", csv_filename)
            with open(local_csv_path, "wb") as lf:
                lf.write(csv_bytes)
            target_att_page_id = wrapper_page_id or parent_id or agg_page_id
            attached_ok = False
            if target_att_page_id:
                try:
                    att_res = self.client.upload_attachment(
                        target_att_page_id,
                        csv_filename,
                        csv_bytes,
                        mime_type="text/csv",
                    )
                    attached_ok = bool(att_res)
                except Exception as att_err:
                    logger.warning(f"Failed to attach 413-recovered CSV [{csv_filename}] to page {target_att_page_id}: {att_err}")
            if attached_ok and target_att_page_id:
                self._cleanup_old_db_overflow_csv_attachments(
                    str(target_att_page_id),
                    [node.title],
                    keep_filename=csv_filename,
                )
                with self._lock:
                    existing_notices = self._pending_db_csv_notices.get(str(target_att_page_id), [])
                    existing_notices = [n for n in existing_notices if n.get("db_title") != node.title]
                    existing_notices.append({
                        "db_title": node.title,
                        "db_titles": [node.title],
                        "filename": csv_filename,
                        "rows": total_data_rows,
                        "created_rows": new_created_rows,
                        "remaining_rows": remaining_rows,
                        "max_cells": 0,
                    })
                    self._pending_db_csv_notices[str(target_att_page_id)] = existing_notices

        if wrapper_page_id and wrapper_title and new_db_url != orig_db_url:
            wrapper_parts: List[str] = []
            if db_desc:
                wrapper_parts.append("<p>" + "<br/>".join(html.escape(ln) for ln in db_desc.splitlines()) + "</p>")
            wrapper_parts.append(self.converter.generate_database_view_embed(new_db_url))
            latest_w = self.client.get_page_by_id(wrapper_page_id, expand="version")
            cur_w_ver = latest_w.get("version", {}).get("number", 1) if latest_w else 1
            self.client.update_page(
                page_id=wrapper_page_id,
                space_key=self.space_key,
                title=wrapper_title,
                body="".join(wrapper_parts),
                current_version=cur_w_ver,
                parent_id=parent_id,
            )

        with self._lock:
            if confluence_page_id and cur_db_id and str(confluence_page_id) != str(cur_db_id):
                self._recreated_db_id_map[str(confluence_page_id)] = (str(cur_db_id), str(new_db_url))
                norm_db_nid = normalize_notion_id(node.id)
                if norm_db_nid:
                    self._recreated_db_notion_ids.add(norm_db_nid)
            entry = self.migration_map.get(node.id)
            if entry:
                entry["confluence_id"] = cur_db_id
                entry["url"] = new_db_url
                if not is_aggregated_mode and not skip_row_pages:
                    # individualモードの子ページは新DB配下への再配置・再解決対象にする
                    pending_ids = list(entry.get("pending_row_views") or [])
                    for child in (node.children or []):
                        if child.id in self.migration_map and child.id not in pending_ids:
                            pending_ids.append(child.id)
                    entry["pending_row_views"] = pending_ids
            if individual_children:
                for c in individual_children:
                    c.parent_db_url = new_db_url
                    c.entry_id = None
                self._reparent_pending_children_concurrently(individual_children, new_db_url, cur_db_id)
            if orig_db_url and new_db_url != orig_db_url:
                for mid, minfo in list(self.migration_map.items()):
                    if mid != node.id and minfo.get("url") == orig_db_url:
                        minfo["url"] = new_db_url
                        if minfo.get("confluence_id") == confluence_page_id:
                            minfo["confluence_id"] = cur_db_id
            if self.checkpoint and entry:
                self.checkpoint.record_pass1(
                    node_id=node.id,
                    confluence_id=cur_db_id,
                    title=entry.get("title") or node.title,
                    url=new_db_url,
                    node_type=entry.get("node_type") or "database",
                    views=entry.get("views") or {},
                    views_info=entry.get("views_info") or [],
                    pending_row_views=entry.get("pending_row_views") or [],
                )

        if self.telemetry:
            status_note = "resolved" if err_status != 413 else "still returning HTTP 413 after max shrink retries"
            self.telemetry.record_warning(
                f"[Step 2] Database [{node.title}] (Notion ID: {node.id}) exceeded 1MB (HTTP 413 on /views); "
                f"deleted old DB ({confluence_page_id}) and recreated with {new_created_rows}/{total_data_rows} rows "
                f"(New ID: {cur_db_id}, URL: {new_db_url}, status: {status_note})."
            )
        return cur_db_id, latest_views

    def _provision_database_views_for_node(
        self,
        node: PageNode,
        confluence_page_id: str,
        overflow_extra_views: List[Dict[str, Any]],
        single_props: List[str],
        multi_props: List[str],
        recreate_ctx: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, Dict[str, str], List[Dict[str, Any]]]:
        """DBの追加ビュー作成と最新ビュー一覧(view_id_map, views_info_list)の取得を行う。"""
        view_id_map: Dict[str, str] = {}
        views_info_list: List[Dict[str, Any]] = []
        batch_ctx = None
        try:
            if getattr(self.client, "_database_put_unsupported", False) is True:
                logger.info(
                    f"Skipping post-create view provisioning/refresh for [{node.title}] "
                    f"(PUT /api/v2/databases/{{id}} unsupported on current token; using views created at POST time)."
                )
                return confluence_page_id, view_id_map, views_info_list
            if self.dashboard:
                self.dashboard.set_worker_busy(f"{node.title} (ビュー確認)", node_type="db_view")
            existing_views = self.client.get_database_views(confluence_page_id)
            err_status = self._get_client_views_error_status(confluence_page_id)
            if err_status == 413 and recreate_ctx:
                confluence_page_id, existing_views = self._recreate_database_on_413(
                    node=node,
                    confluence_page_id=confluence_page_id,
                    recreate_ctx=recreate_ctx,
                )
                err_after = self._get_client_views_error_status(confluence_page_id)
                if err_after == 413:
                    return confluence_page_id, view_id_map, views_info_list
            existing_board_names = {v.get("name") for v in existing_views if v.get("type") == "board"}
            has_gallery_view = any(v.get("type") == "gallery" or "ギャラリー" in v.get("name", "") for v in existing_views)
            views_modified = False

            batch_ctx = (
                self.client.batch_view_context(confluence_page_id, existing_views)
                if callable(getattr(self.client, "batch_view_context", None))
                else None
            )
            if batch_ctx is not None:
                batch_ctx.__enter__()

            if overflow_extra_views:
                existing_view_names = {(v.get("name") or "").strip() for v in existing_views if v.get("name")}
                for ov in overflow_extra_views:
                    ov_name = str(ov.get("name") or "").strip()
                    if not ov_name or ov_name in existing_view_names:
                        continue
                    ov_layout = str(ov.get("layout") or "table").strip().lower()
                    if ov_layout not in ("table", "gallery", "card"):
                        ov_layout = "table"
                    ov_hidden = ov.get("hidden_fields") if isinstance(ov.get("hidden_fields"), list) else None
                    if self.dashboard:
                        self.dashboard.set_worker_busy(f"{node.title}: {ov_name}", node_type="db_view")
                    self.client.create_database_view(
                        confluence_page_id,
                        view_name=ov_name,
                        layout=ov_layout,
                        hidden_fields=ov_hidden,
                        return_pending_on_put_ok=True,
                    )
                    existing_view_names.add(ov_name)
                    views_modified = True
                    if ov_layout == "gallery" or "ギャラリー" in ov_name:
                        has_gallery_view = True

            confirmed_views = node.properties.get("confirmed_views")
            if confirmed_views:
                logger.info(f"Applying {len(confirmed_views)} confirmed views from worksheet for [{node.title}]")
                for cv in confirmed_views:
                    v_name = cv.get("name") or "Custom View"
                    v_layout = cv.get("layout", "table")
                    v_group = cv.get("group_by")
                    if v_layout == "board" and v_group:
                        if v_name not in existing_board_names:
                            b_csv = f"<metadata>\nadd_view,{v_name},board,{v_group}\n</metadata>\n<data>\noperation_type,entry_index\n</data>"
                            if isinstance(self.client, ConfluenceClient):
                                r_put, _ = self.client.put_database_csv_metadata(confluence_page_id, b_csv, timeout=60)
                                if r_put is not None:
                                    views_modified = True
                                    logger.info(f"Created confirmed board view [{v_name}] on database [{node.title}]")
                            else:
                                url_get = f"{self.client._db_put_base_url}/api/v2/databases/{confluence_page_id}"
                                r_get = _request_db_v2_with_retry("GET", url_get, auth=self.client._db_put_auth, timeout=30)
                                if r_get.ok:
                                    cur_v = r_get.json().get("version", {}).get("number", 1)
                                    _request_db_v2_with_retry(
                                        "PUT",
                                        url_get,
                                        auth=self.client._db_put_auth,
                                        json={"id": str(confluence_page_id), "version": {"number": cur_v + 1}, "body": {"representation": "csv", "value": b_csv}},
                                        timeout=60,
                                    )
                                    views_modified = True
                                    logger.info(f"Created confirmed board view [{v_name}] on database [{node.title}]")
                    elif v_layout == "gallery":
                        if not has_gallery_view:
                            self.client.create_database_view(confluence_page_id, view_name=v_name, layout="gallery")
                            views_modified = True
            elif node.properties.get("views_config"):
                self._apply_api_views_config(
                    confluence_page_id=confluence_page_id,
                    node=node,
                    views_config=node.properties["views_config"],
                    existing_views=existing_views,
                    single_props=single_props,
                    multi_props=multi_props,
                )
                views_modified = True
            else:
                norm_db_id = node.id.replace("-", "").lower()
                db_req = getattr(self, "_db_view_requirements", {}).get(norm_db_id, {})
                STATUS_FIELD_NAMES = ("ステータス", "Status", "進捗", "状態", "優先度", "Priority")
                primary_status_field = next((f for f in single_props if f in STATUS_FIELD_NAMES), None)
                primary_status_vals = (
                    self._extract_db_field_values(node, primary_status_field)
                    if primary_status_field
                    else []
                )
                is_smart_status = 2 <= len(primary_status_vals) <= 7

                board_fields_to_create: List[str] = []
                for bf in sorted(db_req.get("board_fields", set())):
                    if bf in single_props and bf not in board_fields_to_create:
                        board_fields_to_create.append(bf)
                if db_req.get("needs_board") and not board_fields_to_create:
                    fallback_bf = primary_status_field or (single_props[0] if single_props else None)
                    if fallback_bf:
                        board_fields_to_create.append(fallback_bf)
                if is_smart_status and primary_status_field and primary_status_field not in board_fields_to_create:
                    board_fields_to_create.append(primary_status_field)

                for s_field in board_fields_to_create:
                    board_view_name = f"{s_field}別ボード"
                    if board_view_name in existing_board_names:
                        logger.info(f"Board view [{board_view_name}] already exists on database [{node.title}], reusing it.")
                        continue
                    if self.dashboard:
                        self.dashboard.set_worker_busy(f"{node.title}: {board_view_name}", node_type="db_view")

                    b_csv = f"<metadata>\nadd_view,{board_view_name},board,{s_field}\n</metadata>\n<data>\noperation_type,entry_index\n</data>"
                    if isinstance(self.client, ConfluenceClient):
                        r_put, _ = self.client.put_database_csv_metadata(confluence_page_id, b_csv, timeout=60)
                        if r_put is not None:
                            views_modified = True
                            logger.info(f"Created board view [{board_view_name}] on database [{node.title}]")
                    else:
                        url_get = f"{self.client._db_put_base_url}/api/v2/databases/{confluence_page_id}"
                        r_get = _request_db_v2_with_retry("GET", url_get, auth=self.client._db_put_auth, timeout=30)
                        if r_get.ok:
                            cur_v = r_get.json().get("version", {}).get("number", 1)
                            _request_db_v2_with_retry(
                                "PUT",
                                url_get,
                                auth=self.client._db_put_auth,
                                json={"id": str(confluence_page_id), "version": {"number": cur_v + 1}, "body": {"representation": "csv", "value": b_csv}},
                                timeout=60,
                            )
                            views_modified = True
                            logger.info(f"Created board view [{board_view_name}] on database [{node.title}]")

                if db_req.get("needs_gallery"):
                    if not has_gallery_view:
                        if self.dashboard:
                            self.dashboard.set_worker_busy(f"{node.title}: ギャラリー", node_type="db_view")
                        self.client.create_database_view(confluence_page_id, view_name="ギャラリービュー", layout="gallery")
                        views_modified = True
                    else:
                        logger.info(f"Gallery view already exists on database [{node.title}], reusing it.")

                filter_views_to_create: Dict[str, Set[str]] = {}
                for gb_field in sorted(db_req.get("group_by_fields", set())):
                    vals = self._extract_db_field_values(node, gb_field)
                    if vals:
                        filter_views_to_create.setdefault(gb_field, set()).update(vals)

                requested_contexts = db_req.get("requested_contexts", set())
                if requested_contexts:
                    all_candidate_props = list(dict.fromkeys(single_props + multi_props))
                    for prop_name in all_candidate_props:
                        vals = self._extract_db_field_values(node, prop_name)
                        for v in vals:
                            if any((v == ctx or (len(v) >= 2 and v in ctx)) for ctx in requested_contexts):
                                filter_views_to_create.setdefault(prop_name, set()).add(v)

                if is_smart_status and primary_status_field:
                    filter_views_to_create.setdefault(primary_status_field, set()).update(primary_status_vals)

                for f_field, f_vals_set in filter_views_to_create.items():
                    if f_vals_set:
                        sorted_vals = sorted(list(f_vals_set))
                        logger.info(f"Setting up filtered views for [{node.title}] on field [{f_field}]: {sorted_vals}")
                        if self.dashboard:
                            self.dashboard.set_worker_busy(f"{node.title}: {f_field}別", node_type="db_view")
                        if f_field in multi_props:
                            self.client.setup_grouped_database_views(confluence_page_id, f_field, sorted_vals, operator="contains")
                        else:
                            self.client.setup_grouped_database_views(confluence_page_id, f_field, sorted_vals)
                        views_modified = True

            latest_views = self.client.get_database_views(confluence_page_id) if views_modified else existing_views
            views_info_list = [
                {"id": v["id"], "name": v.get("name", ""), "type": v.get("type", "")}
                for v in latest_views
            ]

            for v in latest_views:
                v_name = v.get("name", "")
                v_id = v.get("id", "")
                v_type = v.get("type", "")
                if v_name not in view_id_map:
                    view_id_map[v_name] = v_id
                else:
                    if "ボード" in v_name and v_type == "board":
                        view_id_map[v_name] = v_id
                    elif "ギャラリー" in v_name and v_type == "gallery":
                        view_id_map[v_name] = v_id

            for v in latest_views:
                if v.get("type") == "board":
                    view_id_map[v.get("name", "")] = v.get("id")
                elif v.get("type") == "gallery":
                    view_id_map[v.get("name", "")] = v.get("id")
        except Exception as e:
            warn_msg = f"DB [{node.title}] ({confluence_page_id}) の追加ビュー作成中にエラーが発生しました: {e}"
            logger.warning(f"Error provisioning additional database views for [{node.title}]: {e}")
            if self.telemetry and hasattr(self.telemetry, "record_warning"):
                self.telemetry.record_warning(warn_msg)
        finally:
            if batch_ctx is not None:
                try:
                    batch_ctx.__exit__(None, None, None)
                except Exception:
                    pass
        return confluence_page_id, view_id_map, views_info_list

    def _flush_pending_database_views(self) -> Set[str]:
        """Pass 1 で遅延登録した全DBのビュー作成・取得を並行実行し、migration_map と checkpoint を更新する。"""
        with self._lock:
            tasks = list(self._pending_db_view_tasks)
            self._pending_db_view_tasks = []
        if not tasks:
            return set()

        resolved_ids: Set[str] = set()
        total_tasks = len(tasks)
        done_cnt = 0
        workers = min(self.page_workers, total_tasks)
        logger.info(
            f"Pass 1 -> Pass 2: Provisioning/resolving database views for {total_tasks} database(s) "
            f"using {workers} worker(s)..."
        )
        if self.dashboard:
            self.dashboard.set_main_task(f"Pass 2準備: データベースビュー一括取得・作成中 (0/{total_tasks} 件)")

        def _run_task(task: Dict[str, Any]) -> None:
            nonlocal done_cnt
            node = task["node"]
            conf_id = task["confluence_id"]
            try:
                final_conf_id, view_id_map, views_info_list = self._provision_database_views_for_node(
                    node=node,
                    confluence_page_id=conf_id,
                    overflow_extra_views=task["overflow_extra_views"],
                    single_props=task["single_props"],
                    multi_props=task["multi_props"],
                    recreate_ctx=task.get("recreate_ctx"),
                )
                with self._lock:
                    entry = self.migration_map.get(node.id)
                    if entry:
                        entry["views"] = view_id_map
                        entry["views_info"] = views_info_list
                    if self.checkpoint and entry:
                        self.checkpoint.record_pass1(
                            node_id=node.id,
                            confluence_id=final_conf_id,
                            title=entry.get("title") or node.title,
                            url=entry.get("url") or "",
                            node_type=entry.get("node_type") or "database",
                            views=view_id_map,
                            views_info=views_info_list,
                            pending_row_views=entry.get("pending_row_views") or [],
                        )
                    resolved_ids.add(node.id)
                    done_cnt += 1
                    cur_done = done_cnt
                if self.dashboard:
                    self.dashboard.set_main_task(
                        f"Pass 2準備: データベースビュー一括取得・作成中 ({cur_done}/{total_tasks} 件)"
                    )
            finally:
                if self.dashboard:
                    self.dashboard.set_worker_idle()

        if workers > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
                futs = [executor.submit(_run_task, t) for t in tasks]
                for fut in concurrent.futures.as_completed(futs):
                    fut.result()
        else:
            for t in tasks:
                _run_task(t)
        return resolved_ids

    def _update_aggregated_detail_page_pass2(self, db_node: PageNode):
        """Pass 2: 集約方式のDB詳細まとめページ（単一DB互換ラッパー）に解決済みリンクと?entryId=戻りリンクを反映する。"""
        self._update_aggregated_detail_pages_pass2([db_node])

    def _update_aggregated_detail_pages_pass2(self, db_nodes: List[PageNode]):
        """Pass 2: 複数の集約方式DBの詳細まとめページ群を横断して並行更新する。"""
        if not db_nodes:
            return

        # (db_node, db_conf_id, db_web_url, p_node_id, p_conf_id, p_title, chunk_rows)
        all_tasks: List[Tuple[PageNode, str, str, str, str, str, List[PageNode]]] = []
        dbs_needing_entry_lookup: List[Tuple[PageNode, str, List[PageNode]]] = []
        distinct_db_ids: Set[str] = set()

        for db_node in db_nodes:
            with self._lock:
                db_info = self.migration_map.get(db_node.id)
            if not db_info:
                continue

            db_conf_id = str(db_info["confluence_id"])
            is_page_backed_db = str(db_info.get("node_type") or "") == "page"
            db_web_url = (
                str(db_info.get("url") or f"{self._web_base_url()}/spaces/{self.space_key}/pages/{db_conf_id}")
                if is_page_backed_db
                else f"{self._web_base_url()}/spaces/{self.space_key}/database/{db_conf_id}"
            )
            body_children = [
                c for c in (db_node.children or [])
                if not self.is_empty_database_row(c) and (
                    database_row_has_substantive_body(c) or bool(getattr(c, "_aggregated_subpages", None))
                )
            ]
            if not body_children:
                continue

            pages_meta = (
                getattr(db_node, "_aggregated_detail_pages", None)
                or db_info.get("aggregated_detail_pages")
            )
            if not pages_meta:
                agg_id = db_info.get("aggregated_detail_page_id") or getattr(db_node, "_aggregated_detail_page_id", None)
                if not agg_id:
                    continue
                agg_title = db_info.get("aggregated_detail_page_title") or getattr(
                    db_node, "_aggregated_detail_page_title", f"{db_node.title} - 詳細ページ一覧"
                )
                pages_meta = [{
                    "node_id": f"{db_node.id}__details",
                    "confluence_id": str(agg_id),
                    "title": agg_title,
                    "row_ids": [c.id for c in body_children],
                }]

            row_by_id = {c.id: c for c in body_children}
            db_pending: List[Tuple[PageNode, str, str, str, str, str, List[PageNode]]] = []
            for pm in pages_meta:
                p_node_id = str(pm["node_id"])
                p_conf_id = str(pm["confluence_id"])
                p_title = str(pm.get("title") or f"{db_node.title} - 詳細ページ一覧")
                if self.checkpoint and self.checkpoint.is_pass2_done(p_node_id):
                    if self.dashboard:
                        self.dashboard.record_pass2_skip(p_title)
                    continue
                r_ids = pm.get("row_ids") or []
                chunk_rows = [row_by_id[rid] for rid in r_ids if rid in row_by_id] if r_ids else body_children
                if chunk_rows:
                    db_pending.append((db_node, db_conf_id, db_web_url, p_node_id, p_conf_id, p_title, chunk_rows))

            if not db_pending:
                continue

            distinct_db_ids.add(db_conf_id)
            all_tasks.extend(db_pending)
            if not is_page_backed_db and any(not getattr(c, "entry_id", None) for c in body_children):
                dbs_needing_entry_lookup.append((db_node, db_conf_id, body_children))

        if not all_tasks:
            return

        # entry_id が未解決のDBがあれば Pass 2 時点で再取得を試みる（DB単位で並行取得）
        def _resolve_db_entries(item: Tuple[PageNode, str, List[PageNode]]) -> None:
            if self.cancel_manager:
                self.cancel_manager.check_cancelled()
            d_node, d_conf_id, b_children = item
            try:
                entries = self.client.get_database_entries(
                    d_conf_id,
                    expected_count=len(d_node.children or []),
                    timeout_sec=10,
                )
                text_to_entry = self._build_text_key_to_entry_map(entries)
                for c in b_children:
                    if not getattr(c, "entry_id", None):
                        eid = text_to_entry.get((c.title or "").strip())
                        if eid:
                            c.entry_id = eid
            except Exception as e:
                logger.debug(f"Pass 2 entryId lookup skipped for aggregated DB [{d_node.title}]: {e}")

        if len(dbs_needing_entry_lookup) > 1 and self.page_workers > 1:
            lookup_workers = min(self.page_workers, len(dbs_needing_entry_lookup))
            with concurrent.futures.ThreadPoolExecutor(max_workers=lookup_workers) as executor:
                futs = [executor.submit(_resolve_db_entries, item) for item in dbs_needing_entry_lookup]
                for fut in concurrent.futures.as_completed(futs):
                    if self.cancel_manager:
                        self.cancel_manager.check_cancelled()
                    fut.result()
        else:
            for item in dbs_needing_entry_lookup:
                _resolve_db_entries(item)

        # レコード数・添付件数の多い集約詳細ページから先行させる
        all_tasks.sort(
            key=lambda t: (
                -sum(_count_row_attachments(c) for c in t[6]),
                -len(t[6]),
            )
        )

        conv_lock = getattr(self, "_converter_lock", None)

        def _update_one(task: Tuple[PageNode, str, str, str, str, str, List[PageNode]]) -> None:
            db_node, db_conf_id, db_web_url, p_node_id, p_conf_id, p_title, chunk_rows = task
            if self.cancel_manager:
                self.cancel_manager.check_cancelled()
            try:
                if self.dashboard:
                    self.dashboard.set_worker_busy(p_title, node_type="page")
                row_entries = [(c, getattr(c, "entry_id", None)) for c in chunk_rows]
                # converter の共有状態（current_node_id 等）をスレッド競合させないためロック下でXHTML生成する
                with (conv_lock if conv_lock is not None else contextlib.nullcontext()):
                    agg_body = self.converter.generate_aggregated_database_details_html(db_node, db_web_url, row_entries)

                latest = self.client.get_page_by_id(p_conf_id, expand="version")
                if latest:
                    current_ver = latest.get("version", {}).get("number", 1)
                    move_skip_warning: Optional[str] = None
                    try:
                        self.client.update_page(
                            page_id=p_conf_id,
                            space_key=self.space_key,
                            title=p_title,
                            body=agg_body,
                            current_version=current_ver,
                            parent_id=db_conf_id,
                        )
                        consume_fn = getattr(self.client, "consume_last_parent_drop_warning", None)
                        if callable(consume_fn):
                            dropped_warn = consume_fn()
                            if isinstance(dropped_warn, str) and dropped_warn:
                                move_skip_warning = (
                                    f"詳細レコード集約ページ [{p_title}] (ID: {p_conf_id}) の親DB (ID: {db_conf_id}) への移動で "
                                    f"HTTP 400 が発生したため、現在位置のまま本文のみ更新しました（レポート記録のみ）: {dropped_warn[:300]}"
                                )
                    except Exception as move_err:
                        err_resp_status = getattr(getattr(move_err, "response", None), "status_code", None)
                        err_text = str(move_err)
                        is_http_400 = (err_resp_status == 400) or bool(
                            re.search(r"(?::\s*400\s*-|\bHTTP\s+400\b|\bstatus[_\s]?code[=:\s]+400\b)", err_text, re.IGNORECASE)
                        )
                        if not is_http_400:
                            raise
                        # サブツリー規模超過等の移動 HTTP 400 は、親変更なしで本文更新のみ再試行してバッチ継続する
                        retry_ver = current_ver
                        try:
                            latest_retry = self.client.get_page_by_id(p_conf_id, expand="version")
                            if isinstance(latest_retry, dict) and (latest_retry.get("version") or {}).get("number") is not None:
                                retry_ver = int(latest_retry["version"]["number"])
                        except Exception:
                            pass
                        self.client.update_page(
                            page_id=p_conf_id,
                            space_key=self.space_key,
                            title=p_title,
                            body=agg_body,
                            current_version=retry_ver,
                            parent_id=None,
                        )
                        move_skip_warning = (
                            f"詳細レコード集約ページ [{p_title}] (ID: {p_conf_id}) の親DB (ID: {db_conf_id}) への移動で "
                            f"HTTP 400 が発生したため、現在位置のまま本文のみ更新しました（レポート記録のみ）: {err_text[:300]}"
                        )

                    if move_skip_warning:
                        logger.warning(f"Pass 2 warning: {move_skip_warning}")
                        if self.telemetry:
                            self.telemetry.record_warning(move_skip_warning)
                        if self.dashboard:
                            self.dashboard.record_warning(f"Aggregated detail move skipped (HTTP 400): {p_title}")
                    else:
                        logger.info(f"Pass 2 updated aggregated detail page [{p_title}] (ID: {p_conf_id}, parent={db_conf_id}, v{current_ver + 1})")
                    if self.checkpoint:
                        self.checkpoint.record_pass2(p_node_id)
                    if self.dashboard:
                        self.dashboard.record_pass2_done(p_title)
                else:
                    raise RuntimeError(f"Aggregated detail page [{p_title}] (ID: {p_conf_id}) not found for Pass 2 update")
            except CheckpointWriteError as ce:
                if self.cancel_manager:
                    self.cancel_manager.trigger_error_halt(f"Checkpoint write error during Pass 2 for [{p_title}]: {ce}")
                raise
            except Exception as e:
                logger.error(f"Pass 2 update error for aggregated detail page {p_title} ({p_conf_id}): {e}")
                with self._lock:
                    self.pass2_errors.append({
                        "node_id": p_node_id,
                        "title": p_title,
                        "confluence_id": p_conf_id,
                        "error": str(e),
                    })
                if self.telemetry:
                    self.telemetry.record_error(e, context=f"Pass 2 aggregated detail [{p_title}] ({p_conf_id})")
                if self.dashboard:
                    self.dashboard.record_error(f"Pass 2 update error: {p_title}")
            finally:
                if self.dashboard:
                    self.dashboard.set_worker_idle()

        workers = min(self.page_workers, len(all_tasks))
        if workers > 1:
            logger.info(
                f"Pass 2: Concurrently updating {len(all_tasks)} aggregated detail page(s) "
                f"across {len(distinct_db_ids)} DB(s) with {workers} workers..."
            )
            if self.dashboard:
                self.dashboard.set_main_task(
                    f"Pass 2: 集約詳細ページ並行更新中 ({len(all_tasks)} ページ / {len(distinct_db_ids)} DB)"
                )
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
                futures = [executor.submit(_update_one, t) for t in all_tasks]
                for future in concurrent.futures.as_completed(futures):
                    future.result()
        else:
            if self.dashboard:
                self.dashboard.set_main_task(
                    f"Pass 2: 集約詳細ページ更新中 ({len(all_tasks)} ページ / {len(distinct_db_ids)} DB)"
                )
            for t in all_tasks:
                _update_one(t)

    def _populate_consolidated_aliases(self, root_node: PageNode) -> None:
        """統合元DBおよび敗者レコードのIDを統合先DB/勝者レコードのmigration_mapへエイリアス登録する。"""
        if not self._resolved_consolidations and not self._consolidated_row_aliases:
            return
        db_by_norm: Dict[str, PageNode] = {}

        def _index(n: PageNode) -> None:
            if n.node_type == "database":
                nid = n.id.replace("-", "").lower()
                if nid:
                    db_by_norm[nid] = n
            for c in n.children:
                _index(c)

        _index(root_node)
        with self._lock:
            # 統合先DBごとに、重複しない元のDB名を集約して共通ビューを作成/再利用する
            target_groups: Dict[str, List[PageNode]] = {}
            for src_nid, tgt_nid in self._resolved_consolidations.items():
                src_db = db_by_norm.get(src_nid)
                if src_db and tgt_nid in db_by_norm:
                    target_groups.setdefault(tgt_nid, []).append(src_db)

            for tgt_nid, src_dbs in target_groups.items():
                tgt_db = db_by_norm[tgt_nid]
                tgt_info = self.migration_map.get(tgt_db.id)
                if not tgt_info:
                    for mid, minfo in list(self.migration_map.items()):
                        if mid.replace("-", "").lower() == tgt_nid:
                            tgt_info = minfo
                            break
                if not tgt_info:
                    continue

                db_conf_id = tgt_info.get("confluence_id")
                views_map = tgt_info.setdefault("views", {})
                unique_view_names = list(
                    dict.fromkeys((s.title or "").strip() for s in src_dbs if (s.title or "").strip())
                )
                for v_name in unique_view_names:
                    existing_vid = next(
                        (vid for vn, vid in views_map.items() if (vn or "").strip() == v_name and vid),
                        None,
                    )
                    if not existing_vid and db_conf_id:
                        dash = getattr(self, "dashboard", None)
                        if dash and threading.current_thread() is threading.main_thread():
                            dash.set_main_task(f"Pass 2: 統合DB共通ビュー作成中 ({tgt_db.title}: {v_name})")
                        try:
                            created_v = self.client.create_database_view(db_conf_id, v_name, layout="table")
                            if created_v and created_v.get("id"):
                                views_map[v_name] = created_v["id"]
                                logger.info(
                                    f"[DB Triage] Created/reused shared view [{v_name}] (ID: {created_v['id']}) "
                                    f"on consolidated DB [{tgt_db.title}]"
                                )
                        except Exception as e:
                            warn_msg = f"[DB Triage] 統合DB [{tgt_db.title}] ({db_conf_id}) の共通ビュー [{v_name}] 作成に失敗しました: {e}"
                            logger.warning(warn_msg)
                            if self.telemetry and hasattr(self.telemetry, "record_warning"):
                                self.telemetry.record_warning(warn_msg)

                for src_db in src_dbs:
                    src_v_name = (src_db.title or "").strip()
                    src_v_id = next(
                        (vid for vn, vid in views_map.items() if (vn or "").strip() == src_v_name and vid),
                        None,
                    )
                    alias_info = dict(tgt_info)
                    alias_info["is_consolidated_alias"] = True
                    alias_info["consolidated_from_id"] = src_db.id
                    alias_info["consolidated_view_name"] = src_v_name
                    if src_v_id:
                        alias_info["consolidated_view_id"] = src_v_id
                    self.migration_map[src_db.id] = alias_info

            for losing_id, winning_id in self._consolidated_row_aliases.items():
                if winning_id in self.migration_map and losing_id not in self.migration_map:
                    self.migration_map[losing_id] = dict(self.migration_map[winning_id])

    def _resolve_and_update_page_links(self, root_node: PageNode):
        """パス2: 全データベースおよびページの作成完了後、相互リンクおよび埋め込みDBビューを完全に解決して更新する（並行実行）。"""
        all_nodes: List[PageNode] = []
        aggregated_dbs: List[PageNode] = []
        seen_conf_ids: Set[str] = set()

        def _append_unique_node(n: PageNode) -> None:
            info = self.migration_map.get(n.id)
            cid = str(info.get("confluence_id")) if info and info.get("confluence_id") else ""
            if cid:
                if cid in seen_conf_ids:
                    return
                seen_conf_ids.add(cid)
            all_nodes.append(n)

        def _collect(n: PageNode):
            if getattr(n, "_is_virtual_container", False):
                for c in n.children:
                    _collect(c)
                return
            if (self.only_unmigrated or self.skip_notion_ids) and normalize_notion_id(n.id) in self._skipped_existing_ids:
                for c in n.children:
                    _collect(c)
                return
            if n.node_type == "database_row" and self.is_empty_database_row(n):
                return
            if n.node_type == "database" and self._get_db_migration_mode(n) in ("skip", "consolidate"):
                return
            _append_unique_node(n)
            if n.node_type == "database":
                if (
                    getattr(n, "_skipped_row_child_pages", False)
                    or analyze_database_child_page_stats(n)["skip_child_pages"]
                ):
                    return
                if getattr(n, "_aggregated_mode", False) or self._is_aggregated_db(n):
                    aggregated_dbs.append(n)
                    # 1ページ集約方式: 行個別のupdateは行わず、レコード配下の集約対象外ネスト子ページ/DBのみ収集
                    for c in n.children:
                        agg_sub_obj_ids = {id(x) for x in (getattr(c, "_aggregated_subpages", None) or [])}
                        for sub in (getattr(c, "children", None) or []):
                            if id(sub) in agg_sub_obj_ids:
                                continue
                            _collect(sub)
                    return
            agg_sub_obj_ids = {id(x) for x in (getattr(n, "_aggregated_subpages", None) or [])}
            for c in n.children:
                if id(c) in agg_sub_obj_ids:
                    continue
                _collect(c)
        _collect(root_node)

        workers = min(self.page_workers, len(all_nodes))
        actually_updated_cids: Set[str] = set()
        if workers > 1:
            logger.info(f"Pass 2: Concurrently resolving links for {len(all_nodes)} nodes with {workers} worker threads...")
            if self.dashboard:
                self.dashboard.set_main_task(f"Pass 2: リンク・ビュー並行更新中 (ワーカー待機中: {len(all_nodes)} 件)")
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
                fut_to_node = {executor.submit(self._resolve_and_update_single_node, n): n for n in all_nodes}
                for future in concurrent.futures.as_completed(fut_to_node):
                    did_upd = bool(future.result())
                    if did_upd:
                        n_done = fut_to_node[future]
                        info_done = self.migration_map.get(n_done.id)
                        if info_done and info_done.get("confluence_id"):
                            actually_updated_cids.add(str(info_done["confluence_id"]))
        else:
            if self.dashboard:
                self.dashboard.set_main_task(f"Pass 2: リンク・ビュー更新中 ({len(all_nodes)} 件)")
            for n in all_nodes:
                if bool(self._resolve_and_update_single_node(n)):
                    info_done = self.migration_map.get(n.id)
                    if info_done and info_done.get("confluence_id"):
                        actually_updated_cids.add(str(info_done["confluence_id"]))

        if aggregated_dbs:
            self._update_aggregated_detail_pages_pass2(aggregated_dbs)

        self._update_row_subpage_agg_pages_pass2()

        if self._recreated_db_id_map:
            self._refresh_recreated_db_references_on_skipped_pages(
                updated_in_pass2_cids=actually_updated_cids,
                root_node=root_node,
            )

    def _refresh_recreated_db_references_on_skipped_pages(
        self,
        updated_in_pass2_cids: Optional[Set[str]] = None,
        root_node: Optional[PageNode] = None,
        progress_callback: Optional[Callable[[str], None]] = None,
    ) -> int:
        """差分移行等で再作成された DB/ページの旧 ID を、未変更（スキップ済み）ページ本文内の参照リンクからも新 ID へ一括張り替えする。"""
        with self._lock:
            recreated_items = list(self._recreated_db_id_map.items())
            recreated_nids = set(self._recreated_db_notion_ids)
        if not recreated_items:
            return 0
        if not hasattr(self.client, "get_page_by_id") or not hasattr(self.client, "update_page"):
            return 0

        def _emit(msg: str) -> None:
            logger.info(msg)
            if progress_callback is not None:
                try:
                    progress_callback(msg)
                except Exception:
                    pass

        active_items: List[Tuple[str, str, str]] = [
            (str(old_id).strip(), str(new_id).strip(), str(new_url or "").strip())
            for old_id, (new_id, new_url) in recreated_items
            if old_id and new_id and str(old_id).strip() != str(new_id).strip()
        ]
        if not active_items:
            return 0

        digit_map: Dict[str, Tuple[str, str]] = {}
        non_digit_items: List[Tuple[str, str, str]] = []
        for old_id, new_id, new_url in active_items:
            if old_id.isdigit():
                digit_map[old_id] = (new_id, new_url)
            else:
                non_digit_items.append((old_id, new_id, new_url))
        non_digit_items.sort(key=lambda x: -len(x[0]))
        digit_ref_re = re.compile(r"(/(?:database|pages)/)?(?<!\d)(\d+)(?!\d)") if digit_map else None

        skip_cids = {str(c).strip() for c in (updated_in_pass2_cids or ()) if str(c).strip()}
        project_spaces: List[str] = []
        if self.space_key:
            project_spaces.append(self.space_key)
        for minfo in (getattr(self, "external_migration_map", None) or {}).values():
            if isinstance(minfo, dict):
                sk = str(minfo.get("space_key") or "").strip()
                if sk and sk not in project_spaces:
                    project_spaces.append(sk)

        # ツリー上の blocks 参照とレジストリ情報から、CQL 検索漏れになりやすい URL/埋め込み参照ページを補完
        tree_ref_cids: Set[str] = set()
        if root_node is not None and recreated_nids:
            def _scan_tree_refs(n: PageNode) -> None:
                if n is None:
                    return
                if getattr(n, "node_type", None) in ("page", "database_row") and getattr(n, "blocks", None):
                    refs = self._extract_referenced_node_ids(n.blocks)
                    if refs & recreated_nids:
                        for store in (self.migration_map, getattr(self, "external_migration_map", None) or {}):
                            e = store.get(n.id) or store.get(normalize_notion_id(n.id))
                            if isinstance(e, dict) and e.get("confluence_id"):
                                tree_ref_cids.add(str(e["confluence_id"]))
                for ch in (getattr(n, "children", None) or []):
                    _scan_tree_refs(ch)
            _scan_tree_refs(root_node)

        # 再作成DB自身の wrapper / aggregated_detail_page も確認対象に含める
        meta_ref_cids: Set[str] = set()
        for rnid in recreated_nids:
            for store in (self.migration_map, getattr(self, "external_migration_map", None) or {}):
                e = store.get(rnid)
                if not isinstance(e, dict):
                    continue
                for k_cid in ("wrapper_page_id", "aggregated_detail_page_id"):
                    v_cid = str(e.get(k_cid) or "").strip()
                    if v_cid:
                        meta_ref_cids.add(v_cid)
                for pm in (e.get("aggregated_detail_pages") or []):
                    if isinstance(pm, dict) and pm.get("confluence_id"):
                        meta_ref_cids.add(str(pm["confluence_id"]))

        cand_pids: List[str] = []
        seen_cand: Set[str] = set()

        def _add_cand(raw_id: Any) -> None:
            s_id = str(raw_id or "").strip()
            if s_id and s_id not in seen_cand:
                seen_cand.add(s_id)
                cand_pids.append(s_id)

        for extra_pid in (*sorted(tree_ref_cids), *sorted(meta_ref_cids)):
            _add_cand(extra_pid)

        t_start = time.monotonic()
        _emit(
            f"[RefRefresh] 開始: 対象旧ID={len(active_items)}件, "
            f"事前候補ページ={len(cand_pids)}件 (spaces={project_spaces})"
        )

        # Phase 1: CQL 検索で候補ページIDを収集（本文取得は Phase 2 でページ単位に1回のみ行う）
        if hasattr(self.client, "search_pages_containing_text"):
            last_log_t = t_start
            total_ids = len(active_items)
            for idx, (old_id, _new_id, _new_url) in enumerate(active_items, start=1):
                try:
                    for found_pid in self.client.search_pages_containing_text(
                        self.space_key,
                        old_id,
                        space_keys=project_spaces or None,
                    ) or []:
                        _add_cand(found_pid)
                except Exception as e:
                    logger.warning(f"Failed searching pages referencing recreated DB {old_id}: {e}")
                now_t = time.monotonic()
                if idx == total_ids or idx % 10 == 0 or (now_t - last_log_t) >= 3.0:
                    last_log_t = now_t
                    _emit(
                        f"[RefRefresh] CQL検索進捗: {idx}/{total_ids} | "
                        f"候補ページ={len(cand_pids)}件 | 経過={now_t - t_start:.1f}s"
                    )

        # Phase 2: 候補ページごとに1回だけ get_page_by_id し、該当する全旧IDを単一パスで一括置換
        scan_pids = [pid for pid in cand_pids if pid and pid not in skip_cids]
        total_scan = len(scan_pids)
        updated_count = 0
        last_log_t = time.monotonic()
        for idx, ref_pid in enumerate(scan_pids, start=1):
            try:
                p_obj = self.client.get_page_by_id(ref_pid, expand="space,body.storage,version,title")
                p_body = (((p_obj or {}).get("body") or {}).get("storage") or {}).get("value") or ""
                if p_body:
                    new_body = p_body
                    replaced_pairs: List[str] = []
                    seen_pair: Set[str] = set()

                    if digit_ref_re is not None:
                        def _sub_digit(m: re.Match) -> str:
                            prefix = m.group(1) or ""
                            old_d = m.group(2)
                            tgt = digit_map.get(old_d)
                            if tgt is None:
                                return m.group(0)
                            new_d, new_u = tgt
                            if ref_pid == new_d:
                                return m.group(0)
                            out_prefix = prefix
                            if prefix == "/database/" and "/pages/" in new_u:
                                out_prefix = "/pages/"
                            elif prefix == "/pages/" and "/database/" in new_u:
                                out_prefix = "/database/"
                            pk = f"{old_d}->{new_d}"
                            if pk not in seen_pair:
                                seen_pair.add(pk)
                                replaced_pairs.append(pk)
                            return f"{out_prefix}{new_d}"

                        new_body = digit_ref_re.sub(_sub_digit, new_body)

                    for old_id, new_id, new_url in non_digit_items:
                        if ref_pid == new_id or old_id not in new_body:
                            continue
                        prev_b = new_body
                        if "/pages/" in new_url:
                            new_body = new_body.replace(f"/database/{old_id}", f"/pages/{new_id}")
                        elif "/database/" in new_url:
                            new_body = new_body.replace(f"/pages/{old_id}", f"/database/{new_id}")
                        new_body = new_body.replace(old_id, new_id)
                        if new_body != prev_b:
                            pk = f"{old_id}->{new_id}"
                            if pk not in seen_pair:
                                seen_pair.add(pk)
                                replaced_pairs.append(pk)

                    if new_body != p_body:
                        cur_v = ((p_obj or {}).get("version") or {}).get("number") or 1
                        p_title = str((p_obj or {}).get("title") or "")
                        ref_space_key = str(((p_obj or {}).get("space") or {}).get("key") or self.space_key).strip() or self.space_key
                        self.client.update_page(
                            page_id=ref_pid,
                            space_key=ref_space_key,
                            title=p_title,
                            body=new_body,
                            current_version=cur_v,
                        )
                        updated_count += 1
                        logger.info(
                            f"Updated recreated DB reference(s) [{', '.join(replaced_pairs[:10])}] "
                            f"in existing page [{p_title}] (ID: {ref_pid})"
                        )
            except Exception as e:
                logger.warning(f"Failed to update recreated DB references on page {ref_pid}: {e}")

            now_t = time.monotonic()
            if idx == total_scan or idx % 10 == 0 or (now_t - last_log_t) >= 3.0:
                last_log_t = now_t
                _emit(
                    f"[RefRefresh] ページ確認進捗: {idx}/{total_scan} | "
                    f"更新={updated_count}件 | 経過={now_t - t_start:.1f}s"
                )
        return updated_count

    @staticmethod
    def _build_text_key_to_entry_map(entries: Optional[List[Dict[str, Any]]]) -> Dict[str, str]:
        """Confluence DB エントリ一覧から text キー値(plain) -> entryId マップを構築する。"""
        text_to_entry: Dict[str, str] = {}
        for e in entries or []:
            if not isinstance(e, dict):
                continue
            entry_id = e.get("id")
            if not entry_id:
                continue
            values = e.get("values") or {}
            if not isinstance(values, dict):
                continue
            for fval in values.values():
                if not isinstance(fval, dict) or fval.get("type") != "text":
                    continue
                plain = fval.get("plain")
                if not isinstance(plain, str):
                    plain = fval.get("value") if isinstance(fval.get("value"), str) else ""
                key = plain.strip()
                if key:
                    if key not in text_to_entry:
                        text_to_entry[key] = str(entry_id)
                    if key.startswith("📄 "):
                        stripped = key[2:].strip()
                        if stripped and stripped not in text_to_entry:
                            text_to_entry[stripped] = str(entry_id)
        return text_to_entry

    @staticmethod
    def _build_page_to_entry_map(entries: Optional[List[Dict[str, Any]]]) -> Dict[str, str]:
        """Confluence DB エントリ一覧から pageLink の contentId -> entryId マップを構築する。"""
        page_to_entry_map: Dict[str, str] = {}
        for e in entries or []:
            if not isinstance(e, dict):
                continue
            entry_id = e.get("id")
            if not entry_id:
                continue
            values = e.get("values") or {}
            if not isinstance(values, dict):
                continue
            for fval in values.values():
                if not isinstance(fval, dict) or fval.get("type") != "pageLink":
                    continue
                items = fval.get("value") or []
                if not isinstance(items, list):
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    cid = item.get("contentId")
                    if cid:
                        page_to_entry_map[str(cid)] = entry_id
        return page_to_entry_map

    def _embed_row_views_concurrently(
        self,
        indexed_items: List[Tuple[PageNode, str]],
        db_web_url: str,
        confluence_page_id: str,
    ):
        """インデックスが完了した子ページに対して行ビューを並行または順次埋め込み、親IDを更新する。"""
        def _update_single_child(child_node: PageNode, entry_id: str):
            if self.cancel_manager:
                self.cancel_manager.check_cancelled()
            if self.dashboard:
                self.dashboard.set_worker_busy(child_node.title, node_type="row_view")
            try:
                with self._lock:
                    c_info = self.migration_map.get(child_node.id)
                if not c_info:
                    return
                c_id = c_info["confluence_id"]
                c_latest = self.client.get_page_by_id(c_id, expand="version")
                c_ver = c_latest.get("version", {}).get("number", 1) if c_latest else 1
                c_title = c_info.get("title") or child_node.title
                child_node.parent_db_url = db_web_url
                child_node.entry_id = entry_id
                child_body = self.converter.generate_page_content(
                    child_node,
                    db_url=db_web_url,
                    entry_id=entry_id,
                )
                self.client.update_page(
                    page_id=c_id,
                    space_key=self.space_key,
                    title=c_title,
                    body=child_body,
                    current_version=c_ver,
                    parent_id=confluence_page_id,
                )
                emoji_ok = True
                if child_node.icon:
                    emoji_ok = bool(self.client.set_page_emoji(c_id, child_node.icon))
                with self._lock:
                    self._pass1_body_hashes[child_node.id] = hashlib.sha1(child_body.encode("utf-8")).hexdigest()
                    if emoji_ok:
                        self._pass1_emoji_ok.add(child_node.id)
                logger.info(f"Embedded native database row view into child page [{c_title}] (entry: {entry_id})")
            except Exception as e:
                logger.warning(f"Could not reparent and embed row view for child page {c_id}: {e}")
                if self.telemetry:
                    self.telemetry.record_warning(f"Could not embed row view for {child_node.title} ({c_id}): {e}")
            finally:
                if self.dashboard:
                    self.dashboard.set_worker_idle()

        workers = min(self.page_workers, len(indexed_items))
        if workers > 1:
            logger.info(f"Embedding row views concurrently for {len(indexed_items)} pages using {workers} worker threads...")
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
                futures = [executor.submit(_update_single_child, c, eid) for c, eid in indexed_items]
                for future in concurrent.futures.as_completed(futures):
                    try:
                        future.result()
                    except Exception as e:
                        logger.warning(f"Worker error in embedding row view: {e}")
        else:
            for c, eid in indexed_items:
                _update_single_child(c, eid)

    def _reparent_pending_children_concurrently(
        self,
        pending_children: List[PageNode],
        db_web_url: str,
        confluence_page_id: str,
    ):
        """まだConfluence DBのインデックス待ちである子ページの親IDをDB IDに変更し階層不一致を防ぐ。"""
        def _reparent_single(child_node: PageNode):
            if self.cancel_manager:
                self.cancel_manager.check_cancelled()
            try:
                with self._lock:
                    c_info = self.migration_map.get(child_node.id)
                if not c_info:
                    return
                c_id = c_info["confluence_id"]
                c_latest = self.client.get_page_by_id(c_id, expand="version")
                c_ver = c_latest.get("version", {}).get("number", 1) if c_latest else 1
                c_title = c_info.get("title") or child_node.title
                child_node.parent_db_url = db_web_url
                child_body = self.converter.generate_page_content(
                    child_node,
                    db_url=db_web_url,
                    entry_id=None,
                )
                self.client.update_page(
                    page_id=c_id,
                    space_key=self.space_key,
                    title=c_title,
                    body=child_body,
                    current_version=c_ver,
                    parent_id=confluence_page_id,
                )
                emoji_ok = True
                if child_node.icon:
                    emoji_ok = bool(self.client.set_page_emoji(c_id, child_node.icon))
                with self._lock:
                    self._pass1_body_hashes[child_node.id] = hashlib.sha1(child_body.encode("utf-8")).hexdigest()
                    if emoji_ok:
                        self._pass1_emoji_ok.add(child_node.id)
                logger.info(f"Reparented pending child page [{c_title}] to parent DB [{confluence_page_id}]")
            except Exception as e:
                logger.warning(f"Could not reparent pending child page {child_node.title}: {e}")

        workers = min(self.page_workers, len(pending_children))
        if workers > 1:
            logger.info(f"Reparenting {len(pending_children)} pending child pages to DB [{confluence_page_id}]...")
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
                futures = [executor.submit(_reparent_single, c) for c in pending_children]
                for future in concurrent.futures.as_completed(futures):
                    try:
                        future.result()
                    except Exception as e:
                        logger.warning(f"Worker error in reparenting pending child: {e}")
        else:
            for c in pending_children:
                _reparent_single(c)

    def resolve_pending_database_row_views(self, root_node: PageNode):
        """Pass 2 または --resume 時に、インデックス待ちだったデータベースの子ページ行ビューを並行して非同期解決する。"""
        db_nodes: List[PageNode] = []
        def _collect_dbs(n: PageNode):
            if n.node_type == "database":
                db_nodes.append(n)
            for c in n.children:
                _collect_dbs(c)
        _collect_dbs(root_node)

        if not db_nodes:
            return

        def _resolve_single_db(node: PageNode):
            with self._lock:
                db_info = self.migration_map.get(node.id)
            pending_ids = set()
            if db_info and "pending_row_views" in db_info:
                pending_ids = set(db_info["pending_row_views"])
            elif self.checkpoint:
                pending_ids = set(self.checkpoint.get_pending_row_views(node.id))

            if not pending_ids:
                return

            if self.dashboard:
                self.dashboard.set_main_task(f"Pass 2: DB同期中 [{node.title}] (残り {len(pending_ids)} 件)")
            try:
                db_conf_id = db_info["confluence_id"] if db_info else self.checkpoint.get_node_info(node.id).get("confluence_id")
                expected = len(node.children)
                logger.info(f"[Resume] Checking indexed entries for database [{node.title}] (ID: {db_conf_id}, pending: {len(pending_ids)} pages)...")
                # In resume / Pass 2, allow up to 25 seconds for Confluence background indexing
                entries = self.client.get_database_entries(db_conf_id, expected_count=expected, timeout_sec=25)
                page_to_entry_map = self._build_page_to_entry_map(entries)

                db_web_url = f"{self._web_base_url()}/spaces/{self.space_key}/database/{db_conf_id}"
                resolved_items = []
                resolved_child_ids = []
                for child in node.children:
                    child.parent_db_title = node.title
                    child.parent_db_url = db_web_url
                    if child.id in pending_ids:
                        with self._lock:
                            c_info = self.migration_map.get(child.id) or (self.checkpoint.get_node_info(child.id) if self.checkpoint else None)
                        if c_info:
                            c_cid = str(c_info["confluence_id"])
                            if c_cid in page_to_entry_map:
                                resolved_items.append((child, page_to_entry_map[c_cid]))
                                resolved_child_ids.append(child.id)

                if resolved_items:
                    logger.info(f"[Resume] Resolving {len(resolved_items)} newly indexed row views for [{node.title}]...")
                    self._embed_row_views_concurrently(resolved_items, db_web_url, db_conf_id)
                    if self.checkpoint:
                        try:
                            self.checkpoint.mark_row_views_resolved(node.id, resolved_child_ids)
                        except CheckpointWriteError as ce:
                            if self.cancel_manager:
                                self.cancel_manager.trigger_error_halt(
                                    f"Checkpoint write error resolving row views for [{node.title}]: {ce}"
                                )
                            raise
                    if db_info:
                        db_info["pending_row_views"] = [cid for cid in db_info.get("pending_row_views", []) if cid not in resolved_child_ids]
                    remaining = len(pending_ids) - len(resolved_child_ids)
                    if remaining > 0:
                        logger.info(f"[Resume] Database [{node.title}]: {remaining} child pages are still indexing in background.")
                    else:
                        logger.info(f"[Resume] Database [{node.title}]: All {len(node.children)} row views successfully embedded!")
                else:
                    logger.info(f"[Resume] Database [{node.title}]: No new entries indexed yet ({len(pending_ids)} pages still pending).")
            finally:
                if self.dashboard:
                    self.dashboard.set_worker_idle()

        workers = min(self.page_workers, len(db_nodes))
        if workers > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
                futures = [executor.submit(_resolve_single_db, db) for db in db_nodes]
                for f in concurrent.futures.as_completed(futures):
                    f.result()
        else:
            for db in db_nodes:
                _resolve_single_db(db)

    @staticmethod
    def _extract_attachment_file_id(upload_res: Any) -> Optional[str]:
        """upload_attachment のレスポンス辞書から Atlassian Media Service の fileId (UUID) を抽出する。"""
        if not isinstance(upload_res, dict):
            return None
        ext = upload_res.get("extensions")
        if isinstance(ext, dict) and ext.get("fileId"):
            return str(ext["fileId"])
        results = upload_res.get("results")
        if isinstance(results, list) and results and isinstance(results[0], dict):
            r_ext = results[0].get("extensions")
            if isinstance(r_ext, dict) and r_ext.get("fileId"):
                return str(r_ext["fileId"])
            if results[0].get("id"):
                return str(results[0]["id"])
        if upload_res.get("id"):
            return str(upload_res["id"])
        return None

    def _fetch_notion_api_file_bytes(
        self,
        *,
        block_id: Optional[str] = None,
        page_id_for_cover: Optional[str] = None,
        block_type: str = "",
        fallback_filename: str = "",
    ) -> Tuple[Optional[bytes], str, Optional[str]]:
        """
        Notion API から最新の署名付きファイル URL をオンデマンド取得し、ローカル保管せずメモリ上でバイナリをダウンロードする。
        戻り値: (bytes | None, filename, error_reason | None)
        """
        if not self.notion_token:
            return None, fallback_filename, "NOTION_TOKEN not configured for on-demand attachment fetch"
        target_raw = page_id_for_cover or block_id or ""
        norm = re.sub(r"[^0-9a-fA-F]", "", target_raw)
        if len(norm) != 32:
            return None, fallback_filename, f"invalid Notion UUID ({target_raw})"
        fmt_id = f"{norm[:8]}-{norm[8:12]}-{norm[12:16]}-{norm[16:20]}-{norm[20:]}"
        api_url = (
            f"https://api.notion.com/v1/pages/{fmt_id}"
            if page_id_for_cover
            else f"https://api.notion.com/v1/blocks/{fmt_id}"
        )
        headers = {
            "Authorization": f"Bearer {self.notion_token}",
            "Notion-Version": "2022-06-28",
        }
        max_retries = 3
        meta = None
        last_meta_err = ""
        for attempt in range(max_retries):
            try:
                req_headers = dict(headers)
                if attempt > 0:
                    req_headers["Connection"] = "close"
                meta_resp = requests.get(api_url, headers=req_headers, timeout=30)
                if meta_resp.status_code == 200:
                    meta = meta_resp.json()
                    break
                if meta_resp.status_code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                    retry_after = meta_resp.headers.get("Retry-After") if hasattr(meta_resp, "headers") else None
                    wait_s = (
                        float(retry_after)
                        if isinstance(retry_after, str) and retry_after.replace(".", "", 1).isdigit()
                        else float(2 ** attempt)
                    )
                    logger.warning(
                        f"Retrying Notion API metadata fetch for {fmt_id} (HTTP {meta_resp.status_code}, "
                        f"attempt {attempt + 1}/{max_retries}, wait={wait_s:.1f}s)"
                    )
                    _sleep_cancelable(wait_s, self.cancel_manager)
                    continue
                return None, fallback_filename, f"Notion API metadata fetch failed (HTTP {meta_resp.status_code})"
            except _TRANSIENT_HTTP_ERRORS as exc:
                last_meta_err = f"Notion API metadata error: {exc}"
                if attempt < max_retries - 1:
                    wait_s = float(2 ** attempt)
                    logger.warning(
                        f"Transient error fetching Notion API metadata for {fmt_id} "
                        f"(attempt {attempt + 1}/{max_retries}, wait={wait_s:.1f}s): {exc}"
                    )
                    _sleep_cancelable(wait_s, self.cancel_manager)
                    continue
                return None, fallback_filename, last_meta_err
            except Exception as exc:
                return None, fallback_filename, f"Notion API metadata error: {exc}"
        if meta is None:
            return None, fallback_filename, last_meta_err or "Notion API metadata fetch failed"

        fresh_url = ""
        fresh_name = ""
        if page_id_for_cover:
            cov = meta.get("cover") or {}
            if isinstance(cov, dict) and cov.get("type") == "file":
                fresh_url = str((cov.get("file") or {}).get("url") or "").strip()
        else:
            bt = block_type or str(meta.get("type") or "")
            bobj = meta.get(bt) or {}
            if isinstance(bobj, dict):
                fresh_url = str((bobj.get("file") or {}).get("url") or "").strip()
                fresh_name = str(bobj.get("name") or "").strip()

        if not fresh_url:
            return None, fallback_filename, "fresh signed URL not found in Notion API response"

        filename = fallback_filename
        if fresh_name:
            filename = unicodedata.normalize("NFC", self.converter._sanitize_attachment_filename(fresh_name))
        elif not filename:
            try:
                parsed_path = urllib.parse.unquote(urllib.parse.urlparse(fresh_url).path)
                base_n = os.path.basename(parsed_path)
                if base_n:
                    filename = unicodedata.normalize("NFC", self.converter._sanitize_attachment_filename(base_n))
            except Exception:
                pass
        if not filename:
            filename = f"{block_type or 'file'}_{norm[:8]}"

        dl_retries = 3
        for attempt in range(dl_retries):
            try:
                if attempt > 0:
                    dl_resp = requests.get(fresh_url, headers={"Connection": "close"}, timeout=60)
                else:
                    dl_resp = requests.get(fresh_url, timeout=60)
                if dl_resp.status_code == 200:
                    return dl_resp.content, filename, None
                if dl_resp.status_code in (429, 500, 502, 503, 504) and attempt < dl_retries - 1:
                    retry_after = dl_resp.headers.get("Retry-After") if hasattr(dl_resp, "headers") else None
                    wait_s = (
                        float(retry_after)
                        if isinstance(retry_after, str) and retry_after.replace(".", "", 1).isdigit()
                        else float(2 ** attempt)
                    )
                    logger.warning(
                        f"Retrying attachment download [{filename}] (HTTP {dl_resp.status_code}, "
                        f"attempt {attempt + 1}/{dl_retries}, wait={wait_s:.1f}s)"
                    )
                    _sleep_cancelable(wait_s, self.cancel_manager)
                    continue
                return None, filename, f"attachment download failed (HTTP {dl_resp.status_code})"
            except _TRANSIENT_HTTP_ERRORS as exc:
                if attempt < dl_retries - 1:
                    wait_s = float(2 ** attempt)
                    logger.warning(
                        f"Transient TLS/network error downloading attachment [{filename}] "
                        f"(attempt {attempt + 1}/{dl_retries}, wait={wait_s:.1f}s): {exc}"
                    )
                    _sleep_cancelable(wait_s, self.cancel_manager)
                    continue
                return None, filename, f"attachment download error (after {dl_retries} attempts): {exc}"
            except Exception as exc:
                return None, filename, f"attachment download error: {exc}"

    def _process_cover(self, node: PageNode, page_id: str):
        """ページのカバー画像をConfluenceへ添付アップロードし、ネイティブカバー画像プロパティ（cover-picture-id-published / draft）を設定する。"""
        if self.skip_attachments:
            node._cover_uploaded = False
            node._native_cover_set = False
            return
        if not getattr(node, "cover", None):
            return

        cover_data = node.cover if isinstance(node.cover, dict) else {}
        position = cover_data.get("position", 50)
        f_obj = cover_data.get("file") or {}
        e_obj = cover_data.get("external") or {}
        cover_url = f_obj.get("url") or e_obj.get("url")
        local_bytes = cover_data.get("_local_bytes")

        filename = (
            cover_data.get("_filename")
            or getattr(node, "_cover_filename", None)
            or f"cover_{node.id.replace('-', '')[:8]}.jpg"
        )
        node._cover_filename = filename

        if cover_data.get("_needs_notion_api_attachment") and not isinstance(local_bytes, (bytes, bytearray)):
            raw_bytes, resolved_fn, err_reason = self._fetch_notion_api_file_bytes(
                page_id_for_cover=node.id,
                block_type="cover",
                fallback_filename=filename,
            )
            if raw_bytes is None:
                node._cover_uploaded = False
                self._record_attachment_warning(page_id, resolved_fn or filename, err_reason or "cover API fetch failed")
                return
            local_bytes = raw_bytes
            filename = resolved_fn or filename
            node._cover_filename = filename

        if isinstance(local_bytes, (bytes, bytearray)):
            mime_type = detect_attachment_mime_type(filename)
            try:
                upload_res = self.client.upload_attachment(
                    page_id=page_id,
                    filename=filename,
                    file_bytes=bytes(local_bytes),
                    mime_type=mime_type,
                )
                file_id = self._extract_attachment_file_id(upload_res)
                if file_id:
                    cover_set_ok = self.client.set_page_cover(page_id, file_id, position=position)
                    node._cover_uploaded = True
                    if cover_set_ok:
                        node._native_cover_set = True
                        logger.info(f"Successfully set native cover image from ZIP: {filename} (fileId={file_id}, position={position})")
                    else:
                        node._native_cover_set = False
                        self._record_attachment_warning(page_id, filename, "cover property update failed")
                else:
                    node._cover_uploaded = False
                    self._record_attachment_warning(page_id, filename, self._get_attachment_error_reason(page_id, filename, "cover upload failed"))
            except Exception as e:
                node._cover_uploaded = False
                self._record_attachment_warning(page_id, filename, str(e))
            return

        if cover_data.get("_missing_in_zip") or (
            cover_data.get("type") == "file" and (not cover_url or not str(cover_url).lower().startswith(("http://", "https://")))
        ):
            self._record_attachment_warning(page_id, filename, f"cover image not found in ZIP ({cover_url or filename})")
            node._cover_uploaded = False
            return

        if not cover_url:
            return

        if not _is_safe_external_url(cover_url):
            self._record_attachment_warning(page_id, filename, f"unsafe or non-HTTP cover URL ({cover_url})")
            node._cover_uploaded = False
            return

        logger.info(f"Downloading cover image for page {page_id}: {filename}")
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
        try:
            resp = requests.get(cover_url, headers=headers, timeout=30)
            if resp.status_code == 200:
                content_type = resp.headers.get("Content-Type") or detect_attachment_mime_type(filename)
                upload_res = self.client.upload_attachment(
                    page_id=page_id,
                    filename=filename,
                    file_bytes=resp.content,
                    mime_type=content_type,
                )
                if upload_res is None:
                    node._cover_uploaded = False
                    self._record_attachment_warning(page_id, filename, self._get_attachment_error_reason(page_id, filename, "cover upload failed"))
                else:
                    file_id = self._extract_attachment_file_id(upload_res) or cover_url
                    cover_set_ok = self.client.set_page_cover(page_id, file_id, position=position)
                    node._cover_uploaded = True
                    if cover_set_ok:
                        node._native_cover_set = True
                        logger.info(f"Successfully uploaded and set native cover image: {filename} ({len(resp.content)} bytes, fileId={file_id}, position={position})")
                    else:
                        node._native_cover_set = False
                        self._record_attachment_warning(page_id, filename, "cover property update failed")
            else:
                node._cover_uploaded = False
                self._record_attachment_warning(page_id, filename, f"download failed (HTTP {resp.status_code})")
        except Exception as e:
            node._cover_uploaded = False
            self._record_attachment_warning(page_id, filename, str(e))

    def _disambiguate_row_attachment_filenames(
        self,
        blocks: List[Dict[str, Any]],
        row_idx: int,
        used_filenames: Set[str],
    ):
        """1ページ集約ページ上で複数行が同名ファイル(例: Untitled.png)を持つ場合にファイル名を重複回避する。"""
        for b in (blocks or []):
            if not isinstance(b, dict):
                continue
            b_type = b.get("type")
            if b_type in ("image", "file", "pdf", "video", "audio") or ("_attachment_bytes" in b) or b.get("_attachment_zip_path"):
                base_fn = unicodedata.normalize("NFC", self.converter._get_attachment_filename(b))
                if base_fn and base_fn in used_filenames:
                    candidate = f"r{row_idx}_{base_fn}"
                    suffix = 2
                    while candidate in used_filenames:
                        candidate = f"r{row_idx}_{suffix}_{base_fn}"
                        suffix += 1
                    b["_attachment_filename"] = candidate
            if b.get("children_blocks"):
                self._disambiguate_row_attachment_filenames(b["children_blocks"], row_idx, used_filenames)

    def _collect_old_aggregated_entries_for_db(
        self,
        db_node_id: str,
        ext_db_entry: Optional[Dict[str, Any]],
    ) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
        """レジストリ上の旧DBエントリおよび external_migration_map から旧集約詳細ページ・旧子ページ集約ページの (node_id, confluence_id) 一覧を収集する。"""
        agg_entries: List[Tuple[str, str]] = []
        sub_agg_entries: List[Tuple[str, str]] = []
        seen_agg_cids: Set[str] = set()
        seen_sub_cids: Set[str] = set()
        norm_db_id = normalize_notion_id(db_node_id) or str(db_node_id or "")
        ext_map = getattr(self, "external_migration_map", None) or {}

        def _add_agg(nid: Any, cid: Any) -> None:
            cid_s = str(cid or "").strip()
            nid_s = str(nid or "").strip()
            if cid_s and cid_s not in seen_agg_cids:
                seen_agg_cids.add(cid_s)
                agg_entries.append((nid_s, cid_s))

        def _add_sub(nid: Any, cid: Any) -> None:
            cid_s = str(cid or "").strip()
            nid_s = str(nid or "").strip()
            if cid_s and cid_s not in seen_sub_cids:
                seen_sub_cids.add(cid_s)
                sub_agg_entries.append((nid_s, cid_s))

        old_row_ids: Set[str] = set()
        if isinstance(ext_db_entry, dict):
            first_cid = ext_db_entry.get("aggregated_detail_page_id")
            if first_cid:
                _add_agg(f"{norm_db_id}__details", first_cid)
            for pm in (ext_db_entry.get("aggregated_detail_pages") or []):
                if isinstance(pm, dict):
                    _add_agg(pm.get("node_id") or f"{norm_db_id}__details", pm.get("confluence_id"))
                    for rid in (pm.get("row_ids") or []):
                        rn = normalize_notion_id(rid)
                        if rn:
                            old_row_ids.add(rn)
                        if rid:
                            old_row_ids.add(str(rid))

        if norm_db_id:
            det_prefix = f"{norm_db_id}__details"
            for mid, minfo in list(ext_map.items()):
                if not isinstance(minfo, dict) or not minfo.get("confluence_id"):
                    continue
                m_space = str(minfo.get("space_key") or "").strip()
                if m_space and self.space_key and m_space != self.space_key:
                    continue
                m_norm = normalize_notion_id(mid)
                if m_norm == det_prefix or m_norm.startswith(f"{det_prefix}__"):
                    _add_agg(mid, minfo.get("confluence_id"))

        for rid in old_row_ids:
            for cand_key in (f"{rid}__subpages", f"{normalize_notion_id(rid)}__subpages"):
                e = ext_map.get(cand_key)
                if isinstance(e, dict) and e.get("confluence_id"):
                    m_space = str(e.get("space_key") or "").strip()
                    if not m_space or not self.space_key or m_space == self.space_key:
                        _add_sub(cand_key, e.get("confluence_id"))

        return agg_entries, sub_agg_entries

    def _cleanup_obsolete_aggregated_detail_pages(
        self,
        old_agg_entries: List[Tuple[str, str]],
        old_sub_agg_entries: List[Tuple[str, str]],
        new_agg_ids: Set[str],
        current_db_id: str,
        wrapper_page_id: Optional[str] = None,
        parent_id: Optional[str] = None,
        safe_reparent_id: Optional[str] = None,
        child_target_parent_map: Optional[Dict[str, str]] = None,
    ) -> int:
        """DB再作成時に不要となった旧レコード詳細集約ページおよびその子ページを削除する（スキップ済み・有効な子ページ/ラッパー/子DBは適切な新詳細ページへ退避）。"""
        if not hasattr(self.client, "delete_page"):
            return 0

        obsolete_agg_cids: List[Tuple[str, str]] = []
        obsolete_nids: Set[str] = set()
        for old_nid, old_cid in (old_agg_entries or []):
            if not old_cid or old_cid in new_agg_ids:
                continue
            if old_cid in (current_db_id, wrapper_page_id, parent_id):
                continue
            obsolete_agg_cids.append((old_nid, old_cid))
            if old_nid:
                obsolete_nids.add(old_nid)
                obsolete_nids.add(normalize_notion_id(old_nid))

        # 現在の実行で有効な subpages ページIDを保護対象に収集
        new_sub_agg_cids: Set[str] = set()
        with self._lock:
            for mid, minfo in self.migration_map.items():
                if not isinstance(minfo, dict) or not minfo.get("confluence_id"):
                    continue
                if str(mid).endswith("__subpages"):
                    new_sub_agg_cids.add(str(minfo["confluence_id"]))

        obsolete_sub_cids: List[Tuple[str, str]] = []
        for old_nid, old_cid in (old_sub_agg_entries or []):
            if not old_cid or old_cid in new_sub_agg_cids or old_cid in new_agg_ids:
                continue
            if old_cid in (current_db_id, wrapper_page_id, parent_id):
                continue
            obsolete_sub_cids.append((old_nid, old_cid))
            if old_nid:
                obsolete_nids.add(old_nid)
                obsolete_nids.add(normalize_notion_id(old_nid))

        if not obsolete_agg_cids and not obsolete_sub_cids:
            return 0

        obsolete_cid_set = {cid for _, cid in obsolete_agg_cids} | {cid for _, cid in obsolete_sub_cids}
        protected_ids: Set[str] = set(new_agg_ids) | set(new_sub_agg_cids)
        for p in (current_db_id, wrapper_page_id, parent_id, safe_reparent_id):
            if p:
                protected_ids.add(str(p))

        def _protect_entry_ids(ent: Dict[str, Any]) -> None:
            for k_id in ("confluence_id", "wrapper_page_id"):
                val = str(ent.get(k_id) or "").strip()
                if val and val not in obsolete_cid_set:
                    protected_ids.add(val)

        with self._lock:
            for mid, minfo in self.migration_map.items():
                if not isinstance(minfo, dict) or not minfo.get("confluence_id"):
                    continue
                if mid in obsolete_nids or normalize_notion_id(mid) in obsolete_nids:
                    continue
                _protect_entry_ids(minfo)
            ext_map = getattr(self, "external_migration_map", None) or {}
            skipped_set = set(self._skipped_existing_ids) | set(self.skip_notion_ids)
            for mid, minfo in ext_map.items():
                if not isinstance(minfo, dict) or not minfo.get("confluence_id"):
                    continue
                m_norm = normalize_notion_id(mid)
                if mid in obsolete_nids or m_norm in obsolete_nids:
                    continue
                is_skipped_or_wrapper = (
                    m_norm in skipped_set
                    or (m_norm.endswith("__wrapper") and m_norm[:-9] in skipped_set)
                )
                if is_skipped_or_wrapper:
                    _protect_entry_ids(minfo)

        evac_parent = str(safe_reparent_id or parent_id or "").strip()
        target_map = {str(k): str(v) for k, v in (child_target_parent_map or {}).items() if k and v}
        visited: Set[str] = set()
        actually_deleted_cids: Set[str] = set()
        deleted_count = 0

        def _resolve_dest_parent(child_cid: str) -> str:
            return target_map.get(str(child_cid)) or evac_parent

        def _evacuate_child(child_cid: str) -> bool:
            dest_parent = _resolve_dest_parent(child_cid)
            if not dest_parent or child_cid == dest_parent:
                return True
            if not hasattr(self.client, "get_page_by_id") or not hasattr(self.client, "update_page"):
                return False
            try:
                rp_obj = self.client.get_page_by_id(child_cid, expand="space,body.storage,version,title")
                if not rp_obj:
                    return False
                rp_body = (((rp_obj.get("body") or {}).get("storage") or {}).get("value")) or ""
                rp_ver = (rp_obj.get("version") or {}).get("number") or 1
                rp_title = str(rp_obj.get("title") or "")
                rp_space = str(((rp_obj.get("space") or {}).get("key")) or self.space_key).strip() or self.space_key
                self.client.update_page(
                    page_id=child_cid,
                    space_key=rp_space,
                    title=rp_title,
                    body=rp_body,
                    current_version=rp_ver,
                    parent_id=dest_parent,
                )
                logger.info(f"Evacuated active child page [{rp_title}] (ID: {child_cid}) to parent {dest_parent} before deleting obsolete detail page.")
                return True
            except Exception as e:
                logger.warning(f"Failed to evacuate child page {child_cid} to {dest_parent}: {e}")
                return False

        def _evacuate_child_database(db_cid: str) -> bool:
            dest_parent = _resolve_dest_parent(db_cid)
            if not dest_parent or db_cid == dest_parent:
                return True
            if not hasattr(self.client, "move_page_position"):
                return False
            try:
                moved = bool(self.client.move_page_position(db_cid, "append", dest_parent))
                if moved:
                    logger.info(f"Evacuated child database (ID: {db_cid}) to parent {dest_parent} before deleting obsolete detail page.")
                    return True
                logger.warning(f"Failed to move child database (ID: {db_cid}) to parent {dest_parent}.")
                return False
            except Exception as e:
                logger.warning(f"Error moving child database (ID: {db_cid}) to parent {dest_parent}: {e}")
                return False

        def _delete_subtree(page_cid: str) -> bool:
            nonlocal deleted_count
            if not page_cid or page_cid in visited:
                return True
            visited.add(page_cid)
            has_unmoved_child = False
            if hasattr(self.client, "get_direct_child_pages"):
                try:
                    raw_children = self.client.get_direct_child_pages(page_cid)
                    children = list(raw_children) if isinstance(raw_children, (list, tuple)) else []
                except Exception as e:
                    logger.debug(f"Could not list children of obsolete page {page_cid}: {e}")
                    children = []
                for ch in children:
                    ch_s = str(ch or "").strip()
                    if not ch_s or ch_s in visited:
                        continue
                    if ch_s in protected_ids:
                        if not _evacuate_child(ch_s):
                            has_unmoved_child = True
                    else:
                        if not _delete_subtree(ch_s):
                            has_unmoved_child = True
            if hasattr(self.client, "get_direct_child_databases"):
                try:
                    raw_child_dbs = self.client.get_direct_child_databases(page_cid)
                    child_dbs = list(raw_child_dbs) if isinstance(raw_child_dbs, (list, tuple)) else []
                except Exception as e:
                    logger.debug(f"Could not list child databases of obsolete page {page_cid}: {e}")
                    child_dbs = []
                for db_ch in child_dbs:
                    db_ch_s = str(db_ch or "").strip()
                    if not db_ch_s:
                        continue
                    if not _evacuate_child_database(db_ch_s):
                        has_unmoved_child = True
            if has_unmoved_child:
                logger.warning(
                    f"Skipping deletion of obsolete detail page (ID: {page_cid}) because one or more child pages/databases could not be evacuated."
                )
                return False
            try:
                if self.client.delete_page(page_cid):
                    deleted_count += 1
                    actually_deleted_cids.add(str(page_cid))
                    logger.info(f"Deleted obsolete aggregated detail/child page (ID: {page_cid}).")
                    return True
            except Exception as e:
                logger.warning(f"Failed to delete obsolete page {page_cid}: {e}")
            return False

        # 先に旧子ページ集約、次に旧詳細集約ページ本体を下から順に削除
        for _, sub_cid in obsolete_sub_cids:
            if sub_cid not in protected_ids:
                _delete_subtree(sub_cid)
        for _, agg_cid in obsolete_agg_cids:
            if agg_cid not in protected_ids:
                _delete_subtree(agg_cid)

        # レジストリ・マップ上の古い削除済みキー（子ページ・別名キー含む）を confluence_id 一致で除去
        cleanup_cids = obsolete_cid_set | actually_deleted_cids
        with self._lock:
            reg_nodes = self._registry_data.get("nodes") if isinstance(self._registry_data, dict) else None
            ext_map = getattr(self, "external_migration_map", None)
            for store in (reg_nodes, ext_map, self.migration_map):
                if not isinstance(store, dict):
                    continue
                keys_to_pop = [
                    k for k, v in store.items()
                    if isinstance(v, dict) and str(v.get("confluence_id") or "").strip() in cleanup_cids
                ]
                for k in keys_to_pop:
                    store.pop(k, None)

        return deleted_count

    def _provision_aggregated_detail_pages(
        self,
        db_node: PageNode,
        body_children: List[PageNode],
        parent_id: str,
        overwrite: bool = True,
        child_link_map: Optional[Dict[str, str]] = None,
        is_resume: bool = False,
        depth: int = 0,
    ) -> List[Dict[str, Any]]:
        """集約詳細ページを上限(20〜30件均等)で分割作成し、添付アップロードと行アンカー登録を実行する。
        グローバル優先度スケジューラ稼働時は、詳細ページの枠作成のみを先行して即座に返却し、
        添付アップロードと行内子ページ集約はスケジューラへ委譲してDB作成ワーカーを待たせない。"""
        chunks = split_aggregated_rows_evenly(body_children)
        num_chunks = len(chunks)
        if num_chunks == 0:
            return []

        if num_chunks > 1:
            logger.info(
                f"Splitting aggregated detail pages for [{db_node.title}] (ID: {db_node.id}): "
                f"{len(body_children)} rows -> {num_chunks} pages ({[len(c) for c in chunks]})"
            )

        def _process_chunk(idx_1based: int, chunk: List[PageNode]) -> Optional[Dict[str, Any]]:
            if num_chunks == 1:
                agg_node_id = f"{db_node.id}__details"
                base_title = f"{db_node.title} - 詳細ページ一覧"
            else:
                agg_node_id = f"{db_node.id}__details__{idx_1based}"
                base_title = f"{db_node.title} - 詳細ページ一覧 ({idx_1based}/{num_chunks})"

            cached_agg = self.checkpoint.get_node_info(agg_node_id) if self.checkpoint else None
            already_pass1_done = bool(
                self.checkpoint
                and self.checkpoint.is_pass1_done(agg_node_id)
                and cached_agg
                and cached_agg.get("confluence_id")
            )
            already_shell_created = bool(
                (not already_pass1_done)
                and self.checkpoint
                and self.checkpoint.is_shell_created(agg_node_id)
                and cached_agg
                and cached_agg.get("confluence_id")
            )
            if already_pass1_done:
                agg_page_id = str(cached_agg["confluence_id"])
                agg_page_title = cached_agg.get("title") or base_title
                agg_page_url = cached_agg.get("url") or f"{self._web_base_url()}/spaces/{self.space_key}/pages/{agg_page_id}"
                with self._lock:
                    self._reserved_titles.add(agg_page_title)
                    self._node_to_title[agg_node_id] = agg_page_title
                if self.dashboard:
                    self.dashboard.record_pass1_skip(agg_page_title)
            elif already_shell_created:
                agg_page_id = str(cached_agg["confluence_id"])
                agg_page_title = cached_agg.get("title") or base_title
                agg_page_url = cached_agg.get("url") or f"{self._web_base_url()}/spaces/{self.space_key}/pages/{agg_page_id}"
                norm_agg_nid = normalize_notion_id(agg_node_id) or agg_node_id
                with self._lock:
                    self._reserved_titles.add(agg_page_title)
                    self._node_to_title[agg_node_id] = agg_page_title
                    self._shell_created_claims[norm_agg_nid] = agg_page_id
                logger.info(
                    f"Resuming aggregated detail page from shell_created checkpoint: [{agg_page_title}] (ID: {agg_page_id})"
                )
            elif is_resume:
                if not (cached_agg and cached_agg.get("confluence_id")):
                    return None
                agg_page_id = str(cached_agg["confluence_id"])
                agg_page_title = cached_agg.get("title") or base_title
                agg_page_url = cached_agg.get("url") or f"{self._web_base_url()}/spaces/{self.space_key}/pages/{agg_page_id}"
                with self._lock:
                    self._reserved_titles.add(agg_page_title)
                    self._node_to_title[agg_node_id] = agg_page_title
            else:
                agg_page_title, existing_agg = self._resolve_unique_page_title(
                    base_title=base_title,
                    notion_node_id=agg_node_id,
                    allow_existing_overwrite=overwrite,
                )
                if existing_agg and overwrite:
                    agg_page_id = str(existing_agg["id"])
                    agg_webui = existing_agg.get("_links", {}).get("webui", f"/spaces/{self.space_key}/pages/{agg_page_id}")
                else:
                    agg_res = None
                    for _dup_attempt in range(5):
                        try:
                            with self._get_parent_lock(parent_id):
                                agg_res = self.client.create_page(
                                    space_key=self.space_key,
                                    title=agg_page_title,
                                    body="<p>詳細ページを生成中...</p>",
                                    parent_id=parent_id,
                                )
                            break
                        except Exception as dup_err:
                            err_l = str(dup_err).lower()
                            if (
                                (
                                    "already exists" in err_l
                                    or "duplicate" in err_l
                                    or "same title" in err_l
                                    or "title already" in err_l
                                )
                                and _dup_attempt < 4
                            ):
                                logger.warning(
                                    f"Duplicate title detected while creating aggregated detail page [{agg_page_title}] "
                                    f"for DB [{db_node.title}] (ID: {db_node.id}); re-resolving unique title."
                                )
                                with self._lock:
                                    self._reserved_titles.add(agg_page_title)
                                    self._node_to_title.pop(agg_node_id, None)
                                agg_page_title, existing_agg = self._resolve_unique_page_title(
                                    base_title=base_title,
                                    notion_node_id=agg_node_id,
                                    allow_existing_overwrite=False,
                                )
                                continue
                            raise
                    agg_page_id = str(agg_res["id"])
                    if hasattr(self.client, "mark_page_attachments_empty"):
                        self.client.mark_page_attachments_empty(agg_page_id)
                    agg_webui = agg_res.get("_links", {}).get("webui", f"/spaces/{self.space_key}/pages/{agg_page_id}")
                agg_page_url = f"{self._web_base_url()}{agg_webui}"
                norm_agg_nid = normalize_notion_id(agg_node_id) or agg_node_id
                with self._lock:
                    self._shell_created_claims[norm_agg_nid] = agg_page_id
                if self.checkpoint:
                    self.checkpoint.record_shell_created(
                        node_id=agg_node_id,
                        confluence_id=agg_page_id,
                        title=agg_page_title,
                        url=agg_page_url,
                        node_type="page",
                    )

            def _hydrate_agg_chunk() -> None:
                pass2_already_done = bool(self.checkpoint and self.checkpoint.is_pass2_done(agg_node_id))
                if not already_pass1_done and not pass2_already_done:
                    self._process_aggregated_attachments(chunk, agg_page_id, page_title=agg_page_title)

                for child in chunk:
                    if getattr(child, "_aggregated_subpages", None):
                        row_anchor = make_aggregated_row_anchor_id(child.id, child.title)
                        row_anchor_url = f"{agg_page_url}#{row_anchor}" if row_anchor else agg_page_url
                        self._provision_row_subpage_agg_page(
                            row_node=child,
                            parent_id=agg_page_id,
                            parent_title=agg_page_title,
                            parent_url=row_anchor_url,
                            parent_anchor=row_anchor,
                            overwrite=overwrite,
                            is_resume=is_resume,
                        )

                if not already_pass1_done:
                    if self.checkpoint:
                        self.checkpoint.record_pass1(
                            node_id=agg_node_id,
                            confluence_id=agg_page_id,
                            title=agg_page_title,
                            url=agg_page_url,
                            node_type="page",
                        )
                    if self.dashboard:
                        self.dashboard.record_pass1_done(agg_page_title, node_type="page")

            has_agg_subpages = any(getattr(c, "_aggregated_subpages", None) for c in chunk)
            needs_hydrate = (not already_pass1_done) or has_agg_subpages

            if sched is None:
                if needs_hydrate:
                    _hydrate_agg_chunk()

            return {
                "node_id": agg_node_id,
                "confluence_id": agg_page_id,
                "title": agg_page_title,
                "url": agg_page_url,
                "row_ids": [c.id for c in chunk],
                "_rows": chunk,
                "_already_pass1_done": already_pass1_done,
                **({"_hydrate_fn": _hydrate_agg_chunk} if (sched is not None and needs_hydrate) else {}),
            }

        results_by_idx: Dict[int, Dict[str, Any]] = {}
        sched = self._pass1_scheduler
        if sched is not None:
            for idx, chunk in enumerate(chunks, start=1):
                res = _process_chunk(idx, chunk)
                if res is not None:
                    results_by_idx[idx] = res
        else:
            workers = min(self.page_workers, num_chunks)
            if workers > 1:
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
                    fut_map = {
                        executor.submit(_process_chunk, idx, chunk): idx
                        for idx, chunk in enumerate(chunks, start=1)
                    }
                    for future in concurrent.futures.as_completed(fut_map):
                        idx = fut_map[future]
                        res = future.result()
                        if res is not None:
                            results_by_idx[idx] = res
            else:
                for idx, chunk in enumerate(chunks, start=1):
                    res = _process_chunk(idx, chunk)
                    if res is not None:
                        results_by_idx[idx] = res

        ordered_pages = [results_by_idx[i] for i in sorted(results_by_idx.keys())]
        if not ordered_pages:
            return []

        public_pages_meta: List[Dict[str, Any]] = []
        first_page = ordered_pages[0]
        db_node._aggregated_detail_page_id = first_page["confluence_id"]
        db_node._aggregated_detail_page_title = first_page["title"]
        db_node._aggregated_detail_page_url = first_page["url"]

        deferred_hydrates: List[Tuple[str, Any, int, int]] = []
        with self._lock:
            for pm in ordered_pages:
                chunk_rows = pm.pop("_rows", [])
                already_p1 = bool(pm.pop("_already_pass1_done", False))
                hydrate_fn = pm.pop("_hydrate_fn", None)
                if hydrate_fn is not None:
                    chunk_att = 0 if already_p1 else sum(_count_row_attachments(c) for c in chunk_rows)
                    deferred_hydrates.append((pm["title"], hydrate_fn, max(1, len(chunk_rows)), chunk_att))
                public_pages_meta.append(pm)
                self.migration_map[pm["node_id"]] = {
                    "confluence_id": pm["confluence_id"],
                    "title": pm["title"],
                    "url": pm["url"],
                    "node_type": "page",
                }
                for child in chunk_rows:
                    anchor_id = make_aggregated_row_anchor_id(child.id, child.title)
                    row_anchor_url = f"{pm['url']}#{anchor_id}" if anchor_id else pm["url"]
                    if child_link_map is not None:
                        child_link_map[child.id] = row_anchor_url
                    self.migration_map[child.id] = {
                        "confluence_id": pm["confluence_id"],
                        "title": child.title,
                        "url": row_anchor_url,
                        "node_type": child.node_type,
                        "aggregated_page_title": pm["title"],
                        "aggregated_anchor": anchor_id,
                    }

        db_node._aggregated_detail_pages = public_pages_meta
        deferred_hydrates.sort(key=lambda item: (-item[3], -item[2]))
        if sched is not None:
            for agg_title, h_fn, h_weight, h_att in deferred_hydrates:
                def _make_agg_task(fn=h_fn, title=agg_title):
                    def _task():
                        try:
                            fn()
                        except Exception as exc:
                            if not self._handle_pass1_task_error(
                                exc,
                                node_id=f"{db_node.id}__details",
                                title=title,
                                node_type="page",
                                err_msg=f"Failed to hydrate aggregated detail page [{title}] for DB [{db_node.title}]: {exc}",
                            ):
                                raise
                    return _task

                if not sched.submit(
                    _make_agg_task(),
                    depth=depth + 1,
                    weight=h_weight,
                    label=agg_title,
                    node_type="page",
                    attachment_count=h_att,
                    direct_attachment_count=h_att,
                    peak_attachment_count=h_att,
                    has_shell=True,
                ):
                    break
        else:
            for _, h_fn, _, _ in deferred_hydrates:
                h_fn()
        return public_pages_meta

    def _prepare_row_subpage_aggregation(
        self, row_node: PageNode
    ) -> Tuple[List[PageNode], List[PageNode]]:
        """database_row 直下の子ページを『親へ集約する小規模子ページ』と『独立ページのまま残す子ノード』に分割する。"""
        children = list(getattr(row_node, "children", None) or [])
        if not self.aggregate_row_subpages or not children:
            row_node._aggregated_subpages = []
            return [], children
        aggregatable: List[PageNode] = []
        remaining: List[PageNode] = []
        for sub in children:
            if is_aggregatable_row_subpage(sub, max_blocks=self.row_subpage_max_blocks):
                aggregatable.append(sub)
            else:
                remaining.append(sub)
        row_node._aggregated_subpages = aggregatable
        return aggregatable, remaining

    def _iter_aggregated_subpage_descendants(self, subpages: List[PageNode]) -> List[PageNode]:
        """集約された子ページおよびその配下の小規模子孫ページを前順で列挙する。"""
        collected: List[PageNode] = []

        def _walk(sp: PageNode) -> None:
            collected.append(sp)
            for child in (getattr(sp, "children", None) or []):
                if getattr(child, "node_type", "") == "page":
                    _walk(child)

        for sp in subpages:
            _walk(sp)
        return collected

    def _register_aggregated_subpages_in_map(
        self,
        row_node: PageNode,
        page_id: str,
        page_url: str,
        page_title: str,
    ) -> None:
        """レコードに集約された小規模子ページ群を migration_map にアンカーURL付きで登録する。"""
        subpages = getattr(row_node, "_aggregated_subpages", None) or []
        if not subpages:
            return
        with self._lock:
            for sp in self._iter_aggregated_subpage_descendants(subpages):
                anchor_id = make_aggregated_row_anchor_id(sp.id, sp.title)
                sp_url = f"{page_url}#{anchor_id}" if anchor_id else page_url
                self.migration_map[sp.id] = {
                    "confluence_id": page_id,
                    "title": sp.title,
                    "url": sp_url,
                    "node_type": sp.node_type,
                    "aggregated_page_title": page_title,
                    "aggregated_anchor": anchor_id,
                }

    def _mark_blocks_attachments_skipped(self, blocks: Optional[List[Dict[str, Any]]]) -> None:
        """--skip-attachments 時に添付対象ブロックへスキップ印を付与し、本文生成で <ri:attachment> を出さないようにする。"""
        for b in (blocks or []):
            if not isinstance(b, dict):
                continue
            if b.get("type") in ("image", "pdf", "file", "video", "audio", "equation"):
                b["_skipped_attachment"] = True
                b["_attachment_uploaded"] = False
            if b.get("children_blocks"):
                self._mark_blocks_attachments_skipped(b["children_blocks"])

    def _upload_aggregated_subpages_attachments(
        self,
        row_node: PageNode,
        page_id: str,
        uploaded_filenames: Optional[Set[str]] = None,
        row_idx: Optional[int] = None,
        page_title: Optional[str] = None,
    ) -> None:
        """レコードに集約された小規模子ページ群の添付ファイル・画像を親/集約ページへアップロードする。"""
        subpages = getattr(row_node, "_aggregated_subpages", None) or []
        if not subpages:
            return
        descendants = [sp for sp in self._iter_aggregated_subpage_descendants(subpages) if getattr(sp, "blocks", None)]
        if self.skip_attachments:
            for sp in descendants:
                self._mark_blocks_attachments_skipped(sp.blocks)
            return
        if page_title:
            with self._lock:
                self._attachment_page_titles[page_id] = page_title
        total_atts = sum(_count_blocks_attachments(sp.blocks) for sp in descendants)
        self._attachment_progress[page_id] = {
            "done": 0,
            "total": total_atts,
        }
        if (total_atts >= 2 or getattr(self.client, "_prefer_v2_content_read", False)) and hasattr(
            self.client, "prefetch_page_attachments_map"
        ):
            self.client.prefetch_page_attachments_map(page_id)
        try:
            for sp in descendants:
                if row_idx is not None and uploaded_filenames is not None:
                    self._disambiguate_row_attachment_filenames(sp.blocks, row_idx, uploaded_filenames)
                self._process_attachments(
                    sp.blocks,
                    page_id,
                    uploaded_filenames=uploaded_filenames,
                )
        finally:
            self._attachment_progress.pop(page_id, None)
            if hasattr(self.client, "clear_page_attachments_cache"):
                self.client.clear_page_attachments_cache(page_id)

    def _process_aggregated_attachments(
        self,
        body_children: List[PageNode],
        agg_page_id: str,
        page_title: Optional[str] = None,
    ):
        """1ページ集約詳細ページ配下の全レコード本文に含まれる画像・添付ファイルを一括アップロードする。"""
        if self.skip_attachments:
            for child in body_children:
                if getattr(child, "blocks", None):
                    self._mark_blocks_attachments_skipped(child.blocks)
            return
        agg_uploaded_filenames: Set[str] = set()
        if page_title:
            with self._lock:
                self._attachment_page_titles[agg_page_id] = page_title
        total_atts = sum(_count_blocks_attachments(getattr(c, "blocks", None)) for c in body_children)
        self._attachment_progress[agg_page_id] = {
            "done": 0,
            "total": total_atts,
        }
        if (total_atts >= 2 or getattr(self.client, "_prefer_v2_content_read", False)) and hasattr(
            self.client, "prefetch_page_attachments_map"
        ):
            self.client.prefetch_page_attachments_map(agg_page_id)
        try:
            for idx, child in enumerate(body_children, start=1):
                if getattr(child, "blocks", None):
                    self._disambiguate_row_attachment_filenames(child.blocks, idx, agg_uploaded_filenames)
                    self._process_attachments(
                        child.blocks,
                        agg_page_id,
                        uploaded_filenames=agg_uploaded_filenames,
                    )
        finally:
            self._attachment_progress.pop(agg_page_id, None)
            if hasattr(self.client, "clear_page_attachments_cache"):
                self.client.clear_page_attachments_cache(agg_page_id)

    def _provision_row_subpage_agg_page(
        self,
        row_node: PageNode,
        parent_id: str,
        parent_title: Optional[str] = None,
        parent_url: Optional[str] = None,
        parent_anchor: Optional[str] = None,
        overwrite: bool = True,
        is_resume: bool = False,
    ) -> Optional[str]:
        """DBレコード単位で独立した子ページ集約ページを作成・添付アップロード・migration_map登録する。"""
        subpages = getattr(row_node, "_aggregated_subpages", None) or []
        if not subpages:
            return None

        sub_agg_node_id = f"{row_node.id}__subpages"
        base_title = f"{row_node.title} - 子ページ集約"
        cached = self.checkpoint.get_node_info(sub_agg_node_id) if self.checkpoint else None
        already_pass1_done = bool(
            self.checkpoint and self.checkpoint.is_pass1_done(sub_agg_node_id) and cached and cached.get("confluence_id")
        )
        already_shell_created = bool(
            (not already_pass1_done)
            and self.checkpoint
            and self.checkpoint.is_shell_created(sub_agg_node_id)
            and cached
            and cached.get("confluence_id")
        )
        if already_pass1_done:
            sub_agg_id = str(cached["confluence_id"])
            sub_agg_title = cached.get("title") or base_title
            sub_agg_url = cached.get("url") or f"{self._web_base_url()}/spaces/{self.space_key}/pages/{sub_agg_id}"
        else:
            if already_shell_created:
                sub_agg_id = str(cached["confluence_id"])
                sub_agg_title = cached.get("title") or base_title
                sub_agg_url = cached.get("url") or f"{self._web_base_url()}/spaces/{self.space_key}/pages/{sub_agg_id}"
                norm_sub_nid = normalize_notion_id(sub_agg_node_id) or sub_agg_node_id
                with self._lock:
                    self._shell_created_claims[norm_sub_nid] = sub_agg_id
                logger.info(
                    f"Resuming row subpage aggregation page from shell_created checkpoint: [{sub_agg_title}] (ID: {sub_agg_id})"
                )
            elif is_resume:
                if not (cached and cached.get("confluence_id")):
                    return None
                sub_agg_id = str(cached["confluence_id"])
                sub_agg_title = cached.get("title") or base_title
                sub_agg_url = cached.get("url") or f"{self._web_base_url()}/spaces/{self.space_key}/pages/{sub_agg_id}"
            else:
                sub_agg_title, existing = self._resolve_unique_page_title(
                    base_title=base_title,
                    notion_node_id=sub_agg_node_id,
                    allow_existing_overwrite=overwrite,
                )
                if existing and overwrite:
                    sub_agg_id = str(existing["id"])
                    sub_webui = existing.get("_links", {}).get("webui", f"/spaces/{self.space_key}/pages/{sub_agg_id}")
                else:
                    with self._get_parent_lock(parent_id):
                        created = self.client.create_page(
                            space_key=self.space_key,
                            title=sub_agg_title,
                            body="<p>子ページ集約ページを生成中...</p>",
                            parent_id=parent_id,
                        )
                    sub_agg_id = str(created["id"])
                    if hasattr(self.client, "mark_page_attachments_empty"):
                        self.client.mark_page_attachments_empty(sub_agg_id)
                    sub_webui = created.get("_links", {}).get("webui", f"/spaces/{self.space_key}/pages/{sub_agg_id}")
                sub_agg_url = f"{self._web_base_url()}{sub_webui}"
                norm_sub_nid = normalize_notion_id(sub_agg_node_id) or sub_agg_node_id
                with self._lock:
                    self._shell_created_claims[norm_sub_nid] = sub_agg_id
                if self.checkpoint:
                    self.checkpoint.record_shell_created(
                        node_id=sub_agg_node_id,
                        confluence_id=sub_agg_id,
                        title=sub_agg_title,
                        url=sub_agg_url,
                        node_type="page",
                    )

            uploaded_fn: Set[str] = set()
            self._upload_aggregated_subpages_attachments(
                row_node, sub_agg_id, uploaded_filenames=uploaded_fn, row_idx=1, page_title=sub_agg_title
            )
            body_html = self.converter.generate_row_subpage_aggregation_html(
                row_node,
                parent_title=parent_title or row_node.title,
                parent_url=parent_url,
                parent_anchor=parent_anchor,
            )
            if body_html.strip():
                latest = self.client.get_page_by_id(sub_agg_id, expand="version")
                cur_ver = latest.get("version", {}).get("number", 1) if latest else 1
                self.client.update_page(
                    page_id=sub_agg_id,
                    space_key=self.space_key,
                    title=sub_agg_title,
                    body=body_html,
                    current_version=cur_ver,
                    parent_id=parent_id,
                )
            if self.checkpoint:
                self.checkpoint.record_pass1(
                    node_id=sub_agg_node_id,
                    confluence_id=sub_agg_id,
                    title=sub_agg_title,
                    url=sub_agg_url,
                    node_type="page",
                )
            if self.dashboard:
                self.dashboard.record_pass1_done(sub_agg_title, node_type="page")

        row_node._subpages_agg_page_id = sub_agg_id
        row_node._subpages_agg_page_title = sub_agg_title
        row_node._subpages_agg_page_url = sub_agg_url
        row_node._subpages_agg_parent_title = parent_title or row_node.title
        row_node._subpages_agg_parent_url = parent_url
        row_node._subpages_agg_parent_anchor = parent_anchor

        with self._lock:
            self.migration_map[sub_agg_node_id] = {
                "confluence_id": sub_agg_id,
                "title": sub_agg_title,
                "url": sub_agg_url,
                "node_type": "page",
            }
            self._register_aggregated_subpages_in_map(row_node, sub_agg_id, sub_agg_url, sub_agg_title)
            self._row_subpage_agg_nodes.append(row_node)
        return sub_agg_id

    def _update_row_subpage_agg_pages_pass2(self) -> None:
        """Pass 2: DBレコード単位の独立した子ページ集約ページを相互リンク解決済みHTMLで並行更新する。"""
        with self._lock:
            nodes_snapshot = list(self._row_subpage_agg_nodes)
        seen_row_ids: Set[str] = set()
        pending_items: List[Tuple[str, str, str, PageNode]] = []
        for row_node in nodes_snapshot:
            if row_node.id in seen_row_ids:
                continue
            seen_row_ids.add(row_node.id)
            sub_agg_node_id = f"{row_node.id}__subpages"
            sub_agg_id = getattr(row_node, "_subpages_agg_page_id", None)
            sub_agg_title = getattr(row_node, "_subpages_agg_page_title", None)
            if not sub_agg_id or not sub_agg_title:
                continue
            if self.checkpoint and self.checkpoint.is_pass2_done(sub_agg_node_id):
                if self.dashboard:
                    self.dashboard.record_pass2_skip(sub_agg_title)
                continue
            pending_items.append((sub_agg_node_id, str(sub_agg_id), str(sub_agg_title), row_node))

        if not pending_items:
            return

        conv_lock = getattr(self, "_converter_lock", None)

        def _update_one_subagg(item: Tuple[str, str, str, PageNode]) -> None:
            sub_agg_node_id, sub_agg_id, sub_agg_title, row_node = item
            if self.cancel_manager:
                self.cancel_manager.check_cancelled()
            try:
                if self.dashboard:
                    self.dashboard.set_worker_busy(sub_agg_title, node_type="page")
                with (conv_lock if conv_lock is not None else contextlib.nullcontext()):
                    body_html = self.converter.generate_row_subpage_aggregation_html(
                        row_node,
                        parent_title=getattr(row_node, "_subpages_agg_parent_title", row_node.title),
                        parent_url=getattr(row_node, "_subpages_agg_parent_url", None),
                        parent_anchor=getattr(row_node, "_subpages_agg_parent_anchor", None),
                    )
                latest = self.client.get_page_by_id(sub_agg_id, expand="version")
                if latest:
                    cur_ver = latest.get("version", {}).get("number", 1)
                    self.client.update_page(
                        page_id=sub_agg_id,
                        space_key=self.space_key,
                        title=sub_agg_title,
                        body=body_html,
                        current_version=cur_ver,
                    )
                    if self.checkpoint:
                        self.checkpoint.record_pass2(sub_agg_node_id)
                    if self.dashboard:
                        self.dashboard.record_pass2_done(sub_agg_title)
            except CheckpointWriteError as ce:
                if self.cancel_manager:
                    self.cancel_manager.trigger_error_halt(
                        f"Checkpoint write error during Pass 2 row subpage agg [{sub_agg_title}]: {ce}"
                    )
                raise
            except Exception as e:
                logger.error(f"Pass 2 update error for row subpage aggregation [{sub_agg_title}] ({sub_agg_id}): {e}")
                with self._lock:
                    self.pass2_errors.append({
                        "title": sub_agg_title,
                        "page_id": str(sub_agg_id),
                        "error": str(e),
                    })
                if self.telemetry:
                    self.telemetry.record_error(e, context=f"Pass 2 row subpage agg [{sub_agg_title}] ({sub_agg_id})")
                if self.dashboard:
                    self.dashboard.record_error(f"Pass 2 update error: {sub_agg_title}")
            finally:
                if self.dashboard:
                    self.dashboard.set_worker_idle()

        workers = min(self.page_workers, len(pending_items))
        if workers > 1:
            logger.info(f"Pass 2: Concurrently updating {len(pending_items)} row subpage aggregation page(s) with {workers} workers...")
            if self.dashboard:
                self.dashboard.set_main_task(f"Pass 2: レコード子ページ集約並行更新中 ({len(pending_items)} 件)")
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
                futs = [executor.submit(_update_one_subagg, item) for item in pending_items]
                for fut in concurrent.futures.as_completed(futs):
                    fut.result()
        else:
            if self.dashboard:
                self.dashboard.set_main_task(f"Pass 2: レコード子ページ集約更新中 ({len(pending_items)} 件)")
            for item in pending_items:
                _update_one_subagg(item)

    def _get_attachment_error_reason(self, page_id: str, filename: str, default_reason: str = "upload failed") -> str:
        lock = getattr(self.client, "_cache_lock", None)
        with (lock if lock is not None else contextlib.nullcontext()):
            err_map = getattr(self.client, "_last_attachment_error", None)
            if isinstance(err_map, dict):
                val = err_map.get(f"{page_id}:{filename}")
                if isinstance(val, str) and val:
                    return val
        return default_reason

    def _record_attachment_warning(self, page_id: str, filename: str, reason: str) -> None:
        msg = f"Failed to upload attachment [{filename}] to page {page_id}: {reason}"
        logger.warning(msg)
        if self.telemetry:
            self.telemetry.record_warning(msg)

    def _process_attachments(
        self,
        blocks: List[Dict[str, Any]],
        page_id: str,
        uploaded_filenames: Optional[Set[str]] = None,
    ):
        """ブロックツリー内の画像・添付ファイル・メディアをダウンロードし、Confluenceにアップロードする。"""
        if self.skip_attachments:
            self._mark_blocks_attachments_skipped(blocks)
            return
        if uploaded_filenames is None:
            uploaded_filenames = set()
        with self._lock:
            page_title = self._attachment_page_titles.get(page_id)
        owns_progress = page_id not in self._attachment_progress
        if owns_progress:
            total_atts = _count_blocks_attachments(blocks)
            self._attachment_progress[page_id] = {"done": 0, "total": total_atts}
            if (total_atts >= 2 or getattr(self.client, "_prefer_v2_content_read", False)) and hasattr(
                self.client, "prefetch_page_attachments_map"
            ):
                self.client.prefetch_page_attachments_map(page_id)
        progress_state = self._attachment_progress[page_id]

        def _on_att_progress():
            progress_state["done"] += 1
            if self.dashboard:
                done_cnt = progress_state["done"]
                tot_cnt = max(done_cnt, progress_state["total"])
                p_name = (page_title or page_id).strip()
                label = f"{done_cnt}/{tot_cnt}件 {p_name}" if tot_cnt > 0 else p_name
                self.dashboard.set_worker_busy(label, node_type="attachment")

        try:
            self._process_attachments_inner(
                blocks=blocks,
                page_id=page_id,
                uploaded_filenames=uploaded_filenames,
                advance_progress=_on_att_progress,
            )
        finally:
            if owns_progress:
                self._attachment_progress.pop(page_id, None)
                if hasattr(self.client, "clear_page_attachments_cache"):
                    self.client.clear_page_attachments_cache(page_id)

    def _process_attachments_inner(
        self,
        blocks: List[Dict[str, Any]],
        page_id: str,
        uploaded_filenames: Set[str],
        advance_progress: Any,
    ):
        for b in blocks:
            b_type = b.get("type")
            if (
                b.get("_is_unsupported_external_embed")
                or b.get("_attachment_missing_in_zip")
                or is_unsupported_page_element_block(b)
            ):
                b["_attachment_uploaded"] = False
                if b.get("children_blocks"):
                    self._process_attachments_inner(
                        b["children_blocks"],
                        page_id,
                        uploaded_filenames=uploaded_filenames,
                        advance_progress=advance_progress,
                    )
                continue

            file_url = None
            is_embed = False

            if b_type == "image":
                img_data = b.get("image", {})
                f_obj = img_data.get("file") or {}
                e_obj = img_data.get("external") or {}
                file_url = f_obj.get("url") or e_obj.get("url")
            elif b_type in ("file", "pdf"):
                file_data = b.get(b_type, {})
                f_obj = file_data.get("file") or {}
                e_obj = file_data.get("external") or {}
                file_url = f_obj.get("url") or e_obj.get("url")
            elif b_type == "video":
                v_data = b.get("video", {})
                f_obj = v_data.get("file") or {}
                e_obj = v_data.get("external") or {}
                file_url = f_obj.get("url") or e_obj.get("url")
                if file_url and any(h in file_url.lower() for h in ("youtube.com", "youtu.be", "vimeo.com", "loom.com", "twitch.tv", "wistia.com")):
                    is_embed = True
            elif b_type == "audio":
                a_data = b.get("audio", {})
                f_obj = a_data.get("file") or {}
                e_obj = a_data.get("external") or {}
                file_url = f_obj.get("url") or e_obj.get("url")
                if file_url and any(h in file_url.lower() for h in ("spotify.com", "soundcloud.com", "apple.com")):
                    is_embed = True
            elif b_type == "equation":
                # 数式をローカルPC環境でPNG画像としてレンダリングしてアップロード（外部通信ゼロ）
                expr = b.get("equation", {}).get("expression", "")
                if expr:
                    block_id_short = b.get("id", "").replace("-", "")[:8]
                    filename = f"equation_{block_id_short}.png"
                    b["_attachment_filename"] = filename
                    if filename in uploaded_filenames:
                        b["_attachment_uploaded"] = True
                    else:
                        logger.info(f"Locally rendering LaTeX equation for page {page_id}: {filename}")
                        try:
                            advance_progress()
                            png_bytes = render_latex_to_png(expr)
                            eq_res = self.client.upload_attachment(
                                page_id=page_id,
                                filename=filename,
                                file_bytes=png_bytes,
                                mime_type="image/png",
                            )
                            if eq_res is not None:
                                uploaded_filenames.add(filename)
                                b["_attachment_uploaded"] = True
                                logger.info(f"Successfully uploaded locally-rendered equation image: {filename}")
                            else:
                                b["_attachment_uploaded"] = False
                                self._record_attachment_warning(page_id, filename, self._get_attachment_error_reason(page_id, filename, "upload returned no result"))
                        except Exception as e:
                            b["_attachment_uploaded"] = False
                            self._record_attachment_warning(page_id, filename, str(e))

            if (
                ("_attachment_bytes" in b)
                if hasattr(b, "discard_attachment_bytes")
                else bool(b.get("_attachment_bytes"))
            ):
                filename = unicodedata.normalize("NFC", self.converter._get_attachment_filename(b))
                b["_attachment_filename"] = filename
                if filename in uploaded_filenames:
                    advance_progress()
                    b["_attachment_uploaded"] = True
                    if hasattr(b, "discard_attachment_bytes"):
                        b.discard_attachment_bytes()
                    else:
                        b.pop("_attachment_bytes", None)
                        b.pop("_attachment_zip_entry", None)
                        b.pop("_attachment_zip_path", None)
                else:
                    logger.info(f"Uploading attachment for page {page_id}: {filename}")
                    try:
                        advance_progress()
                        raw_bytes = b.pop("_attachment_bytes", None)
                        if not raw_bytes:
                            b["_attachment_uploaded"] = False
                            self._record_attachment_warning(page_id, filename, "attachment bytes empty or unreadable from ZIP")
                        else:
                            mime_type = detect_attachment_mime_type(filename)
                            upload_res = self.client.upload_attachment(
                                page_id=page_id,
                                filename=filename,
                                file_bytes=raw_bytes,
                                mime_type=mime_type,
                            )
                            if upload_res is not None:
                                actual_title = filename
                                if isinstance(upload_res, dict) and isinstance(upload_res.get("results"), list) and upload_res["results"]:
                                    t = upload_res["results"][0].get("title")
                                    if t:
                                        actual_title = str(t)
                                        b["_attachment_filename"] = actual_title
                                uploaded_filenames.add(actual_title)
                                uploaded_filenames.add(filename)
                                b["_attachment_uploaded"] = True
                                logger.info(f"Successfully uploaded attachment: {actual_title}")
                            else:
                                b["_attachment_uploaded"] = False
                                self._record_attachment_warning(page_id, filename, self._get_attachment_error_reason(page_id, filename, "upload returned no result"))
                    except Exception as e:
                        b["_attachment_uploaded"] = False
                        self._record_attachment_warning(page_id, filename, str(e))
                    finally:
                        if hasattr(b, "discard_attachment_bytes"):
                            b.discard_attachment_bytes()
                        else:
                            b.pop("_attachment_bytes", None)
                            b.pop("_attachment_zip_entry", None)
                            b.pop("_attachment_zip_path", None)
            elif b.get("_needs_notion_api_attachment") and b.get("id") and not is_embed:
                fallback_fn = unicodedata.normalize("NFC", self.converter._get_attachment_filename(b))
                advance_progress()
                raw_bytes, resolved_fn, err_reason = self._fetch_notion_api_file_bytes(
                    block_id=str(b["id"]),
                    block_type=str(b_type or ""),
                    fallback_filename=fallback_fn,
                )
                filename = resolved_fn or fallback_fn
                if raw_bytes is None:
                    b["_attachment_filename"] = filename
                    b["_attachment_uploaded"] = False
                    self._record_attachment_warning(page_id, filename, err_reason or "on-demand Notion API attachment fetch failed")
                else:
                    if filename in uploaded_filenames:
                        b_id_short = re.sub(r"[^0-9a-fA-F]", "", str(b.get("id") or ""))[:8] or "dup"
                        stem, ext = os.path.splitext(filename)
                        candidate = unicodedata.normalize("NFC", self.converter._sanitize_attachment_filename(f"{stem}_{b_id_short}{ext}"))
                        suffix = 2
                        while candidate in uploaded_filenames:
                            candidate = unicodedata.normalize("NFC", self.converter._sanitize_attachment_filename(f"{stem}_{b_id_short}_{suffix}{ext}"))
                            suffix += 1
                        logger.info(
                            f"Disambiguated duplicate on-demand Notion API attachment filename on page {page_id}: "
                            f"{filename} -> {candidate} (block_id={b.get('id')})"
                        )
                        filename = candidate
                    b["_attachment_filename"] = filename
                    try:
                        mime_type = detect_attachment_mime_type(filename)
                        upload_res = self.client.upload_attachment(
                            page_id=page_id,
                            filename=filename,
                            file_bytes=raw_bytes,
                            mime_type=mime_type,
                        )
                        if upload_res is not None:
                            actual_title = filename
                            if isinstance(upload_res, dict) and isinstance(upload_res.get("results"), list) and upload_res["results"]:
                                t = upload_res["results"][0].get("title")
                                if t:
                                    actual_title = str(t)
                                    b["_attachment_filename"] = actual_title
                            uploaded_filenames.add(actual_title)
                            uploaded_filenames.add(filename)
                            b["_attachment_uploaded"] = True
                            logger.info(f"Successfully uploaded on-demand Notion API attachment: {actual_title}")
                        else:
                            b["_attachment_uploaded"] = False
                            self._record_attachment_warning(page_id, filename, self._get_attachment_error_reason(page_id, filename, "upload returned no result"))
                    except Exception as e:
                        b["_attachment_uploaded"] = False
                        self._record_attachment_warning(page_id, filename, str(e))
            elif file_url and not is_embed:
                if file_url.strip().lower().startswith("data:"):
                    decoded = _decode_data_uri(file_url)
                    b_id_short = str(b.get("id") or "").replace("-", "")[:8] or "inline"
                    if decoded is None:
                        b["_attachment_uploaded"] = False
                        self._record_attachment_warning(page_id, f"{b_type}_{b_id_short}", "invalid data URI / base64 payload")
                    else:
                        data_bytes, mime_type, ext = decoded
                        if b.get("_attachment_filename"):
                            filename = unicodedata.normalize("NFC", self.converter._sanitize_attachment_filename(str(b["_attachment_filename"])))
                        else:
                            filename = unicodedata.normalize("NFC", f"{b_type}_{b_id_short}{ext}")
                        b["_attachment_filename"] = filename
                        if filename in uploaded_filenames:
                            advance_progress()
                            b["_attachment_uploaded"] = True
                        else:
                            logger.info(f"Uploading inline base64/data URI attachment for page {page_id}: {filename} ({len(data_bytes)} bytes)")
                            try:
                                advance_progress()
                                upload_res = self.client.upload_attachment(
                                    page_id=page_id,
                                    filename=filename,
                                    file_bytes=data_bytes,
                                    mime_type=mime_type,
                                )
                                if upload_res is not None:
                                    actual_title = filename
                                    if isinstance(upload_res, dict) and isinstance(upload_res.get("results"), list) and upload_res["results"]:
                                        t = upload_res["results"][0].get("title")
                                        if t:
                                            actual_title = str(t)
                                            b["_attachment_filename"] = actual_title
                                    uploaded_filenames.add(actual_title)
                                    uploaded_filenames.add(filename)
                                    b["_attachment_uploaded"] = True
                                else:
                                    b["_attachment_uploaded"] = False
                                    self._record_attachment_warning(page_id, filename, self._get_attachment_error_reason(page_id, filename, "upload returned no result"))
                            except Exception as e:
                                b["_attachment_uploaded"] = False
                                self._record_attachment_warning(page_id, filename, str(e))
                elif is_broken_or_placeholder_url(file_url):
                    b["_attachment_uploaded"] = False
                    b["_is_unsupported_external_embed"] = True
                    b["_unsupported_reason"] = "broken_or_placeholder_url"
                    logger.info(f"Skipped downloading broken/placeholder URL for page {page_id}: {file_url}")
                elif (ext_app := classify_external_app_url(file_url)) is not None:
                    svc_name, _ = ext_app
                    b["_attachment_uploaded"] = False
                    b["_is_unsupported_external_embed"] = True
                    b["service_name"] = b.get("service_name") or svc_name
                    b["_unsupported_reason"] = "external_app_auth_required"
                    logger.info(f"Skipped downloading external app link ({svc_name}) for page {page_id}: {file_url}")
                elif not self.allow_external_download:
                    b["_attachment_uploaded"] = False
                    b["_external_download_skipped"] = True
                    logger.info(
                        f"Skipped downloading external URL for {b_type} on page {page_id} "
                        f"(external URL download disabled by default): {file_url}"
                    )
                else:
                    filename = unicodedata.normalize("NFC", self.converter._get_attachment_filename(b))
                    b["_attachment_filename"] = filename

                    if not _is_safe_external_url(file_url):
                        self._record_attachment_warning(page_id, filename, f"unsafe or non-HTTP URL ({file_url})")
                        b["_attachment_uploaded"] = False
                    elif filename in uploaded_filenames:
                        advance_progress()
                        b["_attachment_uploaded"] = True
                    else:
                        logger.info(f"Downloading attachment for page {page_id}: {filename}")
                        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
                        try:
                            advance_progress()
                            resp = requests.get(file_url, headers=headers, timeout=30)
                            if resp.status_code == 200:
                                content_type = resp.headers.get("Content-Type", "application/octet-stream")
                                upload_res = self.client.upload_attachment(
                                    page_id=page_id,
                                    filename=filename,
                                    file_bytes=resp.content,
                                    mime_type=content_type,
                                )
                                if upload_res is not None:
                                    uploaded_filenames.add(filename)
                                    b["_attachment_uploaded"] = True
                                    logger.info(f"Successfully uploaded attachment: {filename} ({len(resp.content)} bytes)")
                                else:
                                    b["_attachment_uploaded"] = False
                                    self._record_attachment_warning(page_id, filename, self._get_attachment_error_reason(page_id, filename, "upload returned no result"))
                            else:
                                b["_attachment_uploaded"] = False
                                self._record_attachment_warning(page_id, filename, f"download failed (HTTP {resp.status_code})")
                        except Exception as e:
                            b["_attachment_uploaded"] = False
                            self._record_attachment_warning(page_id, filename, str(e))
            elif b_type in ("image", "file", "pdf", "video", "audio") and not file_url:
                b["_attachment_uploaded"] = False

            if b.get("children_blocks"):
                self._process_attachments_inner(
                    b["children_blocks"],
                    page_id,
                    uploaded_filenames=uploaded_filenames,
                    advance_progress=advance_progress,
                )

    def _pre_resolve_duplicate_titles(self, root_node: PageNode) -> int:
        """
        プロジェクト横断ルールまたはローカル＋レジストリ内の出現数閾値に基づき、
        重複する無題系・同名ページ/DB へ事前に短縮 Notion ID サフィックスを付与して
        Confluence 連番検索および並列作成競合を回避する。
        """
        flagged_keys: Set[str] = set(self.flagged_duplicate_titles)
        keep_unsuffixed_set: Set[str] = set(self.keep_unsuffixed_ids)
        if self.duplicate_title_threshold > 0:
            stats = collect_tree_title_counts(
                root_node,
                title_prefix=self.title_prefix,
                individual_db_child_threshold=self.individual_db_child_threshold,
                db_mode_overrides=self.db_mode_overrides,
                db_consolidations=self.db_consolidations,
                aggregate_row_subpages=self.aggregate_row_subpages,
                row_subpage_max_blocks=self.row_subpage_max_blocks,
                skip_notion_ids=self.skip_notion_ids,
            )
            combined_counts: Dict[str, int] = dict(stats.get("counts") or {})
            ext_title_keys_present: Set[str] = set()
            for minfo in (getattr(self, "external_migration_map", None) or {}).values():
                if not isinstance(minfo, dict) or not minfo.get("confluence_id"):
                    continue
                if self._is_aggregated_registry_entry(minfo):
                    continue
                m_space = str(minfo.get("space_key") or "").strip()
                if m_space and self.space_key and m_space != self.space_key:
                    continue
                m_title = str(minfo.get("title") or "").strip()
                if not m_title:
                    continue
                m_key = normalize_title_key(m_title, title_prefix=self.title_prefix)
                combined_counts[m_key] = combined_counts.get(m_key, 0) + 1
                ext_title_keys_present.add(m_key)

            local_candidates = stats.get("title_candidates") or {}
            for k, cnt in combined_counts.items():
                if cnt >= self.duplicate_title_threshold:
                    already_rule_flagged = k in self.flagged_duplicate_titles
                    flagged_keys.add(k)
                    if not already_rule_flagged and not is_untitled_title_key(k) and k not in ext_title_keys_present:
                        cands = local_candidates.get(k) or []
                        if cands and cands[0].get("notion_id"):
                            win_id = str(cands[0]["notion_id"])
                            keep_unsuffixed_set.add(win_id)
                            norm_w = normalize_notion_id(win_id)
                            if norm_w:
                                keep_unsuffixed_set.add(norm_w)

        if not flagged_keys:
            return 0

        existing_mig_norm_ids: Set[str] = set()
        for mid, minfo in list(self.migration_map.items()):
            existing_mig_norm_ids.add(str(mid))
            norm_m = normalize_notion_id(minfo.get("notion_id") or mid) if isinstance(minfo, dict) else normalize_notion_id(mid)
            if norm_m:
                existing_mig_norm_ids.add(norm_m)

        consolidation_sources: Set[str] = {
            (normalize_notion_id(k) or str(k))
            for k in (self.db_consolidations or {}).keys()
            if k
        }

        renamed_count = 0

        def _apply_node(n: PageNode) -> None:
            nonlocal renamed_count
            if n is None:
                return
            if getattr(n, "_is_virtual_container", False):
                for ch in (getattr(n, "children", None) or []):
                    _apply_node(ch)
                return

            nid = str(getattr(n, "id", "") or "")
            norm_nid = normalize_notion_id(nid) or nid
            if nid and getattr(n, "title", None) is not None:
                self._raw_titles_by_id.setdefault(nid, str(n.title))

            ntype = getattr(n, "node_type", "page")
            children = getattr(n, "children", None) or []

            already_checkpointed = (
                nid in existing_mig_norm_ids
                or norm_nid in existing_mig_norm_ids
                or bool(getattr(n, "_existing_confluence_id", None))
                or (self.checkpoint is not None and self.checkpoint.is_shell_created(nid) is True)
            )
            skipped = self._is_notion_id_skipped(nid) if hasattr(self, "_is_notion_id_skipped") else False

            if ntype == "database":
                mode = self._get_db_migration_mode(n)
                if mode in ("skip", "consolidate") or norm_nid in consolidation_sources:
                    return
                if not already_checkpointed and not skipped and nid not in keep_unsuffixed_set and norm_nid not in keep_unsuffixed_set:
                    key = normalize_title_key(n.title, title_prefix=self.title_prefix, default="Untitled Database")
                    if key in flagged_keys:
                        suffixed = format_id_suffixed_title(
                            n.title, nid, existing_prefix=self.title_prefix, default="Untitled Database"
                        )
                        if suffixed != n.title:
                            n.title = suffixed
                            renamed_count += 1
                if mode == "individual":
                    for ch in children:
                        if getattr(ch, "node_type", "") == "database_row" and self.is_empty_database_row(ch):
                            continue
                        _apply_node(ch)
                else:
                    for ch in children:
                        if getattr(ch, "node_type", "") == "database_row":
                            for sub in (getattr(ch, "children", None) or []):
                                _apply_node(sub)
                        else:
                            _apply_node(ch)
                return

            if ntype == "database_row":
                if self.is_empty_database_row(n):
                    return
                if not already_checkpointed and not skipped and nid not in keep_unsuffixed_set and norm_nid not in keep_unsuffixed_set:
                    key = normalize_title_key(n.title, title_prefix=self.title_prefix, default="Untitled")
                    if key in flagged_keys:
                        suffixed = format_id_suffixed_title(
                            n.title, nid, existing_prefix=self.title_prefix, default="Untitled"
                        )
                        if suffixed != n.title:
                            n.title = suffixed
                            renamed_count += 1
                for ch in children:
                    if self.aggregate_row_subpages and is_aggregatable_row_subpage(ch, max_blocks=self.row_subpage_max_blocks):
                        continue
                    _apply_node(ch)
                return

            if not already_checkpointed and not skipped and nid not in keep_unsuffixed_set and norm_nid not in keep_unsuffixed_set:
                key = normalize_title_key(n.title, title_prefix=self.title_prefix, default="Untitled")
                if key in flagged_keys:
                    suffixed = format_id_suffixed_title(
                        n.title, nid, existing_prefix=self.title_prefix, default="Untitled"
                    )
                    if suffixed != n.title:
                        n.title = suffixed
                        renamed_count += 1
            for ch in children:
                _apply_node(ch)

        _apply_node(root_node)
        if renamed_count > 0:
            logger.info(
                f"[TitleRules] Pre-applied 8-char Notion ID suffix to {renamed_count} node(s) "
                f"across {len(flagged_keys)} duplicate title(s) (threshold={self.duplicate_title_threshold})."
            )
        return renamed_count

    @staticmethod
    def _is_aggregated_registry_entry(info: Dict[str, Any]) -> bool:
        """集約詳細ページ／子ページ集約内にアンカー統合され、独立した Confluence ページタイトルを持たないエントリか判定する。"""
        if not isinstance(info, dict):
            return False
        if info.get("aggregated_page_title") or info.get("aggregated_anchor"):
            return True
        return (
            str(info.get("node_type") or "") == "database_row"
            and "#" in str(info.get("url") or "")
        )

    def _set_id_to_title_variants(self, node_id: str, title: str) -> None:
        """converter.id_to_title_map へ生ID・ハイフン除去ID・ハイフン付きUUIDの全形式で最新タイトルを反映する。"""
        if not node_id or not title or not hasattr(self, "converter"):
            return
        if not hasattr(self.converter, "id_to_title_map") or self.converter.id_to_title_map is None:
            self.converter.id_to_title_map = {}
        t_map = self.converter.id_to_title_map
        t_map[node_id] = title
        norm_id = normalize_notion_id(node_id)
        if norm_id:
            t_map[norm_id] = title
            if len(norm_id) == 32:
                hyph = f"{norm_id[:8]}-{norm_id[8:12]}-{norm_id[12:16]}-{norm_id[16:20]}-{norm_id[20:]}"
                t_map[hyph] = title

    def _resolve_unique_page_title(
        self, base_title: str, notion_node_id: str, allow_existing_overwrite: bool = True, is_database: bool = False
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Notionノード（ページまたはデータベース）のタイトルがConfluenceスペース内で重複している場合、安全にユニークなタイトルを採番する。
        - ページとデータベースの間、および同種ノード間のいずれのコンフリクトも検出してユニーク化する。
        - 異種ノード（DBが既存Pageを上書き、またはPageが既存DBを上書き）の上書き・削除は絶対に禁止する。
        """
        with self._lock:
            if notion_node_id in self._node_to_title:
                assigned = self._node_to_title[notion_node_id]
                existing = (
                    self.client.get_database_by_title(space_key=self.space_key, title=assigned)
                    if is_database
                    else self.client.get_page_by_title(space_key=self.space_key, title=assigned)
                )
                return assigned, existing

            # Confluence のタイトル最大文字数: ページは255文字（サフィックス考慮240文字）、DBは59文字（60文字以上で HTTP 400）
            max_title_len = MAX_CONFLUENCE_DB_TITLE_LEN if is_database else 255
            initial_max_len = MAX_CONFLUENCE_DB_TITLE_LEN if is_database else 240
            default_t = "Untitled Database" if is_database else "Untitled"
            cleaned_title = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", (base_title or default_t)).strip()
            if len(cleaned_title) > initial_max_len:
                cleaned_title = _truncate_confluence_title(cleaned_title, initial_max_len)

            def _is_valid_item(item: Any) -> bool:
                if item is None:
                    return False
                if isinstance(item, dict):
                    return bool(item.get("id"))
                return False

            def _inspect_existing(title_to_check: str) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
                """指定タイトルについて、Confluence上の既存Pageおよび既存Databaseの両方を検索する。"""
                p = self.client.get_page_by_title(space_key=self.space_key, title=title_to_check)
                d = self.client.get_database_by_title(space_key=self.space_key, title=title_to_check)
                valid_p = p if _is_valid_item(p) else None
                valid_d = d if _is_valid_item(d) else None
                return valid_p, valid_d

            def _sync_reserved_cf() -> Set[str]:
                cf_set = getattr(self, "_reserved_titles_cf", None)
                if cf_set is None:
                    cf_set = set()
                    self._reserved_titles_cf = cf_set
                cur_len = len(self._reserved_titles)
                if getattr(self, "_reserved_titles_sync_len", -1) != cur_len:
                    cf_set.clear()
                    for rt in self._reserved_titles:
                        if rt:
                            cf_set.add(str(rt).strip().casefold())
                    self._reserved_titles_sync_len = cur_len
                return cf_set

            def _is_title_reserved(title_to_check: str) -> bool:
                t_cf = (title_to_check or "").strip().casefold()
                if not t_cf:
                    return False
                if title_to_check in self._reserved_titles:
                    return True
                return t_cf in _sync_reserved_cf()

            def _reserve_title_both(title_to_reserve: str) -> None:
                if not title_to_reserve:
                    return
                self._reserved_titles.add(title_to_reserve)
                cf_set = _sync_reserved_cf()
                cf_set.add(title_to_reserve.strip().casefold())
                self._reserved_titles_sync_len = len(self._reserved_titles)

            norm_target_nid = normalize_notion_id(notion_node_id)
            ext_map = getattr(self, "external_migration_map", None) or {}

            def _find_external_title_claim(title_to_check: str) -> Optional[Dict[str, Any]]:
                """別ZIP移行等のレジストリ (external_migration_map) 上で、同一スペース内の別ノードが独立ページタイトルとして同じタイトル(大文字小文字無視)を占有している場合、そのエントリを返す。
                集約詳細ページ／子ページ集約内にアンカー統合された行・子ページは独立ページタイトルを持たないため除外する。"""
                t_clean_cf = (title_to_check or "").strip().casefold()
                if not t_clean_cf:
                    return None
                for mid, minfo in ext_map.items():
                    if not isinstance(minfo, dict) or not minfo.get("confluence_id"):
                        continue
                    if self._is_aggregated_registry_entry(minfo):
                        continue
                    m_nid = normalize_notion_id(minfo.get("notion_id") or mid)
                    if m_nid and m_nid == norm_target_nid:
                        continue
                    m_space = str(minfo.get("space_key") or "").strip()
                    if m_space and self.space_key and m_space != self.space_key:
                        continue
                    m_title = str(minfo.get("title") or "").strip()
                    if m_title and m_title.casefold() == t_clean_cf:
                        return minfo
                return None

            def _is_title_claimed_externally(title_to_check: str) -> bool:
                return _find_external_title_claim(title_to_check) is not None

            target_title = cleaned_title
            existing_page, existing_db = _inspect_existing(target_title)
            ext_claim_entry = _find_external_title_claim(target_title)
            ext_claimed = ext_claim_entry is not None

            # 同種コンテンツの既存オブジェクトを取得
            target_same_type_existing = existing_db if is_database else existing_page
            # 異種コンテンツの既存オブジェクト（コンフリクト対象: DBならPage、PageならDB）
            target_diff_type_existing = existing_page if is_database else existing_db

            # 既存同種オブジェクトが migration_map / external_migration_map / shell_created_claims で既に別の notion_node_id にマッピングされているか判定
            claimed_by_other = ext_claimed
            shell_claims = getattr(self, "_shell_created_claims", {}) or {}
            if target_same_type_existing and not claimed_by_other:
                eid = str(target_same_type_existing.get("id"))
                for sc_nid, sc_eid in shell_claims.items():
                    if sc_nid != norm_target_nid and str(sc_eid) == eid:
                        claimed_by_other = True
                        break
            if target_same_type_existing and not claimed_by_other:
                eid = str(target_same_type_existing.get("id"))
                for map_dict in (self.migration_map, ext_map):
                    for mid, minfo in list(map_dict.items()):
                        m_nid = normalize_notion_id(minfo.get("notion_id") or mid) if isinstance(minfo, dict) else normalize_notion_id(mid)
                        if m_nid != norm_target_nid and isinstance(minfo, dict) and str(minfo.get("confluence_id")) == eid:
                            claimed_by_other = True
                            break
                    if claimed_by_other:
                        break

            # 上書き可能かの判定:
            # 1. 異種コンテンツが同名で存在しないこと（PageがあるのにDBで上書き、またはその逆は不可）
            # 2. 同種コンテンツが存在し、上書きが許可されており、同一実行内でまだ予約されておらず、他ノードに専有されていないこと
            can_overwrite = (
                target_diff_type_existing is None
                and target_same_type_existing is not None
                and allow_existing_overwrite
                and not _is_title_reserved(target_title)
                and not claimed_by_other
            )

            # コンフリクト判定:
            # - 異種コンテンツが同名で存在する場合（Page vs Database 衝突）
            # - 同種コンテンツが存在するが上書き不可の場合（同一スペース内の既存コンテンツ）
            # - 同一実行内で既に他のノードによって予約されている場合
            # - 別ZIP等のレジストリ上で別ノードが同一タイトルを使用している場合
            has_conflict = (
                target_diff_type_existing is not None
                or _is_title_reserved(target_title)
                or ext_claimed
                or (target_same_type_existing is not None and not can_overwrite)
            )

            existing_item = target_same_type_existing if can_overwrite else None

            if has_conflict:
                resolved_conflict_title: Optional[str] = None
                seq_limit = max(1, int(getattr(self, "sequential_conflict_limit", DEFAULT_SEQUENTIAL_CONFLICT_LIMIT)))
                suffix = 2
                while suffix <= seq_limit:
                    tag = f" ({suffix})"
                    base_for_tag = (
                        _truncate_confluence_title(cleaned_title, max(1, max_title_len - len(tag)))
                        if len(cleaned_title) + len(tag) > max_title_len
                        else cleaned_title
                    )
                    candidate = f"{base_for_tag}{tag}"[:max_title_len]
                    if not _is_title_reserved(candidate) and not _is_title_claimed_externally(candidate):
                        cand_p, cand_d = _inspect_existing(candidate)
                        cand_same = cand_d if is_database else cand_p
                        cand_diff = cand_p if is_database else cand_d

                        # 異種コンテンツが存在しない場合のみ候補とする
                        if cand_diff is None:
                            if cand_same is None:
                                resolved_conflict_title = candidate
                                existing_item = None
                                break
                            elif allow_existing_overwrite:
                                cand_eid = str(cand_same.get("id"))
                                cand_claimed = any(
                                    sc_nid != norm_target_nid and str(sc_eid) == cand_eid
                                    for sc_nid, sc_eid in shell_claims.items()
                                ) or any(
                                    (normalize_notion_id(minfo.get("notion_id") or mid) if isinstance(minfo, dict) else normalize_notion_id(mid)) != norm_target_nid
                                    and isinstance(minfo, dict)
                                    and str(minfo.get("confluence_id")) == cand_eid
                                    for map_dict in (self.migration_map, getattr(self, "external_migration_map", {}) or {})
                                    for mid, minfo in list(map_dict.items())
                                )
                                if not cand_claimed:
                                    resolved_conflict_title = candidate
                                    existing_item = cand_same
                                    break
                    suffix += 1

                if resolved_conflict_title is None:
                    # 連番 (2)..(seq_limit) がすべて埋まっている場合は Notion ID 短縮サフィックスで確実に一意化
                    short_nid = re.sub(r"[^0-9a-fA-F]", "", str(notion_node_id or ""))[:8].lower() or uuid.uuid4().hex[:8]
                    # 既に末尾に同一短縮IDサフィックスが付与されている場合は二重付与を避ける
                    dedup_base = re.sub(
                        rf"\s+\({re.escape(short_nid)}(?:-\d+)?\)$",
                        "",
                        cleaned_title,
                        flags=re.IGNORECASE,
                    ).strip() or cleaned_title
                    base_trim = dedup_base
                    for extra_idx in range(1, 20):
                        tag = f" ({short_nid})" if extra_idx == 1 else f" ({short_nid}-{extra_idx})"
                        trimmed_base = base_trim[: max(1, max_title_len - len(tag))].strip()
                        candidate = f"{trimmed_base}{tag}"[:max_title_len]
                        if not _is_title_reserved(candidate) and not _is_title_claimed_externally(candidate):
                            cand_p, cand_d = _inspect_existing(candidate)
                            if cand_p is None and cand_d is None:
                                resolved_conflict_title = candidate
                                existing_item = None
                                break
                    if resolved_conflict_title is None:
                        rand_tag = f" ({uuid.uuid4().hex[:8]})"
                        trimmed_base = base_trim[: max(1, max_title_len - len(rand_tag))].strip()
                        resolved_conflict_title = f"{trimmed_base}{rand_tag}"[:max_title_len]
                        existing_item = None

                target_title = resolved_conflict_title

                conflict_details: List[str] = []
                if target_diff_type_existing is not None:
                    diff_kind = "page" if is_database else "database"
                    conflict_details.append(f"existing_{diff_kind}={target_diff_type_existing.get('id')}")
                elif target_same_type_existing is not None:
                    same_kind = "database" if is_database else "page"
                    conflict_details.append(f"existing_{same_kind}={target_same_type_existing.get('id')}")
                if _is_title_reserved(cleaned_title):
                    conflict_details.append("reserved_in_run")
                if ext_claim_entry is not None:
                    conflict_details.append(
                        f"ext_registry={ext_claim_entry.get('confluence_id')} "
                        f"(nid={ext_claim_entry.get('notion_id') or ''})"
                    )
                detail_str = f" [{', '.join(conflict_details)}]" if conflict_details else ""
                conflict_reason = (
                    f"conflict with existing {'page' if is_database else 'database'}"
                    if target_diff_type_existing is not None
                    else f"duplicate {'database' if is_database else 'page'} title"
                )
                logger.info(
                    f"Resolved title conflict in Confluence ({conflict_reason}){detail_str}: "
                    f"[{base_title}] -> [{target_title}] (Node ID: {notion_node_id})"
                )

            _reserve_title_both(target_title)
            self._node_to_title[notion_node_id] = target_title
            self._set_id_to_title_variants(notion_node_id, target_title)
            return target_title, existing_item

    @staticmethod
    def is_empty_database_row(row_node: PageNode) -> bool:
        """データベース行が完全に空レコード（タイトル無題、本文なし、プロパティ値なし）であるかを判定する。"""
        return _shared_is_empty_database_row(row_node)

    def _register_skipped_db_rows(
        self,
        db_node: PageNode,
        db_url: str,
        skip_only_bodyless: bool = False,
    ) -> None:
        """子ページ作成をスキップしたDB行の参照フォールバック情報を converter へ登録する。"""
        if not hasattr(self, "converter") or not hasattr(self.converter, "skipped_db_rows"):
            return
        with self._lock:
            for child in (db_node.children or []):
                if skip_only_bodyless and database_row_has_substantive_body(child):
                    continue
                entry_id = getattr(child, "entry_id", None)
                target_url = f"{db_url}?entryId={entry_id}" if (db_url and entry_id and "/database/" in str(db_url)) else db_url
                info = {
                    "title": child.title,
                    "db_id": db_node.id,
                    "db_title": db_node.title,
                    "url": target_url,
                }
                self.converter.skipped_db_rows[child.id] = info
                norm_id = str(child.id).replace("-", "").lower()
                self.converter.skipped_db_rows[norm_id] = info

    def _apply_root_private_restriction(self, node: PageNode, confluence_page_id: str) -> None:
        """private_mode 有効かつルートノードの場合、作成直後にプライベート閲覧・編集制限を適用する。"""
        if not (self.private_mode and getattr(node, "_is_root", False)):
            return
        success = self.client.set_page_private(confluence_page_id, account_id=self._current_user_account_id)
        if not success:
            warn_msg = (
                f"Failed to apply private restriction to root node [{node.title}] "
                f"(Confluence ID: {confluence_page_id}). Continuing migration with default space permissions."
            )
            logger.warning(warn_msg)
            if self.telemetry:
                self.telemetry.record_warning(warn_msg)
            if self.dashboard:
                self.dashboard.record_warning(f"Private restriction failed: {node.title}")

    def _import_node_recursive(
        self,
        node: PageNode,
        parent_id: Optional[str],
        overwrite: bool,
        allow_sub_parallel: bool = True,
        depth: int = 0,
    ) -> str:
        """単一ノードをConfluenceに作成・更新し、子ノードも再帰処理する。"""
        if self.cancel_manager:
            self.cancel_manager.check_cancelled()

        # 空のデータベースレコード行は子ページ作成をスキップ
        if self.is_empty_database_row(node):
            logger.info(f"Skipping empty database row page creation: [{node.title}] (ID: {node.id})")
            return None

        # --only-unmigrated / --skip-notion-ids-file: 既存・変更なしノードはスキップし、配下の未移行・更新子ノードのみ処理
        _norm_node_id = normalize_notion_id(node.id)
        if self.only_unmigrated or (_norm_node_id and _norm_node_id in self.skip_notion_ids):
            ext_existing = self._lookup_external_entry(
                [node.id],
                allowed_types=("page", "database", "database_row"),
            )
            if ext_existing and ext_existing.get("confluence_id"):
                existing_conf_id = str(ext_existing["confluence_id"])
                with self._lock:
                    self._skipped_existing_ids.add(normalize_notion_id(node.id))
                logger.debug(
                    f"[Only-Unmigrated] Skipping already-migrated {node.node_type} [{node.title}] "
                    f"(ID: {node.id}, Confluence ID: {existing_conf_id})"
                )
                next_parent_id = existing_conf_id
                if node.node_type == "database":
                    db_mode = self._get_db_migration_mode(node)
                    db_stats = analyze_database_child_page_stats(node)
                    if db_mode in ("skip", "consolidate") or db_stats["skip_child_pages"]:
                        return existing_conf_id
                    if db_mode in ("aggregated", "csv_only", "static_table"):
                        details_ext = self._lookup_external_entry(
                            [f"{node.id}__details", f"{node.id}__details__1"],
                            allowed_types=("page",),
                        )
                        if details_ext and details_ext.get("confluence_id"):
                            next_parent_id = str(details_ext["confluence_id"])
                        unmigrated_nested = []
                        for row_c in (node.children or []):
                            if self.is_empty_database_row(row_c):
                                continue
                            if self.aggregate_row_subpages:
                                agg_subs, rem_subs = self._prepare_row_subpage_aggregation(row_c)
                                if agg_subs:
                                    subpages_ext = self._lookup_external_entry([f"{row_c.id}__subpages"], allowed_types=("page",))
                                    if not subpages_ext and any(
                                        not self._lookup_external_entry([s.id], allowed_types=("page", "database"))
                                        for s in agg_subs
                                    ):
                                        self._provision_row_subpage_agg_page(
                                            row_node=row_c,
                                            parent_id=next_parent_id,
                                            parent_title=(details_ext.get("title") if details_ext else None) or row_c.title,
                                            overwrite=overwrite,
                                        )
                                unmigrated_nested.extend(rem_subs)
                            else:
                                unmigrated_nested.extend(getattr(row_c, "children", None) or [])
                        if unmigrated_nested:
                            self._import_children_concurrently(
                                parent_node=node,
                                children=unmigrated_nested,
                                parent_id=next_parent_id,
                                overwrite=overwrite,
                                allow_sub_parallel=allow_sub_parallel,
                                depth=depth + 1,
                            )
                        return existing_conf_id
                    # individual mode: 個別レコード行ごとに未移行判定を継続
                    if node.children:
                        self._import_children_concurrently(
                            parent_node=node,
                            children=node.children,
                            parent_id=next_parent_id,
                            overwrite=overwrite,
                            allow_sub_parallel=allow_sub_parallel,
                            depth=depth + 1,
                        )
                    return existing_conf_id
                if node.node_type == "database_row" and self.aggregate_row_subpages:
                    agg_subs, rem_subs = self._prepare_row_subpage_aggregation(node)
                    if agg_subs:
                        subpages_ext = self._lookup_external_entry([f"{node.id}__subpages"], allowed_types=("page",))
                        if not subpages_ext and any(
                            not self._lookup_external_entry([s.id], allowed_types=("page", "database"))
                            for s in agg_subs
                        ):
                            self._provision_row_subpage_agg_page(
                                row_node=node,
                                parent_id=existing_conf_id,
                                parent_title=ext_existing.get("title") or node.title,
                                parent_url=ext_existing.get("url"),
                                overwrite=overwrite,
                            )
                    if rem_subs:
                        self._import_children_concurrently(
                            parent_node=node,
                            children=rem_subs,
                            parent_id=next_parent_id,
                            overwrite=overwrite,
                            allow_sub_parallel=allow_sub_parallel,
                            depth=depth + 1,
                        )
                    return existing_conf_id
                if node.children:
                    self._import_children_concurrently(
                        parent_node=node,
                        children=node.children,
                        parent_id=next_parent_id,
                        overwrite=overwrite,
                        allow_sub_parallel=allow_sub_parallel,
                        depth=depth + 1,
                    )
                return existing_conf_id

        # レジューム判定: 既にPass 1完了済みノードの場合はConfluence作成をスキップ
        if self.checkpoint and self.checkpoint.is_pass1_done(node.id):
            cached = self.checkpoint.get_node_info(node.id)
            confluence_page_id = cached["confluence_id"]
            saved_title = cached.get("title") or node.title

            # Confluenceサーバー上に実在するか確認 (verify_resume_remote=False 時はチェックポイントを信頼してAPI確認を省略)
            if self.verify_resume_remote:
                if node.id in self._verified_resume_remote:
                    remote_item = {"id": confluence_page_id} if self._verified_resume_remote[node.id] else None
                else:
                    remote_item = (
                        self.client.get_database_by_id(confluence_page_id)
                        if node.node_type == "database"
                        else self.client.get_page_by_id(confluence_page_id)
                    )
            else:
                remote_item = {"id": confluence_page_id}
            if not remote_item:
                logger.warning(
                    f"[RESUME] Cached Confluence ID {confluence_page_id} for [{node.title}] (Node ID: {node.id}) "
                    f"does not exist on Confluence server. Unmarking checkpoint and re-creating..."
                )
                self.checkpoint.unmark_pass1(node.id)
            else:
                node.title = saved_title
                with self._lock:
                    self._reserved_titles.add(saved_title)
                    self._node_to_title[node.id] = saved_title
                    self._set_id_to_title_variants(node.id, saved_title)
                confluence_url = cached.get("url", f"{self._web_base_url()}/spaces/{self.space_key}/pages/{confluence_page_id}")
                logger.info(f"[RESUME] Skipping creation for [{node.title}] (already migrated to ID {confluence_page_id})")
                if self.dashboard:
                    self.dashboard.record_pass1_skip(node.title)

                cp_wrapper = self.checkpoint.get_node_info(f"{node.id}__wrapper") if node.node_type == "database" else None
                with self._lock:
                    self.migration_map[node.id] = {
                        "confluence_id": confluence_page_id,
                        "title": saved_title,
                        "url": confluence_url,
                        "node_type": node.node_type,
                    }
                    if "views" in cached:
                        self.migration_map[node.id]["views"] = cached["views"]
                    if "views_info" in cached:
                        self.migration_map[node.id]["views_info"] = cached["views_info"]
                    if cp_wrapper and cp_wrapper.get("confluence_id"):
                        w_cid = str(cp_wrapper["confluence_id"])
                        w_title = str(cp_wrapper.get("title") or saved_title)
                        self.migration_map[node.id]["wrapper_page_id"] = w_cid
                        self.migration_map[f"{node.id}__wrapper"] = {
                            "confluence_id": w_cid,
                            "title": w_title,
                            "url": cp_wrapper.get("url") or "",
                            "node_type": "page",
                        }
                        self._reserved_titles.add(w_title)
                        self._node_to_title[f"{node.id}__wrapper"] = w_title
                        self._shell_created_claims[normalize_notion_id(f"{node.id}__wrapper")] = w_cid

                if node.node_type == "database":
                    resume_db_web_url = f"{self._web_base_url()}/spaces/{self.space_key}/database/{confluence_page_id}"
                    for child in node.children:
                        child.parent_db_title = node.title
                        child.parent_db_url = resume_db_web_url

                if node.node_type == "database" and analyze_database_child_page_stats(node)["skip_child_pages"]:
                    node._skipped_row_child_pages = True
                    self._register_skipped_db_rows(node, confluence_url)
                elif node.node_type == "database" and self._is_aggregated_db(node):
                    node._aggregated_mode = True
                    self._register_skipped_db_rows(node, confluence_url, skip_only_bodyless=True)
                    body_children = []
                    nested_children_by_row: List[Tuple[PageNode, List[PageNode]]] = []
                    for c in (node.children or []):
                        if self.is_empty_database_row(c):
                            continue
                        agg_subs, rem_subs = self._prepare_row_subpage_aggregation(c)
                        if database_row_has_substantive_body(c) or agg_subs:
                            body_children.append(c)
                        if rem_subs:
                            nested_children_by_row.append((c, rem_subs))
                    agg_pages_meta = self._provision_aggregated_detail_pages(
                        db_node=node,
                        body_children=body_children,
                        parent_id=confluence_page_id,
                        overwrite=overwrite,
                        is_resume=True,
                    )
                    if agg_pages_meta:
                        first_agg = agg_pages_meta[0]
                        with self._lock:
                            self.migration_map[node.id]["aggregated_detail_page_id"] = first_agg["confluence_id"]
                            self.migration_map[node.id]["aggregated_detail_page_title"] = first_agg["title"]
                            self.migration_map[node.id]["aggregated_detail_page_url"] = first_agg["url"]
                            self.migration_map[node.id]["aggregated_detail_pages"] = agg_pages_meta
                        row_to_agg_page_id: Dict[str, str] = {}
                        for pm in agg_pages_meta:
                            pm_cid = str(pm.get("confluence_id") or "")
                            for rid in (pm.get("row_ids") or []):
                                if pm_cid:
                                    row_to_agg_page_id[rid] = pm_cid
                        if nested_children_by_row:
                            grouped_nested: Dict[Optional[str], List[PageNode]] = {}
                            for row_c, rem_subs in nested_children_by_row:
                                target_pid = row_to_agg_page_id.get(row_c.id) or first_agg["confluence_id"]
                                if row_to_agg_page_id.get(row_c.id):
                                    setattr(row_c, "_aggregated_detail_page_id", row_to_agg_page_id[row_c.id])
                                grouped_nested.setdefault(target_pid, []).extend(rem_subs)
                            for target_pid, group_children in grouped_nested.items():
                                self._import_children_concurrently(
                                    parent_node=node,
                                    children=group_children,
                                    parent_id=target_pid,
                                    overwrite=overwrite,
                                    allow_sub_parallel=allow_sub_parallel,
                                    depth=depth + 1,
                                )
                elif node.node_type == "database_row" and self.aggregate_row_subpages:
                    agg_subs, rem_subs = self._prepare_row_subpage_aggregation(node)
                    if agg_subs:
                        self._provision_row_subpage_agg_page(
                            row_node=node,
                            parent_id=confluence_page_id,
                            parent_title=saved_title,
                            parent_url=confluence_url,
                            overwrite=overwrite,
                            is_resume=True,
                        )
                    if rem_subs:
                        self._import_children_concurrently(
                            parent_node=node,
                            children=rem_subs,
                            parent_id=confluence_page_id,
                            overwrite=overwrite,
                            allow_sub_parallel=allow_sub_parallel,
                            depth=depth + 1,
                        )
                elif node.children:
                    self._import_children_concurrently(
                        parent_node=node,
                        children=node.children,
                        parent_id=confluence_page_id,
                        overwrite=overwrite,
                        allow_sub_parallel=allow_sub_parallel,
                        depth=depth + 1,
                    )
                return confluence_page_id

        if self.dashboard:
            self.dashboard.set_worker_busy(node.title, node_type=node.node_type)

        if getattr(node, "id", None) and getattr(node, "title", None) is not None:
            with self._lock:
                self._raw_titles_by_id.setdefault(node.id, str(node.title))

        if node.node_type == "database":
            if self._backfill_active:
                _bf_norm = normalize_notion_id(getattr(node, "id", "") or "")
                if _bf_norm:
                    with self._backfill_lock:
                        if _bf_norm in self._backfill_pending_ids and _bf_norm not in self._backfill_ready_ids:
                            self._backfill_deferred_dbs[_bf_norm] = (node, parent_id, overwrite, allow_sub_parallel, depth)
                            logger.info(
                                f"[Step 2 Backfill] Deferring DB [{node.title}] ({node.id}) until background Notion API backfill finishes."
                            )
                            return None
            db_mode = self._get_db_migration_mode(node)
            if db_mode == "skip":
                logger.info(f"[DB Triage] Skipping database [{node.title}] (ID: {node.id}) as requested (mode=skip).")
                return None
            if db_mode == "consolidate":
                logger.info(
                    f"[DB Triage] Consolidating database [{node.title}] (ID: {node.id}) into target DB "
                    f"(skipping duplicate DB creation; references will become default view embeds)."
                )
                return None
            if db_mode in ("csv_only", "static_table"):
                return self._import_database_as_csv_page(
                    node=node,
                    parent_id=parent_id,
                    overwrite=overwrite,
                    allow_sub_parallel=allow_sub_parallel,
                    render_mode=db_mode,
                )

            db_props = getattr(node, "properties", None) or {}
            db_desc = str(db_props.get("_db_description") or "").strip()
            has_explicit_icon = bool(db_props.get("_db_has_explicit_icon")) or (
                bool(getattr(node, "icon", None)) and node.icon != "🗄️"
            )
            has_db_header_meta = bool(db_desc or getattr(node, "cover", None) or has_explicit_icon)

            wrapper_page_id: Optional[str] = None
            wrapper_title: Optional[str] = None
            wrapper_url: Optional[str] = None
            db_parent_id = parent_id
            db_base_title = node.title
            if has_db_header_meta:
                wrapper_node_id = f"{node.id}__wrapper"
                norm_wrapper_nid = normalize_notion_id(wrapper_node_id) or wrapper_node_id
                cp_existing_wrapper = (
                    self.checkpoint.get_node_info(wrapper_node_id)
                    if self.checkpoint and (
                        self.checkpoint.is_pass1_done(wrapper_node_id)
                        or self.checkpoint.is_shell_created(wrapper_node_id)
                    )
                    else None
                )
                if cp_existing_wrapper and cp_existing_wrapper.get("confluence_id"):
                    wrapper_page_id = str(cp_existing_wrapper["confluence_id"])
                    wrapper_title = str(cp_existing_wrapper.get("title") or node.title)
                    wrapper_url = str(
                        cp_existing_wrapper.get("url")
                        or f"{self._web_base_url()}/spaces/{self.space_key}/pages/{wrapper_page_id}"
                    )
                    with self._lock:
                        self._reserved_titles.add(wrapper_title)
                        self._node_to_title[wrapper_node_id] = wrapper_title
                else:
                    wrapper_title, existing_wrapper = self._resolve_unique_page_title(
                        base_title=node.title,
                        notion_node_id=wrapper_node_id,
                        allow_existing_overwrite=overwrite,
                        is_database=False,
                    )
                    if existing_wrapper and overwrite:
                        wrapper_page_id = str(existing_wrapper["id"])
                        w_webui = existing_wrapper.get("_links", {}).get("webui", f"/spaces/{self.space_key}/pages/{wrapper_page_id}")
                        wrapper_url = f"{self._web_base_url()}{w_webui}"
                    else:
                        reused_wrapper = None
                        if overwrite:
                            w_ext = self._lookup_external_entry([wrapper_node_id], allowed_types=("page",))
                            w_cid = str((w_ext or {}).get("confluence_id") or "").strip()
                            w_space = str((w_ext or {}).get("space_key") or "").strip()
                            if not w_cid:
                                db_ext = self._lookup_external_entry([node.id], allowed_types=("database", "page"))
                                w_cid = str((db_ext or {}).get("wrapper_page_id") or "").strip()
                                w_space = str((db_ext or {}).get("space_key") or "").strip()
                            if w_cid and (not w_space or not self.space_key or w_space == self.space_key):
                                try:
                                    cand_w = self.client.get_page_by_id(w_cid)
                                    if isinstance(cand_w, dict) and cand_w.get("id") and cand_w.get("status") != "trashed":
                                        reused_wrapper = cand_w
                                except Exception as e:
                                    logger.debug(f"Registry wrapper lookup failed for {w_cid} ({wrapper_node_id}): {e}")
                        if reused_wrapper:
                            wrapper_page_id = str(reused_wrapper["id"])
                            w_webui = reused_wrapper.get("_links", {}).get("webui", f"/spaces/{self.space_key}/pages/{wrapper_page_id}")
                            wrapper_url = f"{self._web_base_url()}{w_webui}"
                            logger.info(
                                f"Reusing existing DB wrapper page from registry for [{wrapper_title}] "
                                f"(Notion ID: {wrapper_node_id}, Confluence ID: {wrapper_page_id})"
                            )
                        else:
                            wrapper_page_id, wrapper_url = self._create_or_update_page(
                                title=wrapper_title,
                                body="<p>データベースを埋め込み中...</p>",
                                parent_id=parent_id,
                                overwrite=False,
                            )
                with self._lock:
                    self._shell_created_claims[norm_wrapper_nid] = wrapper_page_id
                    self.migration_map[wrapper_node_id] = {
                        "confluence_id": wrapper_page_id,
                        "title": wrapper_title,
                        "url": wrapper_url,
                        "node_type": "page",
                    }
                    if self.checkpoint and not (cp_existing_wrapper and self.checkpoint.is_pass1_done(wrapper_node_id)):
                        self.checkpoint.record_shell_created(
                            node_id=wrapper_node_id,
                            confluence_id=wrapper_page_id,
                            title=wrapper_title,
                            url=wrapper_url,
                            node_type="page",
                        )
                self._apply_root_private_restriction(node, wrapper_page_id)
                if has_explicit_icon and node.icon:
                    self.client.set_page_emoji(wrapper_page_id, node.icon)
                if getattr(node, "cover", None):
                    self._process_cover(node, wrapper_page_id)
                with self._lock:
                    if self.checkpoint:
                        self.checkpoint.record_pass1(
                            node_id=wrapper_node_id,
                            confluence_id=wrapper_page_id,
                            title=wrapper_title,
                            url=wrapper_url,
                            node_type="page",
                        )
                db_parent_id = wrapper_page_id
                db_base_title = f"{wrapper_title} (DB)"
                if len(db_base_title) > MAX_CONFLUENCE_DB_TITLE_LEN:
                    db_base_title = f"{_truncate_confluence_title(wrapper_title, MAX_CONFLUENCE_DB_TITLE_LEN - 5)} (DB)"

            # 重複タイトル解決（同名DBが存在する場合に安全にユニークタイトルを採番）
            ext_db_entry = self._lookup_external_entry([node.id], allowed_types=("database",))
            ext_db_id = str((ext_db_entry or {}).get("confluence_id") or "").strip()
            ext_db_title = str((ext_db_entry or {}).get("title") or "").strip()
            old_agg_entries, old_sub_agg_entries = self._collect_old_aggregated_entries_for_db(node.id, ext_db_entry)
            reused_db = None
            if overwrite:
                ext_db_space = str((ext_db_entry or {}).get("space_key") or "").strip()
                if ext_db_id and (not ext_db_space or not self.space_key or ext_db_space == self.space_key):
                    try:
                        cand_db = self.client.get_database_by_id(ext_db_id)
                        if isinstance(cand_db, dict) and cand_db.get("id") and cand_db.get("status") != "trashed":
                            reused_db = cand_db
                    except Exception as e:
                        logger.debug(f"Registry database lookup failed for {ext_db_id} ({node.id}): {e}")

            existing_db = None
            if reused_db:
                remote_db_title = str(reused_db.get("title") or "").strip()
                cleaned_db_base = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", (db_base_title or "Untitled Database")).strip()
                if len(cleaned_db_base) > MAX_CONFLUENCE_DB_TITLE_LEN:
                    cleaned_db_base = _truncate_confluence_title(cleaned_db_base, MAX_CONFLUENCE_DB_TITLE_LEN)
                prefixed_db_base = (
                    _truncate_confluence_title(f"{self.title_prefix}{cleaned_db_base}", MAX_CONFLUENCE_DB_TITLE_LEN)
                    if getattr(self, "title_prefix", "") and not cleaned_db_base.startswith(self.title_prefix)
                    else cleaned_db_base
                )
                if remote_db_title and (remote_db_title == cleaned_db_base or remote_db_title == prefixed_db_base):
                    target_title = remote_db_title
                    with self._lock:
                        self._reserved_titles.add(target_title)
                        self._node_to_title[node.id] = target_title
                        self._set_id_to_title_variants(node.id, target_title)
                else:
                    target_title, existing_db = self._resolve_unique_page_title(
                        base_title=db_base_title,
                        notion_node_id=node.id,
                        allow_existing_overwrite=overwrite,
                        is_database=True,
                    )
                node.title = target_title
            else:
                target_title, existing_db = self._resolve_unique_page_title(
                    base_title=db_base_title,
                    notion_node_id=node.id,
                    allow_existing_overwrite=overwrite,
                    is_database=True,
                )
                node.title = target_title

            # Confluence Databases (type: database) をネイティブ作成
            legacy_page = self.client.get_page_by_title(
                space_key=self.space_key,
                title=node.title,
            )
            if legacy_page and overwrite:
                # 既存ページが今回のマイグレーションツリーのアクティブノードに割り当てられている場合は絶対に削除しない
                with self._lock:
                    is_active_page = any(
                        str(minfo.get("confluence_id")) == str(legacy_page.get("id"))
                        for minfo in list(self.migration_map.values())
                    )
                if not is_active_page:
                    logger.info(f"Removing unmapped legacy page for database overwrite: [{node.title}] (ID: {legacy_page['id']})")
                    self.client.delete_page(legacy_page["id"])
                else:
                    logger.warning(f"Protected active migrated page [{node.title}] (ID: {legacy_page['id']}) from database deletion.")

            deleted_old_db_ids: List[str] = []
            if reused_db and overwrite:
                reused_db_id = str(reused_db["id"])
                logger.info(f"Removing existing Confluence Database from registry for fresh recreation: [{node.title}] (ID: {reused_db_id})")
                self.client.delete_database(reused_db_id)
                deleted_old_db_ids.append(reused_db_id)
                if existing_db and str(existing_db.get("id")) == reused_db_id:
                    existing_db = None

            if existing_db and overwrite:
                old_ex_id = str(existing_db["id"])
                logger.info(f"Removing existing Confluence Database for fresh recreation: [{node.title}] (ID: {old_ex_id})")
                self.client.delete_database(old_ex_id)
                if old_ex_id not in deleted_old_db_ids:
                    deleted_old_db_ids.append(old_ex_id)
                existing_db = None

            existing_db_url = (
                f"{self._web_base_url()}/spaces/{self.space_key}/database/{existing_db['id']}"
                if existing_db else None
            )

            db_stats = analyze_database_child_page_stats(node)
            skip_row_pages = bool(db_stats["skip_child_pages"])
            is_individual_mode = (not skip_row_pages) and (db_mode == "individual")
            is_aggregated_mode = (not skip_row_pages) and (db_mode == "aggregated")
            use_text_title = skip_row_pages or is_aggregated_mode
            node._skipped_row_child_pages = skip_row_pages
            node._aggregated_mode = is_aggregated_mode

            # 1. 子ページまたは1ページ集約詳細ページを作成してリンクURLとIDを確定
            child_link_map = {}
            unmigrated_children = []
            deferred_individual_shells: List[Tuple[PageNode, str, str, str, List[PageNode]]] = []
            deferred_shell_ids: Set[str] = set()
            agg_page_id: Optional[str] = None
            agg_page_title: Optional[str] = None
            agg_page_url: Optional[str] = None
            nested_child_target_parents: Dict[str, str] = {}
            if skip_row_pages:
                logger.info(
                    f"Skipping row child page creation for database [{node.title}] (ID: {node.id}) "
                    f"(0/{db_stats['total_rows']} rows have substantive body -> title column uses 'text')."
                )
            elif is_aggregated_mode:
                body_children = []
                nested_children_by_row: List[Tuple[PageNode, List[PageNode]]] = []
                for c in (node.children or []):
                    if self.is_empty_database_row(c):
                        continue
                    agg_subs, rem_subs = self._prepare_row_subpage_aggregation(c)
                    if database_row_has_substantive_body(c) or agg_subs:
                        body_children.append(c)
                    if rem_subs:
                        nested_children_by_row.append((c, rem_subs))
                logger.info(
                    f"Aggregated mode DB [{node.title}] (ID: {node.id}) ({len(body_children)}/{db_stats['total_rows']} rows with body): "
                    f"creating detail page(s) with 'text' key column and hidden 'hyperlink' column."
                )
                agg_pages_meta = self._provision_aggregated_detail_pages(
                    db_node=node,
                    body_children=body_children,
                    parent_id=parent_id,
                    overwrite=overwrite,
                    child_link_map=child_link_map,
                    depth=depth,
                )
                if self.dashboard:
                    self.dashboard.set_worker_busy(node.title, node_type="database")
                row_to_agg_page_id: Dict[str, str] = {}
                if agg_pages_meta:
                    first_agg = agg_pages_meta[0]
                    agg_page_id = first_agg["confluence_id"]
                    agg_page_title = first_agg["title"]
                    agg_page_url = first_agg["url"]
                    for pm in agg_pages_meta:
                        pm_cid = str(pm.get("confluence_id") or "")
                        for rid in (pm.get("row_ids") or []):
                            if pm_cid:
                                row_to_agg_page_id[rid] = pm_cid
                if nested_children_by_row:
                    grouped_nested: Dict[Optional[str], List[PageNode]] = {}
                    for row_c, rem_subs in nested_children_by_row:
                        target_pid = row_to_agg_page_id.get(row_c.id) or agg_page_id or parent_id
                        if row_to_agg_page_id.get(row_c.id):
                            setattr(row_c, "_aggregated_detail_page_id", row_to_agg_page_id[row_c.id])
                        grouped_nested.setdefault(target_pid, []).extend(rem_subs)
                    for target_pid, group_children in grouped_nested.items():
                        self._import_children_concurrently(
                            parent_node=node,
                            children=group_children,
                            parent_id=target_pid,
                            overwrite=overwrite,
                            allow_sub_parallel=allow_sub_parallel,
                            depth=depth + 1,
                        )
                        if target_pid:
                            for gc in group_children:
                                gc_nid = getattr(gc, "id", "")
                                if not gc_nid:
                                    continue
                                for store in (self.migration_map, getattr(self, "external_migration_map", None) or {}):
                                    for k_cand in (gc_nid, normalize_notion_id(gc_nid), f"{gc_nid}__wrapper", f"{normalize_notion_id(gc_nid)}__wrapper"):
                                        ent = store.get(k_cand)
                                        if isinstance(ent, dict):
                                            for k_id in ("confluence_id", "wrapper_page_id"):
                                                v_id = str(ent.get(k_id) or "").strip()
                                                if v_id:
                                                    nested_child_target_parents[v_id] = str(target_pid)
            else:
                logger.info(
                    f"Individual child-page mode DB [{node.title}] ({db_stats['body_rows']}/{db_stats['total_rows']} rows with body <= {self.individual_db_child_threshold})"
                )
                for child in node.children:
                    child.parent_db_title = node.title
                    if existing_db_url:
                        child.parent_db_url = existing_db_url
                    if self.is_empty_database_row(child):
                        logger.info(f"Skipping empty database row child page: [{child.title}] (ID: {child.id})")
                        continue
                    if self.checkpoint and self.checkpoint.is_pass1_done(child.id):
                        cached = self.checkpoint.get_node_info(child.id)
                        cid = cached["confluence_id"]
                        saved_child_title = cached.get("title") or child.title
                        child.title = saved_child_title
                        with self._lock:
                            self._reserved_titles.add(saved_child_title)
                            self._node_to_title[child.id] = saved_child_title
                            self._set_id_to_title_variants(child.id, saved_child_title)
                            self.migration_map[child.id] = {
                                "confluence_id": cid,
                                "title": saved_child_title,
                                "url": cached.get("url", f"{self._web_base_url()}/spaces/{self.space_key}/pages/{cid}"),
                                "node_type": child.node_type,
                            }
                        child_link_map[child.id] = f"{self._web_base_url()}/spaces/{self.space_key}/pages/{cid}"
                    else:
                        unmigrated_children.append(child)

            if unmigrated_children:
                def _hydrate_child_task(child_node, cid, curl, ctitle, rem_children):
                    if self.cancel_manager:
                        self.cancel_manager.check_cancelled()
                    if self.dashboard:
                        self.dashboard.set_worker_busy(child_node.title, node_type="db_row")
                    try:
                        child_node.parent_db_title = node.title
                        self._hydrate_page_content(
                            node=child_node,
                            confluence_page_id=cid,
                            confluence_url=curl,
                            target_title=ctitle,
                            parent_id=parent_id,
                            overwrite=overwrite,
                            remaining_children=rem_children,
                            allow_sub_parallel=False,
                        )
                        return child_node.id, cid
                    except Exception as e:
                        if not self._handle_pass1_task_error(
                            e,
                            node_id=child_node.id,
                            title=child_node.title,
                            node_type="database_row",
                            err_msg=f"Failed to hydrate database row page [{child_node.title}] for database [{node.title}]: {e}",
                        ):
                            raise
                        return child_node.id, ""
                    finally:
                        if self.dashboard:
                            self.dashboard.set_worker_idle()

                def _migrate_child_task(child_node):
                    if self.cancel_manager:
                        self.cancel_manager.check_cancelled()
                    if self.dashboard:
                        self.dashboard.set_worker_busy(child_node.title, node_type="db_row")
                    try:
                        child_node.parent_db_title = node.title
                        cid = self._import_node_recursive(
                            child_node,
                            parent_id=parent_id,
                            overwrite=overwrite,
                            allow_sub_parallel=False,
                        )
                        return child_node.id, cid
                    except Exception as e:
                        if not self._handle_pass1_task_error(
                            e,
                            node_id=child_node.id,
                            title=child_node.title,
                            node_type="database_row",
                            err_msg=f"Failed to create database row page [{child_node.title}] for database [{node.title}]: {e}",
                        ):
                            raise
                        return child_node.id, ""
                    finally:
                        if self.dashboard:
                            self.dashboard.set_worker_idle()

                if self.page_workers > 1 and len(unmigrated_children) > 1:
                    # 1. 親ロック競合 (409 Conflict) 回避のため、空ページ枠作成（または既存ID確定）のみを逐次先行させる
                    shell_items = []
                    try:
                        for idx, c in enumerate(unmigrated_children, 1):
                            if self.cancel_manager:
                                self.cancel_manager.check_cancelled()
                            if self.dashboard:
                                self.dashboard.set_worker_busy(
                                    f"DB子枠作成({idx}/{len(unmigrated_children)}): {node.title}",
                                    node_type="shell",
                                )
                            c.parent_db_title = node.title
                            if getattr(c, "id", None) and getattr(c, "title", None) is not None:
                                with self._lock:
                                    self._raw_titles_by_id.setdefault(c.id, str(c.title))
                            cid, curl, ctitle, rem_children = self._provision_page_shell(
                                node=c,
                                parent_id=parent_id,
                                overwrite=overwrite,
                                record_shell=True,
                            )
                            child_link_map[c.id] = f"{self._web_base_url()}/spaces/{self.space_key}/pages/{cid}"
                            shell_items.append((c, cid, curl, ctitle, rem_children))
                    finally:
                        if self.dashboard:
                            self.dashboard.set_worker_busy(node.title, node_type="database")

                    if self._pass1_scheduler is not None:
                        # 2. グローバル優先度スケジューラ有効時は、DB作成を先行させ、中身更新はスケジューラへ委譲してワーカーを待たせない
                        deferred_individual_shells = shell_items
                        deferred_shell_ids = {c.id for c, _, _, _, _ in shell_items}
                    else:
                        # スケジューラ未使用時（単体呼び出し等）はローカルプールで中身更新を実行
                        row_workers = min(self.page_workers, len(shell_items))
                        if self.dashboard:
                            self.dashboard.set_main_task(
                                f"Pass 1: DB子レコード中身並行更新中 (DB: [{node.title}], {len(shell_items)} 件)"
                            )
                        logger.info(
                            f"Concurrently hydrating {len(shell_items)} individual DB row detail page(s) "
                            f"for [{node.title}] with {row_workers} worker(s)..."
                        )
                        ordered_shell_items = sorted(
                            shell_items,
                            key=lambda it: self._attachment_sort_key(it[0], has_shell=True),
                        )
                        with concurrent.futures.ThreadPoolExecutor(max_workers=row_workers) as executor:
                            futs = [
                                executor.submit(_hydrate_child_task, c, cid, curl, ctitle, rem_children)
                                for c, cid, curl, ctitle, rem_children in ordered_shell_items
                            ]
                            for fut in concurrent.futures.as_completed(futs):
                                fut.result()
                else:
                    # 1件のみまたは単一ワーカー時は逐次作成
                    if self.dashboard:
                        self.dashboard.set_main_task(f"Pass 1: DB子レコード作成中 (DB: [{node.title}], {len(unmigrated_children)} 件)")
                    for c in unmigrated_children:
                        chid, cid = _migrate_child_task(c)
                        if cid:
                            child_link_map[chid] = f"{self._web_base_url()}/spaces/{self.space_key}/pages/{cid}"

            def _enqueue_deferred_individual_shells(
                shells: List[Tuple[PageNode, str, str, str, List[PageNode]]],
                target_parent_id: Optional[str],
                db_web_url_val: Optional[str] = None,
                entry_map: Optional[Dict[str, str]] = None,
                pending_ids: Optional[List[str]] = None,
            ) -> None:
                sched = self._pass1_scheduler
                if not sched or not shells:
                    return
                ordered_shells = sorted(
                    shells,
                    key=lambda item: self._attachment_sort_key(item[0], has_shell=True),
                )
                for c_row, cid, curl, ctitle, rem_children in ordered_shells:
                    c_row.parent_db_title = node.title
                    if db_web_url_val:
                        c_row.parent_db_url = db_web_url_val
                    if entry_map is not None:
                        if cid in entry_map:
                            c_row.entry_id = entry_map[cid]
                        elif pending_ids is not None:
                            pending_ids.append(c_row.id)

                    def _make_row_task(
                        rc=c_row, rcid=cid, rcurl=curl, rctitle=ctitle, rrem=rem_children
                    ):
                        def _task():
                            try:
                                self._hydrate_page_content(
                                    node=rc,
                                    confluence_page_id=rcid,
                                    confluence_url=rcurl,
                                    target_title=rctitle,
                                    parent_id=target_parent_id,
                                    overwrite=overwrite,
                                    remaining_children=rrem,
                                    allow_sub_parallel=True,
                                    depth=depth + 1,
                                )
                            except Exception as exc:
                                if not self._handle_pass1_task_error(
                                    exc,
                                    node_id=rc.id,
                                    title=rc.title,
                                    node_type="database_row",
                                    err_msg=f"Failed to hydrate database row page [{rc.title}] for database [{node.title}]: {exc}",
                                ):
                                    raise
                        return _task

                    sub_att, dir_att, peak_att, w = self._get_node_attachment_metrics(c_row)
                    if not sched.submit(
                        _make_row_task(),
                        depth=depth + 1,
                        weight=w,
                        label=c_row.title,
                        node_type="db_row",
                        attachment_count=sub_att,
                        direct_attachment_count=dir_att,
                        peak_attachment_count=peak_att,
                        has_shell=True,
                    ):
                        break

            overflow_extra_views: List[Dict[str, Any]] = []
            created_as_fallback_page = False
            csv_body = ""
            created_data_rows = 0
            total_data_rows = 0
            if existing_db:
                logger.info(f"Reusing existing Confluence Database: [{node.title}] (ID: {existing_db['id']})")
                confluence_page_id = existing_db["id"]
                webui = existing_db.get("_links", {}).get("webui", f"/spaces/{self.space_key}/database/{confluence_page_id}")
                confluence_url = f"{self._web_base_url()}{webui}"
            else:
                # 2. Confluence Database 用の構造化CSVを生成
                extra_views_for_create: List[Dict[str, Any]] = []
                for c_title in (getattr(node, "_consolidated_source_titles", None) or []):
                    extra_views_for_create.append({"name": c_title, "layout": "table"})
                has_api_views_cfg = bool(node.properties.get("views_config")) and not getattr(self.client, "_database_put_unsupported", False)
                if not has_api_views_cfg:
                    db_req_for_create = getattr(self, "_db_view_requirements", {}).get(node.id.replace("-", "").lower(), {})
                    if db_req_for_create.get("needs_gallery"):
                        extra_views_for_create.append({"name": "ギャラリービュー", "layout": "gallery"})
                    for ev in (db_req_for_create.get("embedded_views") or []):
                        if isinstance(ev, dict) and ev.get("name"):
                            extra_views_for_create.append(ev)

                dedup_extra_views: List[Dict[str, Any]] = []
                seen_ev_names = {"すべてのデータ"}
                for ev in extra_views_for_create:
                    ev_name = str(ev.get("name") or "").strip()
                    if not ev_name or ev_name in seen_ev_names:
                        continue
                    seen_ev_names.add(ev_name)
                    dedup_extra_views.append(ev)

                max_extra_on_create = max(0, MAX_CONFLUENCE_DB_CREATE_VIEWS - 1)
                post_extra_views = dedup_extra_views[:max_extra_on_create]
                overflow_extra_views = dedup_extra_views[max_extra_on_create:]
                if overflow_extra_views:
                    logger.info(
                        f"Database [{node.title}] has {1 + len(dedup_extra_views)} views "
                        f"(> {MAX_CONFLUENCE_DB_CREATE_VIEWS} create limit); "
                        f"creating first {MAX_CONFLUENCE_DB_CREATE_VIEWS} at POST and {len(overflow_extra_views)} via PUT API."
                    )

                csv_kwargs: Dict[str, Any] = {
                    "use_text_title": use_text_title,
                    "add_hidden_link_col": is_aggregated_mode,
                }
                if post_extra_views:
                    csv_kwargs["extra_views"] = post_extra_views
                csv_body = self.converter.generate_database_csv(
                    node,
                    child_link_map,
                    **csv_kwargs,
                )
                db_max_cells = self._get_db_max_create_cells(node)
                create_csv_body, overflow_plain_csv, total_data_rows = _split_database_csv_for_row_limit(
                    csv_body,
                    max_rows=MAX_CONFLUENCE_DB_CREATE_ROWS,
                    max_cells=db_max_cells,
                )
                remaining_data_rows = max(0, len(overflow_plain_csv.splitlines()) - 1) if overflow_plain_csv else 0
                created_data_rows = max(0, total_data_rows - remaining_data_rows)

                # 3. Confluence Database を新規作成
                space_id = self._resolve_space_id_with_recovery()
                if overflow_plain_csv:
                    logger.warning(
                        f"Database [{node.title}] has {total_data_rows} rows (split at {created_data_rows} rows; "
                        f"limit: {MAX_CONFLUENCE_DB_CREATE_ROWS} rows / {db_max_cells} cells). "
                        f"Creating DB with first {created_data_rows} rows and attaching remaining {remaining_data_rows} rows CSV."
                    )
                logger.info(f"Creating native Confluence Database: [{node.title}] (ID: {node.id}) under parent {db_parent_id}")
                try:
                    db_res = None
                    orig_db_title = node.title
                    for _db_dup_try in range(8):
                        try:
                            with self._get_parent_lock(db_parent_id):
                                db_res = self.client.create_database(
                                    space_id=space_id,
                                    title=node.title,
                                    parent_id=db_parent_id,
                                    csv_body=create_csv_body,
                                )
                            break
                        except Exception as db_err:
                            db_err_l = str(db_err).lower()
                            has_explicit_dup = (
                                "already exists" in db_err_l
                                or "duplicate" in db_err_l
                                or "unique" in db_err_l
                                or "same title" in db_err_l
                                or "title already" in db_err_l
                                or "already in use" in db_err_l
                            )
                            is_non_dup_err = (not has_explicit_dup) and any(
                                kw in db_err_l
                                for kw in (
                                    "length",
                                    "character",
                                    "too long",
                                    "longer than",
                                    "shorter than",
                                    "less than",
                                    "at most",
                                    "maximum",
                                    "maxlength",
                                    "exceed",
                                    "empty",
                                    "required",
                                    "invalid",
                                    "bad request",
                                )
                            )
                            is_dup_err = (not is_non_dup_err) and (
                                has_explicit_dup
                                or "conflict" in db_err_l
                                or ("409" in db_err_l and "title" in db_err_l)
                            )
                            if is_dup_err and _db_dup_try < 7:
                                with self._lock:
                                    self._reserved_titles.add(node.title)
                                    self._node_to_title.pop(node.id, None)
                                if _db_dup_try >= 1:
                                    # 検索インデックスの遅延等で再衝突する場合は最初から8桁Notion IDで確実に一意化
                                    short_nid = re.sub(r"[^0-9a-fA-F]", "", str(node.id or ""))[:8].lower() or uuid.uuid4().hex[:8]
                                    raw_db_base = orig_db_title or "Untitled Database"
                                    dedup_db_base = re.sub(
                                        rf"\s+\({re.escape(short_nid)}(?:-\d+)?\)$",
                                        "",
                                        raw_db_base,
                                        flags=re.IGNORECASE,
                                    ).strip() or raw_db_base
                                    suffix_tag = f" ({short_nid})" if _db_dup_try == 1 else f" ({short_nid}-{_db_dup_try})"
                                    base_trim = dedup_db_base[: max(1, MAX_CONFLUENCE_DB_TITLE_LEN - len(suffix_tag))].strip()
                                    cand_title = f"{base_trim}{suffix_tag}"[:MAX_CONFLUENCE_DB_TITLE_LEN]
                                    new_db_title, _ = self._resolve_unique_page_title(
                                        base_title=cand_title,
                                        notion_node_id=node.id,
                                        allow_existing_overwrite=False,
                                        is_database=True,
                                    )
                                else:
                                    new_db_title, _ = self._resolve_unique_page_title(
                                        base_title=orig_db_title,
                                        notion_node_id=node.id,
                                        allow_existing_overwrite=False,
                                        is_database=True,
                                    )
                                logger.warning(
                                    f"Confluence rejected duplicate database title [{node.title}] ({db_err}); "
                                    f"retrying with [{new_db_title}]."
                                )
                                node.title = new_db_title
                                continue
                            raise
                    confluence_page_id = db_res["id"]
                    webui = db_res.get("_links", {}).get("webui", f"/spaces/{self.space_key}/database/{confluence_page_id}")
                    confluence_url = f"{self._web_base_url()}{webui}"
                    logger.info(
                        f"Created native Confluence Database: [{node.title}] "
                        f"(Confluence ID: {confluence_page_id}, Notion ID: {node.id}, Parent: {db_parent_id})"
                    )
                    if overflow_plain_csv:
                        safe_db_name = re.sub(r'[\\/:*?"<>|]+', "_", (node.title or "database")).strip() or "database"
                        csv_filename = f"{safe_db_name}_webui_import_remaining_{remaining_data_rows}rows.csv"
                        csv_bytes = overflow_plain_csv.encode("utf-8")
                        os.makedirs("reports", exist_ok=True)
                        local_csv_path = os.path.join("reports", csv_filename)
                        with open(local_csv_path, "wb") as lf:
                            lf.write(csv_bytes)
                        target_att_page_id = wrapper_page_id or parent_id or agg_page_id
                        notice_db_titles = list(dict.fromkeys(
                            t for t in (node.title, orig_db_title, ext_db_title) if t
                        ))
                        attached_ok = False
                        if target_att_page_id:
                            try:
                                att_res = self.client.upload_attachment(
                                    target_att_page_id,
                                    csv_filename,
                                    csv_bytes,
                                    mime_type="text/csv",
                                )
                                attached_ok = bool(att_res)
                            except Exception as att_err:
                                logger.warning(f"Failed to attach WebUI import CSV [{csv_filename}] to page {target_att_page_id}: {att_err}")
                        if attached_ok:
                            self._cleanup_old_db_overflow_csv_attachments(
                                str(target_att_page_id),
                                notice_db_titles,
                                keep_filename=csv_filename,
                            )
                            with self._lock:
                                cur_notices = [
                                    n for n in self._pending_db_csv_notices.get(str(target_att_page_id), [])
                                    if n.get("db_title") != node.title
                                ]
                                cur_notices.append(
                                    {
                                        "db_title": node.title,
                                        "db_titles": notice_db_titles,
                                        "filename": csv_filename,
                                        "rows": total_data_rows,
                                        "created_rows": created_data_rows,
                                        "remaining_rows": remaining_data_rows,
                                        "max_cells": db_max_cells,
                                    }
                                )
                                self._pending_db_csv_notices[str(target_att_page_id)] = cur_notices
                            target_page_url = f"{self._web_base_url()}/spaces/{self.space_key}/pages/{target_att_page_id}"
                            msg = (
                                f"Database [{node.title}] ({total_data_rows} rows, API limit {MAX_CONFLUENCE_DB_CREATE_ROWS} rows / {db_max_cells} cells): "
                                f"created DB with first {created_data_rows} rows (ID: {confluence_page_id}), "
                                f"attached remaining {remaining_data_rows} rows CSV [{csv_filename}] to {target_page_url}, "
                                f"and saved local copy at [{local_csv_path}]."
                            )
                        else:
                            msg = (
                                f"Database [{node.title}] ({total_data_rows} rows, API limit {MAX_CONFLUENCE_DB_CREATE_ROWS} rows / {db_max_cells} cells): "
                                f"created DB with first {created_data_rows} rows (ID: {confluence_page_id}) "
                                f"and saved remaining {remaining_data_rows} rows CSV locally at [{local_csv_path}]."
                            )
                        logger.warning(msg)
                        if self.telemetry:
                            self.telemetry.record_warning(msg)
                    elif overwrite and (deleted_old_db_ids or (ext_db_id and str(ext_db_id) != str(confluence_page_id))):
                        cleanup_db_titles = list(dict.fromkeys(
                            t for t in (node.title, orig_db_title, ext_db_title) if t
                        ))
                        for cand_att_pid in dict.fromkeys(str(p) for p in (wrapper_page_id, parent_id, agg_page_id) if p):
                            self._cleanup_old_db_overflow_csv_attachments(cand_att_pid, cleanup_db_titles, keep_filename=None)
                            with self._lock:
                                self._pending_db_csv_notice_removals.setdefault(cand_att_pid, []).append(
                                    {
                                        "db_title": node.title,
                                        "db_titles": cleanup_db_titles,
                                    }
                                )
                except Exception as e:
                    warn_msg = (
                        f"Failed to create native Confluence Database for [{node.title}] (ID: {node.id}) ({e}). "
                        f"Falling back to csv_only Confluence page."
                    )
                    logger.warning(warn_msg)
                    if self.telemetry:
                        self.telemetry.record_warning(warn_msg)
                    with self._lock:
                        self._reserved_titles.discard(node.title)
                        self._node_to_title.pop(node.id, None)
                    _enqueue_deferred_individual_shells(deferred_individual_shells, target_parent_id=parent_id)
                    return self._import_database_as_csv_page(
                        node,
                        parent_id=db_parent_id,
                        overwrite=overwrite,
                        allow_sub_parallel=allow_sub_parallel,
                        existing_agg_pages_meta=(agg_pages_meta if is_aggregated_mode else None),
                        skip_nested_children=True,
                    )

            if skip_row_pages:
                self._register_skipped_db_rows(node, confluence_url)
            elif is_aggregated_mode:
                self._register_skipped_db_rows(node, confluence_url, skip_only_bodyless=True)

            # プライベート移行モード（DBルート作成直後の即時ロック）
            self._apply_root_private_restriction(node, confluence_page_id)

            # 3.5. 単一選択・複数選択プロパティの設定を反映（ステータス等はsingle-select、カテゴリ等はmulti-select）
            single_props, multi_props = ([], []) if created_as_fallback_page else self.converter.get_select_field_configurations(node)
            if not created_as_fallback_page and (single_props or multi_props):
                logger.info(f"Applying select/multi-select field options for [{node.title}]: single={single_props}, multi={multi_props}")
                if self.dashboard:
                    self.dashboard.set_worker_busy(f"{node.title} (列設定)", node_type="db_fields")
                self.client.update_database_field_options(
                    confluence_page_id,
                    single_select_fields=single_props,
                    multi_select_fields=multi_props,
                )

            # 3.6. データベースの追加ビュー（Board/カンバン、Gallery/カード、Group byフィルタービュー）を自動プロビジョニング
            view_id_map: Dict[str, str] = {}
            views_info_list: List[Dict[str, Any]] = []
            recreate_ctx: Optional[Dict[str, Any]] = (
                {
                    "csv_body": csv_body,
                    "created_rows": created_data_rows,
                    "total_rows": total_data_rows,
                    "db_parent_id": db_parent_id,
                    "parent_id": parent_id,
                    "agg_page_id": agg_page_id,
                    "wrapper_page_id": wrapper_page_id,
                    "wrapper_title": wrapper_title,
                    "db_desc": db_desc,
                    "old_db_url": confluence_url,
                    "single_props": single_props,
                    "multi_props": multi_props,
                    "skip_row_pages": skip_row_pages,
                    "is_aggregated_mode": is_aggregated_mode,
                }
                if (not existing_db and not created_as_fallback_page and csv_body)
                else None
            )
            if not created_as_fallback_page and getattr(self.client, "_database_put_unsupported", False) is not True:
                if self._defer_db_view_provisioning:
                    with self._lock:
                        self._pending_db_view_tasks.append({
                            "node": node,
                            "confluence_id": confluence_page_id,
                            "overflow_extra_views": overflow_extra_views,
                            "single_props": single_props,
                            "multi_props": multi_props,
                            "recreate_ctx": recreate_ctx,
                        })
                else:
                    confluence_page_id, view_id_map, views_info_list = self._provision_database_views_for_node(
                        node=node,
                        confluence_page_id=confluence_page_id,
                        overflow_extra_views=overflow_extra_views,
                        single_props=single_props,
                        multi_props=multi_props,
                        recreate_ctx=recreate_ctx,
                    )
                    webui = f"/spaces/{self.space_key}/database/{confluence_page_id}"
                    confluence_url = f"{self._web_base_url()}{webui}"
            elif not created_as_fallback_page and getattr(self.client, "_database_put_unsupported", False) is True:
                logger.info(
                    f"Skipping post-create view provisioning/refresh for [{node.title}] "
                    f"(PUT /api/v2/databases/{{id}} unsupported on current token; using views created at POST time)."
                )

            # 4. データベースのエントリ一覧を取得し、各子ページに対応する entryId をマッピング
            pending_child_ids = []
            if not created_as_fallback_page and node.children and not skip_row_pages:
                expected = len(node.children)
                logger.info(f"Checking database [{node.title}] entries index (expecting {expected} entries, non-blocking check)...")
                entries = self.client.get_database_entries(confluence_page_id, expected_count=expected, timeout_sec=3)
                logger.info(f"Retrieved {len(entries)} indexed entries from database [{node.title}] (ID: {confluence_page_id})")
                page_to_entry_map = self._build_page_to_entry_map(entries)
                text_to_entry_map = self._build_text_key_to_entry_map(entries) if is_aggregated_mode else {}

                db_web_url = f"{self._web_base_url()}/spaces/{self.space_key}/database/{confluence_page_id}"

                indexed_children = []
                pending_children = []
                for child in node.children:
                    child.parent_db_title = node.title
                    child.parent_db_url = db_web_url
                    if child.id not in child_link_map:
                        continue
                    if child.id in deferred_shell_ids:
                        continue
                    if is_aggregated_mode:
                        eid = text_to_entry_map.get((child.title or "").strip())
                        if eid:
                            child.entry_id = eid
                        continue
                    with self._lock:
                        c_info = self.migration_map.get(child.id)
                    if c_info:
                        c_id = str(c_info["confluence_id"])
                        if c_id in page_to_entry_map:
                            indexed_children.append((child, page_to_entry_map[c_id]))
                        else:
                            pending_children.append(child)
                            pending_child_ids.append(child.id)

                if indexed_children:
                    self._embed_row_views_concurrently(indexed_children, db_web_url, confluence_page_id)

                if pending_children:
                    # 親階層の不一致（Parent hierarchy mismatch）を防ぐため、インデックス待ちの子ページも即座に親をDBに移動
                    self._reparent_pending_children_concurrently(pending_children, db_web_url, confluence_page_id)
                    logger.info(f"[Approach B] Deferred {len(pending_child_ids)} row views for database [{node.title}] (reparented; index resolve via --resume)")

                if deferred_individual_shells:
                    _enqueue_deferred_individual_shells(
                        deferred_individual_shells,
                        target_parent_id=confluence_page_id,
                        db_web_url_val=db_web_url,
                        entry_map=page_to_entry_map,
                        pending_ids=pending_child_ids,
                    )
            elif created_as_fallback_page and deferred_individual_shells:
                _enqueue_deferred_individual_shells(
                    deferred_individual_shells,
                    target_parent_id=parent_id,
                )

            if wrapper_page_id and wrapper_title:
                wrapper_parts: List[str] = []
                if db_desc:
                    desc_html = "<p>" + "<br/>".join(html.escape(ln) for ln in db_desc.splitlines()) + "</p>"
                    wrapper_parts.append(desc_html)
                wrapper_parts.append(self.converter.generate_database_view_embed(confluence_url))
                latest_w = self.client.get_page_by_id(wrapper_page_id, expand="version")
                cur_w_ver = latest_w.get("version", {}).get("number", 1) if latest_w else 1
                self.client.update_page(
                    page_id=wrapper_page_id,
                    space_key=self.space_key,
                    title=wrapper_title,
                    body="".join(wrapper_parts),
                    current_version=cur_w_ver,
                    parent_id=parent_id,
                )

            recorded_node_type = "page" if created_as_fallback_page else "database"
            recreated_old_ids = list(deleted_old_db_ids)
            if overwrite and ext_db_id and ext_db_id not in recreated_old_ids:
                recreated_old_ids.append(ext_db_id)
            with self._lock:
                for old_db_id in recreated_old_ids:
                    if old_db_id and str(old_db_id) != str(confluence_page_id):
                        self._recreated_db_id_map[str(old_db_id)] = (str(confluence_page_id), str(confluence_url))
                        norm_db_nid = normalize_notion_id(node.id)
                        if norm_db_nid:
                            self._recreated_db_notion_ids.add(norm_db_nid)
                db_map_entry = {
                    "confluence_id": confluence_page_id,
                    "title": node.title,
                    "url": confluence_url,
                    "node_type": recorded_node_type,
                    "views": view_id_map,
                    "views_info": views_info_list,
                    "pending_row_views": pending_child_ids,
                }
                if wrapper_page_id:
                    db_map_entry["wrapper_page_id"] = wrapper_page_id
                if is_aggregated_mode and agg_page_id:
                    db_map_entry["aggregated_detail_page_id"] = agg_page_id
                    db_map_entry["aggregated_detail_page_title"] = agg_page_title
                    db_map_entry["aggregated_detail_page_url"] = agg_page_url
                    if getattr(node, "_aggregated_detail_pages", None):
                        db_map_entry["aggregated_detail_pages"] = node._aggregated_detail_pages
                self.migration_map[node.id] = db_map_entry
                if self.checkpoint:
                    self.checkpoint.record_pass1(
                        node_id=node.id,
                        confluence_id=confluence_page_id,
                        title=node.title,
                        url=confluence_url,
                        node_type=recorded_node_type,
                        views=view_id_map,
                        views_info=views_info_list,
                        pending_row_views=pending_child_ids,
                    )
            is_db_recreation = overwrite and any(
                oid and str(oid) != str(confluence_page_id) for oid in recreated_old_ids
            )
            if is_db_recreation and (old_agg_entries or old_sub_agg_entries):
                new_agg_ids_set = {
                    str(pm["confluence_id"])
                    for pm in (getattr(node, "_aggregated_detail_pages", None) or [])
                    if isinstance(pm, dict) and pm.get("confluence_id")
                }
                if agg_page_id:
                    new_agg_ids_set.add(str(agg_page_id))
                self._cleanup_obsolete_aggregated_detail_pages(
                    old_agg_entries=old_agg_entries,
                    old_sub_agg_entries=old_sub_agg_entries,
                    new_agg_ids=new_agg_ids_set,
                    current_db_id=str(confluence_page_id),
                    wrapper_page_id=str(wrapper_page_id) if wrapper_page_id else None,
                    parent_id=str(parent_id) if parent_id else None,
                    safe_reparent_id=str(agg_page_id or parent_id or "") or None,
                    child_target_parent_map=nested_child_target_parents or None,
                )
            if self.dashboard:
                self.dashboard.record_pass1_done(node.title, node_type="database")
            return confluence_page_id

        confluence_page_id, confluence_url, target_title, remaining_children = self._provision_page_shell(
            node=node,
            parent_id=parent_id,
            overwrite=overwrite,
        )
        return self._hydrate_page_content(
            node=node,
            confluence_page_id=confluence_page_id,
            confluence_url=confluence_url,
            target_title=target_title,
            parent_id=parent_id,
            overwrite=overwrite,
            remaining_children=remaining_children,
            allow_sub_parallel=allow_sub_parallel,
            depth=depth,
        )

    def _provision_page_shell(
        self,
        node: PageNode,
        parent_id: Optional[str],
        overwrite: bool,
        record_shell: bool = False,
    ) -> Tuple[str, str, str, List[PageNode]]:
        """ページ枠（Confluence page_id・タイトル）を確定し、必要に応じ shell_created 状態をチェックポイントに記録する。"""
        if node.node_type == "database_row" and self.aggregate_row_subpages:
            _, remaining_children = self._prepare_row_subpage_aggregation(node)
        else:
            remaining_children = node.children

        if self.checkpoint and self.checkpoint.is_shell_created(node.id) is True:
            cached = self.checkpoint.get_node_info(node.id) or {}
            confluence_page_id = str(cached["confluence_id"])
            target_title = str(cached.get("title") or node.title)
            node.title = target_title
            with self._lock:
                self._reserved_titles.add(target_title)
                self._node_to_title[node.id] = target_title
                norm_nid = normalize_notion_id(node.id) or node.id
                self._shell_created_claims[norm_nid] = confluence_page_id
                self._set_id_to_title_variants(node.id, target_title)
            confluence_url = str(
                cached.get("url") or f"{self._web_base_url()}/spaces/{self.space_key}/pages/{confluence_page_id}"
            )
            logger.info(
                f"Resuming from shell_created checkpoint for [{target_title}] (Confluence ID: {confluence_page_id})"
            )
            return confluence_page_id, confluence_url, target_title, remaining_children

        reused_page = None
        if overwrite:
            ext_entry = self._lookup_external_entry(
                [node.id],
                allowed_types=("page", "database_row"),
            )
            if ext_entry and self._is_aggregated_registry_entry(ext_entry):
                logger.debug(
                    f"Skipping registry page reuse for aggregated entry [{node.title}] "
                    f"(ID: {node.id}, aggregation page ID: {ext_entry.get('confluence_id')})"
                )
                ext_entry = None
            ext_conf_id = str((ext_entry or {}).get("confluence_id") or "").strip()
            ext_space = str((ext_entry or {}).get("space_key") or "").strip()
            if ext_conf_id and (not ext_space or not self.space_key or ext_space == self.space_key):
                try:
                    cand_remote = self.client.get_page_by_id(ext_conf_id)
                    if isinstance(cand_remote, dict) and cand_remote.get("id") and cand_remote.get("status") != "trashed":
                        reused_page = cand_remote
                except Exception as e:
                    logger.debug(f"Registry page lookup failed for {ext_conf_id} ({node.id}): {e}")

        if reused_page:
            confluence_page_id = str(reused_page["id"])
            confluence_url = f"{self._web_base_url()}/spaces/{self.space_key}/pages/{confluence_page_id}"
            remote_title = str(reused_page.get("title") or "").strip()
            cleaned_node_title = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", (node.title or "Untitled")).strip()
            prefixed_node_title = (
                f"{self.title_prefix}{cleaned_node_title}"
                if getattr(self, "title_prefix", "") and not cleaned_node_title.startswith(self.title_prefix)
                else cleaned_node_title
            )
            if remote_title and (remote_title == cleaned_node_title or remote_title == prefixed_node_title):
                target_title = remote_title
                with self._lock:
                    self._reserved_titles.add(target_title)
                    self._node_to_title[node.id] = target_title
                    norm_nid = normalize_notion_id(node.id) or node.id
                    self._shell_created_claims[norm_nid] = confluence_page_id
                    self._set_id_to_title_variants(node.id, target_title)
            else:
                target_title, _ = self._resolve_unique_page_title(
                    base_title=node.title,
                    notion_node_id=node.id,
                    allow_existing_overwrite=overwrite,
                )
                with self._lock:
                    norm_nid = normalize_notion_id(node.id) or node.id
                    self._shell_created_claims[norm_nid] = confluence_page_id
            node.title = target_title
            logger.info(
                f"Reusing existing Confluence page from registry for [{target_title}] "
                f"(Notion ID: {node.id}, Confluence ID: {confluence_page_id})"
            )
            self._apply_root_private_restriction(node, confluence_page_id)
        else:
            target_title, existing_page = self._resolve_unique_page_title(
                base_title=node.title,
                notion_node_id=node.id,
                allow_existing_overwrite=overwrite,
            )
            node.title = target_title

            if existing_page and overwrite:
                confluence_page_id = str(existing_page["id"])
                confluence_url = f"{self._web_base_url()}/spaces/{self.space_key}/pages/{confluence_page_id}"
                self._apply_root_private_restriction(node, confluence_page_id)
            else:
                dummy_body = "<p>読み込み中...</p>"
                confluence_page_id, confluence_url = self._create_or_update_page(
                    title=target_title,
                    body=dummy_body,
                    parent_id=parent_id,
                    overwrite=False,
                )
                self._apply_root_private_restriction(node, confluence_page_id)

        if record_shell and self.checkpoint:
            self.checkpoint.record_shell_created(
                node_id=node.id,
                confluence_id=confluence_page_id,
                title=target_title,
                url=confluence_url,
                node_type=node.node_type,
            )

        return confluence_page_id, confluence_url, target_title, remaining_children

    def _hydrate_page_content(
        self,
        node: PageNode,
        confluence_page_id: str,
        confluence_url: str,
        target_title: str,
        parent_id: Optional[str],
        overwrite: bool,
        remaining_children: List[PageNode],
        allow_sub_parallel: bool = True,
        depth: int = 0,
    ) -> str:
        """確定済みの Confluence ページに対してカバー・添付・本文・属性・コメント・子ページを反映する。"""
        try:
            self._process_cover(node, confluence_page_id)
            if node.blocks:
                with self._lock:
                    self._attachment_page_titles[confluence_page_id] = target_title
                self._process_attachments(node.blocks, confluence_page_id)
                if self.dashboard:
                    self.dashboard.set_worker_busy(target_title, node_type=node.node_type)
        finally:
            if hasattr(self.client, "clear_page_attachments_cache"):
                self.client.clear_page_attachments_cache(confluence_page_id)
        if node.node_type == "database_row" and getattr(node, "_aggregated_subpages", None):
            self._provision_row_subpage_agg_page(
                row_node=node,
                parent_id=confluence_page_id,
                parent_title=target_title,
                parent_url=confluence_url,
                overwrite=overwrite,
            )
            if self.dashboard:
                self.dashboard.set_worker_busy(target_title, node_type=node.node_type)

        body_xhtml = self.converter.generate_page_content(node)
        if not body_xhtml.strip():
            body_xhtml = "<p>（本文なし）</p>"
        if self.telemetry:
            for m in re.findall(r'<ac:structured-macro ac:name="([^"]+)"', body_xhtml):
                self.telemetry.record_macro(m)

        latest = self.client.get_page_by_id(confluence_page_id, expand="version")
        current_version = latest.get("version", {}).get("number", 1) if latest else 1

        logger.info(f"Updating Confluence page body: [{target_title}] (ID: {confluence_page_id}, v{current_version + 1})")
        res = self.client.update_page(
            page_id=confluence_page_id,
            space_key=self.space_key,
            title=target_title,
            body=body_xhtml,
            current_version=current_version,
            parent_id=parent_id,
        )
        webui = res.get("_links", {}).get("webui", f"/spaces/{self.space_key}/pages/{confluence_page_id}")
        confluence_url = f"{self._web_base_url()}{webui}"

        # ページ絵文字アイコンの設定
        emoji_ok = True
        if node.icon:
            emoji_ok = bool(self.client.set_page_emoji(confluence_page_id, node.icon))

        # データベース行の場合、Page Properties Reportマクロ連動用のラベルを付与
        if node.node_type == "database_row":
            labels = ["notion-db-row"]
            if parent_id:
                labels.append(f"db-{parent_id}")
            self.client.add_labels(confluence_page_id, labels)

        body_sha1 = hashlib.sha1(body_xhtml.encode("utf-8")).hexdigest()
        with self._lock:
            self._pass1_body_hashes[node.id] = body_sha1
            if emoji_ok:
                self._pass1_emoji_ok.add(node.id)
            self.migration_map[node.id] = {
                "confluence_id": confluence_page_id,
                "title": node.title,
                "url": confluence_url,
                "node_type": node.node_type,
            }
            if self.checkpoint:
                self.checkpoint.record_pass1(
                    node_id=node.id,
                    confluence_id=confluence_page_id,
                    title=node.title,
                    url=confluence_url,
                    node_type=node.node_type,
                )

        if self.dashboard:
            self.dashboard.record_pass1_done(node.title, node_type=node.node_type)

        # ページ最上位コメントの移行 (Parity with Atlassian official importer)
        comments = getattr(node, "comments", [])
        if comments:
            logger.info(f"Importing {len(comments)} top-level comments for page [{node.title}] (ID: {confluence_page_id})")
            for c in comments:
                rich_texts = c.get("rich_text", [])
                c_text = "".join(t.get("plain_text", "") for t in rich_texts)
                if c_text:
                    c_by = c.get("created_by") or {}
                    u_id = c_by.get("id")
                    u_name = (
                        c.get("display_name", {}).get("resolved_name")
                        or c_by.get("name")
                        or "Notion User"
                    )
                    u_email = c_by.get("person", {}).get("email") if isinstance(c_by.get("person"), dict) else None
                    if self.user_mapper:
                        author_html = self.user_mapper.format_mention(user_id=u_id, email=u_email, name=u_name)
                    else:
                        author_html = f"<strong>{html.escape(u_name)}</strong>"

                    created_time = c.get("created_time") or ""
                    # タイムゾーン変換を適用して可読日時に整形
                    if created_time:
                        from src.timezone_util import format_iso_datetime
                        clean_time = format_iso_datetime(created_time, tz=self.timezone)
                    else:
                        clean_time = ""
                    time_meta = f" | 🕒 {clean_time}" if clean_time else ""

                    header_html = (
                        f'<p style="color: #6B778C; font-size: 12px; margin-bottom: 4px;">'
                        f'<strong>💬 Notion元コメント</strong> — {author_html}{html.escape(time_meta)}'
                        f'</p>'
                    )
                    c_html = f"{header_html}\n<p>{html.escape(c_text)}</p>"
                    try:
                        self.client.create_comment(confluence_page_id, c_html)
                    except Exception as ce:
                        logger.warning(f"Could not migrate comment to page {confluence_page_id}: {ce}")
            # コメントのインポート完了後に即時メモリ解放
            node.comments = []

        # 6. 子ノードのインポート（今回作成したページを親として局所2段階＋優先度付きキュー実行）
        if remaining_children:
            self._import_children_concurrently(
                parent_node=node,
                children=remaining_children,
                parent_id=confluence_page_id,
                overwrite=overwrite,
                allow_sub_parallel=allow_sub_parallel,
                depth=depth + 1,
            )

        return confluence_page_id

    def _collect_preshell_candidates(self, children: List[PageNode]) -> List[PageNode]:
        """直下子ノード群から、先行して空ページ枠作成（Stage 1）を行えるページ群を抽出する。"""
        candidates: List[PageNode] = []
        for c in children:
            if getattr(c, "node_type", None) not in ("page", "database_row"):
                continue
            if self.is_empty_database_row(c):
                continue
            _norm_cid = normalize_notion_id(getattr(c, "id", None))
            if self.only_unmigrated or (_norm_cid and _norm_cid in self.skip_notion_ids):
                ext = self._lookup_external_entry(
                    [c.id],
                    allowed_types=("page", "database", "database_row"),
                )
                if ext and ext.get("confluence_id"):
                    continue
            if self.checkpoint and self.checkpoint.is_pass1_done(c.id) is True:
                continue
            candidates.append(c)
        return candidates

    def _reorder_sibling_pages(self, parent_node: PageNode, children: List[PageNode]) -> None:
        """兄弟ノード群の完了後に、Notion元の定義順序に合わせてConfluence左ペインの並び順を整列する。"""
        if len(children) <= 1:
            return
        try:
            valid_cids = []
            for c in children:
                with self._lock:
                    info = self.migration_map.get(c.id)
                    wrapper_info = self.migration_map.get(f"{c.id}__wrapper")
                target_cid = None
                if wrapper_info and wrapper_info.get("confluence_id"):
                    target_cid = wrapper_info.get("confluence_id")
                elif info and info.get("wrapper_page_id"):
                    target_cid = info.get("wrapper_page_id")
                elif self.checkpoint:
                    cp_wrap = self.checkpoint.get_node_info(f"{c.id}__wrapper")
                    if cp_wrap and cp_wrap.get("confluence_id"):
                        target_cid = cp_wrap.get("confluence_id")
                if not target_cid and info and info.get("confluence_id"):
                    target_cid = info.get("confluence_id")
                if target_cid:
                    valid_cids.append(str(target_cid))

            if len(valid_cids) > 1:
                if self.dashboard and threading.current_thread() is threading.main_thread():
                    self.dashboard.set_main_task(f"Pass 1: 子ノード並び順を整列中 (親: [{parent_node.title}])")
                for i in range(1, len(valid_cids)):
                    prev_cid = valid_cids[i - 1]
                    curr_cid = valid_cids[i]
                    self.client.move_page_position(curr_cid, "after", prev_cid)
                logger.info(f"Reordered {len(valid_cids)} sibling pages under [{parent_node.title}] to match Notion order.")
        except Exception as e:
            logger.warning(f"Could not reorder sibling pages under [{parent_node.title}]: {e}")

    def _import_children_concurrently(
        self,
        parent_node: PageNode,
        children: List[PageNode],
        parent_id: Optional[str],
        overwrite: bool,
        allow_sub_parallel: bool = True,
        depth: int = 1,
    ):
        """親ノード直下の兄弟ノード群（ページおよびデータベース）をインポートする。
        2ページ以上の通常ページ子ノードがある場合は、409 Conflict 回避のため
        直下1階層の空ページ枠作成のみを逐次先行（Stage 1）し、中身更新以降（Stage 2）は
        優先度付きキュー（深さ優先・サブツリー規模優先）またはワーカープールで並行実行する。
        """
        if not children:
            return

        preshelled_by_obj_id: Dict[int, Tuple[str, str, str, List[PageNode]]] = {}
        scheduler = self._pass1_scheduler
        if allow_sub_parallel and self.page_workers > 1:
            pre_shell_candidates = self._collect_preshell_candidates(children)
            if len(pre_shell_candidates) >= 2:
                try:
                    for idx, c in enumerate(pre_shell_candidates, 1):
                        if scheduler is not None and scheduler.is_aborted():
                            return
                        if self.cancel_manager:
                            self.cancel_manager.check_cancelled()
                        if self.dashboard:
                            self.dashboard.set_worker_busy(
                                f"子枠作成({idx}/{len(pre_shell_candidates)}): {parent_node.title}",
                                node_type="shell",
                            )
                        if parent_node.node_type == "database":
                            c.parent_db_title = parent_node.title
                        if getattr(c, "id", None) and getattr(c, "title", None) is not None:
                            self._raw_titles_by_id.setdefault(c.id, str(c.title))
                        cid, curl, ctitle, rem_children = self._provision_page_shell(
                            node=c,
                            parent_id=parent_id,
                            overwrite=overwrite,
                            record_shell=True,
                        )
                        preshelled_by_obj_id[id(c)] = (cid, curl, ctitle, rem_children)
                except Exception as e:
                    if not self._handle_pass1_task_error(
                        e,
                        node_id=parent_node.id,
                        title=parent_node.title,
                        node_type=parent_node.node_type,
                        err_msg=f"Failed to pre-create child page shells under [{parent_node.title}]: {e}",
                    ):
                        raise
                    return
                finally:
                    if self.dashboard and threading.current_thread() is not threading.main_thread():
                        self.dashboard.set_worker_busy(parent_node.title, node_type=parent_node.node_type)

        def _execute_child(child_node: PageNode, sub_parallel: bool):
            if self.cancel_manager:
                self.cancel_manager.check_cancelled()
            if self.dashboard:
                self.dashboard.set_worker_busy(child_node.title, node_type=child_node.node_type)
            try:
                if parent_node.node_type == "database":
                    child_node.parent_db_title = parent_node.title
                shell_entry = preshelled_by_obj_id.get(id(child_node))
                if shell_entry is not None:
                    cid, curl, ctitle, rem_children = shell_entry
                    return self._hydrate_page_content(
                        node=child_node,
                        confluence_page_id=cid,
                        confluence_url=curl,
                        target_title=ctitle,
                        parent_id=parent_id,
                        overwrite=overwrite,
                        remaining_children=rem_children,
                        allow_sub_parallel=sub_parallel,
                        depth=depth,
                    )
                return self._import_node_recursive(
                    child_node,
                    parent_id=parent_id,
                    overwrite=overwrite,
                    allow_sub_parallel=sub_parallel,
                    depth=depth,
                )
            except Exception as e:
                if not self._handle_pass1_task_error(
                    e,
                    node_id=child_node.id,
                    title=child_node.title,
                    node_type=child_node.node_type,
                    err_msg=f"Failed to import child node [{child_node.title}]: {e}",
                ):
                    raise
                return None

        def _has_node_shell(c: PageNode) -> bool:
            if id(c) in preshelled_by_obj_id:
                return True
            return bool(self.checkpoint and self.checkpoint.is_shell_created(c.id) is True)

        def _prioritize_children(items: List[PageNode]) -> List[PageNode]:
            if not any(self._get_node_attachment_metrics(c)[2] > 0 for c in items):
                return items
            return sorted(
                items,
                key=lambda c: self._attachment_sort_key(c, has_shell=_has_node_shell(c)),
            )

        if scheduler is not None and allow_sub_parallel:
            tracker = (
                _SiblingReorderTracker(len(children), lambda: self._reorder_sibling_pages(parent_node, children))
                if len(children) > 1
                else None
            )
            for c in _prioritize_children(children):
                def _make_task(cn: PageNode):
                    def _task():
                        ok = False
                        try:
                            _execute_child(cn, True)
                            ok = True
                        finally:
                            if tracker is not None:
                                tracker.mark_one_done(ok=ok)
                    return _task

                sub_att, dir_att, peak_att, weight = self._get_node_attachment_metrics(c)
                if not scheduler.submit(
                    _make_task(c),
                    depth=depth,
                    weight=weight,
                    label=c.title,
                    node_type=c.node_type,
                    attachment_count=sub_att,
                    direct_attachment_count=dir_att,
                    peak_attachment_count=peak_att,
                    has_shell=_has_node_shell(c),
                ):
                    break
            return

        def _child_task(child_node: PageNode, sub_parallel: bool):
            try:
                return _execute_child(child_node, sub_parallel)
            finally:
                if self.dashboard:
                    self.dashboard.set_worker_idle()

        workers = min(self.page_workers, len(children))
        granted_slots = 0
        if allow_sub_parallel and len(children) > 1 and workers > 1:
            if not hasattr(self, "_slot_lock"):
                self._slot_lock = threading.Lock()
                self._available_parallel_slots = self.page_workers
            with self._slot_lock:
                granted_slots = min(workers, self._available_parallel_slots)
                if granted_slots >= 2:
                    self._available_parallel_slots -= granted_slots
                else:
                    granted_slots = 0

        if allow_sub_parallel and granted_slots >= 2:
            logger.info(
                f"Concurrently importing {len(children)} branch subtrees under [{parent_node.title}] "
                f"(Parent ID: {parent_id}) with {granted_slots} worker threads..."
            )
            if self.dashboard:
                if threading.current_thread() is threading.main_thread():
                    self.dashboard.set_main_task(f"Pass 1: ブランチ並行作成中 (親: [{parent_node.title}], {len(children)} 本)")
                else:
                    self.dashboard.set_worker_busy(f"子完了待ち: {parent_node.title}", node_type="wait")
            remaining_slots = granted_slots
            try:
                exec_children = _prioritize_children(children)
                with concurrent.futures.ThreadPoolExecutor(max_workers=granted_slots) as executor:
                    future_to_child = {executor.submit(_child_task, c, True): c for c in exec_children}
                    for future in concurrent.futures.as_completed(future_to_child):
                        c = future_to_child[future]
                        if remaining_slots > 0:
                            with self._slot_lock:
                                self._available_parallel_slots += 1
                            remaining_slots -= 1
                        try:
                            future.result()
                        except Exception as e:
                            if not self._handle_pass1_task_error(
                                e,
                                node_id=c.id,
                                title=c.title,
                                node_type=c.node_type,
                                err_msg=f"Worker failed importing branch [{c.title}]: {e}",
                            ):
                                raise
            finally:
                if remaining_slots > 0:
                    with self._slot_lock:
                        self._available_parallel_slots += remaining_slots
                if self.dashboard and threading.current_thread() is not threading.main_thread():
                    self.dashboard.set_worker_busy(parent_node.title, node_type=parent_node.node_type)
        else:
            # 深さ優先（DFS）逐次実行（添付ファイルが多いブランチがある場合は先行）
            sub_par = allow_sub_parallel
            for child in _prioritize_children(children):
                _child_task(child, sub_par)

        # 並行作成完了後、Notion元の定義順序に合わせてConfluence左ペインの並び順を整列
        self._reorder_sibling_pages(parent_node, children)

    def _get_node_attachment_metrics(self, node: PageNode) -> Tuple[int, int, int, int]:
        """ノードの (subtree_att, direct_att, peak_att, subtree_weight) を返す。"""
        nid = id(node)
        agg_subs = getattr(node, "_aggregated_subpages", None)
        if agg_subs:
            dir_att = _count_row_attachments(node)
        else:
            dir_att = getattr(self, "_direct_attachments", {}).get(
                nid,
                _count_blocks_attachments(getattr(node, "blocks", None)),
            )
        sub_att = max(dir_att, getattr(self, "_subtree_attachments", {}).get(nid, 0))
        peak_att = max(dir_att, getattr(self, "_peak_attachments", {}).get(nid, 0))
        weight = getattr(self, "_subtree_weights", {}).get(nid, 1)
        return sub_att, dir_att, peak_att, weight

    def _attachment_sort_key(self, node: PageNode, has_shell: bool = False) -> Tuple[int, int, int, int, int]:
        """同一親配下またはキュー投入時の添付ファイル優先ソートキーを返す。"""
        sub_att, dir_att, peak_att, weight = self._get_node_attachment_metrics(node)
        shelled_with_att = 1 if (has_shell and dir_att > 0) else 0
        return (-peak_att, -shelled_with_att, -dir_att, -sub_att, -weight)

    def _get_parent_lock(self, parent_id: Optional[str]) -> threading.Lock:
        """同一親コンテナに対する並行作成による Confluence 409 Conflict を防ぐための親単位ロックを取得する。"""
        key = str(parent_id) if parent_id else "__ROOT__"
        with self._lock:
            if key not in self._parent_locks:
                self._parent_locks[key] = threading.Lock()
            return self._parent_locks[key]

    def _create_or_update_page(
        self,
        title: str,
        body: str,
        parent_id: Optional[str],
        overwrite: bool,
    ) -> Tuple[str, str]:
        """Confluence上にページを作成する。タイトルはすでに _resolve_unique_page_title で予約・一元化されている。"""
        logger.info(f"Creating new Confluence page: [{title}] (Parent: {parent_id})")
        parent_lock = self._get_parent_lock(parent_id)
        with parent_lock:
            res = self.client.create_page(
                space_key=self.space_key,
                title=title,
                body=body,
                parent_id=parent_id,
            )
        page_id = res["id"]
        if hasattr(self.client, "mark_page_attachments_empty"):
            self.client.mark_page_attachments_empty(page_id)
        webui = res.get("_links", {}).get("webui", f"/spaces/{self.space_key}/pages/{page_id}")
        page_url = f"{self._web_base_url()}{webui}"
        return page_id, page_url
