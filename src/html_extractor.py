"""
Notion 公式の HTML/CSV エクスポート (ZIP ファイル) から
ページ、ブロック階層、データベースおよびレコードを解析し、
PageNode ツリーを構築するオフライン抽出モジュール。
"""

import os
import posixpath
import re
import csv
import io
import json
import uuid
import base64
import hashlib
import shutil
import time
import atexit
import tempfile
import threading
import zipfile
import logging
import unicodedata
import urllib.parse
from datetime import datetime
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple, Union
from bs4 import BeautifulSoup, NavigableString, Tag
from src.user_mapper import DELETED_USER_LABEL, is_uuid_like_user_label

try:
    import lxml  # noqa: F401
    _BS4_PARSER = "lxml"
except ImportError:
    _BS4_PARSER = "html.parser"

from src.extractor import (
    PageNode,
    build_unsupported_external_embed_block,
    classify_external_app_url,
    collect_external_synced_blocks_from_blocks,
    is_broken_or_placeholder_url,
    is_external_embed_webpage_url,
    is_notion_page_link_target,
    mark_unresolved_external_references,
    normalize_db_title,
)

logger = logging.getLogger(__name__)

UUID_PATTERN = re.compile(
    r"(?<![0-9a-fA-F])([0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12})(?![0-9a-fA-F])"
)
ATTACHMENT_REF_PATTERN = re.compile(
    r"^attachment:([0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}):(.+)$",
    re.IGNORECASE,
)


def normalize_attachment_display_name(raw_value: str, unquote: bool = False) -> str:
    """Notion HTML内の `attachment:<uuid>:<filename>` 形式をクリーンなファイル名（NFC正規化）へ変換する。"""
    if not raw_value:
        return ""
    text = str(raw_value).strip()
    if unquote:
        text = urllib.parse.unquote(text).strip()
    m = ATTACHMENT_REF_PATTERN.match(text)
    if m:
        text = m.group(2).strip()
    return unicodedata.normalize("NFC", text)


def extract_uuids(text: str) -> List[str]:
    """URLエンコードされた文字列等から安全に32桁UUIDを抽出する（%20等の16進数衝突を防止）。"""
    if not text:
        return []
    unquoted = urllib.parse.unquote(str(text))
    matches = UUID_PATTERN.findall(unquoted)
    if not matches and unquoted != text:
        matches = UUID_PATTERN.findall(str(text))
    return matches


def normalize_id(raw_id: str) -> str:
    """32桁の16進数文字列をハイフン付きUUID形式に正規化する。
    CSV由来の合成レコードID (<db_uuid>_row_<idx>) はDB本体のUUIDと衝突しないよう接尾辞を保持する。
    """
    if not raw_id:
        return ""
    unquoted = urllib.parse.unquote(str(raw_id)).strip()
    m_syn = re.match(
        r"^([0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12})(_row_\d+)$",
        unquoted,
    )
    if m_syn:
        cleaned_syn = m_syn.group(1).replace("-", "").lower()
        return (
            f"{cleaned_syn[:8]}-{cleaned_syn[8:12]}-{cleaned_syn[12:16]}-"
            f"{cleaned_syn[16:20]}-{cleaned_syn[20:]}{m_syn.group(2)}"
        )
    matches = UUID_PATTERN.findall(unquoted)
    if matches:
        cleaned = matches[-1].replace("-", "").lower()
    else:
        cleaned = unquoted.replace("-", "").lower()
    if len(cleaned) == 32 and all(c in "0123456789abcdef" for c in cleaned):
        return f"{cleaned[:8]}-{cleaned[8:12]}-{cleaned[12:16]}-{cleaned[16:20]}-{cleaned[20:]}"
    return raw_id.strip()


_MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_TIME_SUFFIX_RE = r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*(?:AM|PM|am|pm))?(?:\s*\(?[A-Za-z0-9_+:\-\/]+\)?)?)?$"


def _parse_date_string(val: str) -> Optional[str]:
    """NotionのCSV/HTMLに出現する日付文字列を YYYY-MM-DD 形式に変換する。日付でない場合は None を返す。"""
    if not val or not isinstance(val, str):
        return None
    s = val.strip().lstrip("@").strip()
    if not s or "\n" in s or "\r" in s:
        return None

    # 範囲表記 (→, ->, 〜) がある場合は開始日部分を抽出
    start_part = re.split(r"\s*(?:→|->|〜)\s*", s)[0].strip()
    if not start_part:
        return None

    # 1. YYYY-MM-DD または YYYY/MM/DD (ISO日時 2026-11-10T14:30... も含む)
    m_iso = re.match(
        r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[T\s]\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?(?:\s*(?:AM|PM|am|pm))?(?:\s*\(?[A-Za-z0-9_+:\-\/]+\)?)?)?$",
        start_part,
    )
    if m_iso:
        y, mo, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        try:
            datetime(y, mo, d)
            return f"{y:04d}-{mo:02d}-{d:02d}"
        except ValueError:
            return None

    # 2. YYYY年M月D日 (曜日や時刻が付随する場合も含む)
    m_jp = re.match(
        r"^(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日(?:\s*[\(（][^\)）]{1,5}[\)）])?" + _TIME_SUFFIX_RE,
        start_part,
    )
    if m_jp:
        y, mo, d = int(m_jp.group(1)), int(m_jp.group(2)), int(m_jp.group(3))
        try:
            datetime(y, mo, d)
            return f"{y:04d}-{mo:02d}-{d:02d}"
        except ValueError:
            return None

    # 3. Month D, YYYY / Mon D, YYYY (例: November 10, 2026 / Nov 10, 2026 10:00 AM)
    m_en1 = re.match(
        r"^([A-Za-z]+)\.?\s+(\d{1,2}),?\s+(\d{4})" + _TIME_SUFFIX_RE,
        start_part,
    )
    if m_en1:
        mo_name = m_en1.group(1).lower()
        if mo_name in _MONTH_MAP:
            mo = _MONTH_MAP[mo_name]
            d = int(m_en1.group(2))
            y = int(m_en1.group(3))
            try:
                datetime(y, mo, d)
                return f"{y:04d}-{mo:02d}-{d:02d}"
            except ValueError:
                return None

    # 4. D Month YYYY / D Mon YYYY (例: 10 November 2026)
    m_en2 = re.match(
        r"^(\d{1,2})\s+([A-Za-z]+)\.?,?\s+(\d{4})" + _TIME_SUFFIX_RE,
        start_part,
    )
    if m_en2:
        mo_name = m_en2.group(2).lower()
        if mo_name in _MONTH_MAP:
            d = int(m_en2.group(1))
            mo = _MONTH_MAP[mo_name]
            y = int(m_en2.group(3))
            try:
                datetime(y, mo, d)
                return f"{y:04d}-{mo:02d}-{d:02d}"
            except ValueError:
                return None

    # 5. MM/DD/YYYY (M/D/YYYY) または MM-DD-YYYY (時刻サフィックス含む; Notion USロケール日付形式)
    m_us = re.match(
        r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})" + _TIME_SUFFIX_RE,
        start_part,
    )
    if m_us:
        mo, d, y = int(m_us.group(1)), int(m_us.group(2)), int(m_us.group(3))
        try:
            datetime(y, mo, d)
            return f"{y:04d}-{mo:02d}-{d:02d}"
        except ValueError:
            return None

    return None


_SAFE_NUMBER_RE = re.compile(r"^[+-]?(?:0|[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)(?:\.\d+)?$")
_CSV_CHECKBOX_TRUE = frozenset({"Yes", "yes", "YES", "true", "True", "TRUE", "☑", "✅"})
_CSV_CHECKBOX_FALSE = frozenset({"No", "no", "NO", "false", "False", "FALSE", "⬜", "☐"})
_EXPLICIT_MULTI_SELECT_COLS = frozenset({"カテゴリ", "tags", "labels", "タグ", "ラベル", "category", "categories"})


def _parse_date_or_datetime(val: str) -> Optional[str]:
    """日付・日時文字列を YYYY-MM-DD または YYYY-MM-DDTHH:MM(:SS) 形式に変換する。日付でない場合は None。"""
    base_date = _parse_date_string(val)
    if not base_date:
        return None
    s = val.strip().lstrip("@").strip()
    start_part = re.split(r"\s*(?:→|->|〜)\s*", s)[0].strip()

    # ISO形式の時刻付き (例: 2026-11-11T21:30, 2026-11-11T21:30:00Z, 2026-11-11 21:30)
    m_iso_t = re.match(
        r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}[T\s](\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?(?:\s*(AM|PM|am|pm))?",
        start_part,
    )
    if m_iso_t:
        hh, mm = int(m_iso_t.group(1)), int(m_iso_t.group(2))
        ss = m_iso_t.group(3)
        tz_suf = m_iso_t.group(4) or ""
        ampm = (m_iso_t.group(5) or "").lower()
        if ampm == "pm" and hh < 12:
            hh += 12
        elif ampm == "am" and hh == 12:
            hh = 0
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            sec_part = f":{ss}" if ss else ""
            return f"{base_date}T{hh:02d}:{mm:02d}{sec_part}{tz_suf}"

    # 日本語・英語表記等の末尾時刻 (例: 2026年11月11日 21:30 / Nov 11, 2026 9:30 PM)
    m_t = re.search(r"\s(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(AM|PM|am|pm))?(?:\s*\(?[A-Za-z0-9_+:\-\/]+\)?)?$", start_part)
    if m_t:
        hh, mm = int(m_t.group(1)), int(m_t.group(2))
        ss = m_t.group(3)
        ampm = (m_t.group(4) or "").lower()
        if ampm == "pm" and hh < 12:
            hh += 12
        elif ampm == "am" and hh == 12:
            hh = 0
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            sec_part = f":{ss}" if ss else ""
            return f"{base_date}T{hh:02d}:{mm:02d}{sec_part}"

    return base_date


def _parse_date_range(val: str) -> Optional[Tuple[str, Optional[str]]]:
    """日付または日付範囲文字列を (start, end) に変換する。範囲指定がある場合は両端とも有効な日付であることを要求する。"""
    if not val or not isinstance(val, str):
        return None
    s = val.strip().lstrip("@").strip()
    if not s or "\n" in s or "\r" in s:
        return None
    if any(sep in s for sep in ("→", "->", "〜")):
        parts = re.split(r"\s*(?:→|->|〜)\s*", s)
        if len(parts) != 2:
            return None
        st = _parse_date_or_datetime(parts[0])
        en = _parse_date_or_datetime(parts[1])
        if st and en:
            return st, en
        return None
    st = _parse_date_or_datetime(s)
    return (st, None) if st else None


def _is_safe_number(val: str) -> bool:
    """先行ゼロのコード番号・電話番号・日時等と誤認せず、純粋な数値表記（カンマ区切り・符号・小数含む）のみ True を返す。"""
    if not val or not isinstance(val, str):
        return False
    s = val.strip()
    if not s or "\n" in s or "\r" in s:
        return False
    return bool(_SAFE_NUMBER_RE.match(s))


def _parse_safe_number(val: str) -> Optional[Union[int, float]]:
    if not _is_safe_number(val):
        return None
    clean = val.strip().replace(",", "")
    if "." in clean:
        return float(clean)
    return int(clean)


def _is_valid_http_url(val: str) -> bool:
    """http:// または https:// の有効な URL 形式であるかを判定する。"""
    if not val or not isinstance(val, str):
        return False
    s = val.strip()
    if not s or any(c.isspace() for c in s):
        return False
    if not re.match(r"^https?://", s, re.IGNORECASE):
        return False
    try:
        parsed = urllib.parse.urlparse(s)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = parsed.hostname or ""
    if not host:
        return False
    if host.lower() != "localhost" and "." not in host and ":" not in host:
        return False
    return True


_ZIP_POOL_MAX_PER_THREAD = 8
_zip_pool_tls = threading.local()
_zip_pool_lock = threading.Lock()
_zip_pool_handles: List[zipfile.ZipFile] = []


def _close_and_untrack_zip_handle(zf: zipfile.ZipFile) -> None:
    try:
        zf.close()
    except Exception:
        pass
    with _zip_pool_lock:
        try:
            _zip_pool_handles.remove(zf)
        except ValueError:
            pass


def close_cached_zip_handles() -> None:
    """スレッドローカルに保持した全 ZipFile ハンドルを安全にクローズする。"""
    with _zip_pool_lock:
        handles = list(_zip_pool_handles)
        _zip_pool_handles.clear()
    for zf in handles:
        try:
            zf.close()
        except Exception:
            pass
    if hasattr(_zip_pool_tls, "handles"):
        _zip_pool_tls.handles = {}


atexit.register(close_cached_zip_handles)


def _get_cached_thread_zipfile(zip_p: str) -> Tuple[zipfile.ZipFile, Tuple[str, int, int]]:
    abs_p = os.path.abspath(zip_p)
    st = os.stat(abs_p)
    key = (abs_p, st.st_size, st.st_mtime_ns)
    handles: Optional[Dict[Tuple[str, int, int], zipfile.ZipFile]] = getattr(_zip_pool_tls, "handles", None)
    if handles is None:
        handles = {}
        _zip_pool_tls.handles = handles
    zf = handles.get(key)
    if zf is not None and getattr(zf, "fp", None) is not None:
        return zf, key
    # 同一パスでサイズ/更新時刻が変わった旧ハンドルがあれば先に閉じる
    stale_keys = [k for k in handles if k[0] == abs_p and k != key]
    for sk in stale_keys:
        old_zf = handles.pop(sk, None)
        if old_zf is not None:
            _close_and_untrack_zip_handle(old_zf)
    while len(handles) >= _ZIP_POOL_MAX_PER_THREAD:
        oldest_k = next(iter(handles))
        old_zf = handles.pop(oldest_k, None)
        if old_zf is not None:
            _close_and_untrack_zip_handle(old_zf)
    zf = zipfile.ZipFile(abs_p, "r")
    handles[key] = zf
    with _zip_pool_lock:
        _zip_pool_handles.append(zf)
    return zf, key


def _read_attachment_bytes_from_zip(zip_p: str, zip_e: str) -> bytes:
    """スレッドローカルにキャッシュした ZipFile ハンドルを使って添付バイナリを高速に読み込む。"""
    for attempt in range(2):
        zf, key = _get_cached_thread_zipfile(zip_p)
        try:
            return zf.read(zip_e)
        except Exception:
            handles = getattr(_zip_pool_tls, "handles", None)
            if isinstance(handles, dict):
                handles.pop(key, None)
            _close_and_untrack_zip_handle(zf)
            if attempt == 1:
                raise
    raise RuntimeError(f"Failed to read {zip_e} from {zip_p}")


class AttachmentBlockDict(dict):
    """添付ファイルの実体バイナリをオンメモリに常駐させず、
    アクセス時にZIPから遅延読み込み（Lazy Loading）する辞書クラス。
    メモリ削減のため、通常時はZIPファイルパスとエントリ名のみを保持し、
    アップロード時等の要求時にのみオンデマンドでバイナリを読み込む。
    ZipFile ハンドルはスレッドローカルで再利用し、Central Directory の再解析を避ける。
    """

    def __getitem__(self, key):
        if key == "_attachment_bytes" and super().get("_attachment_bytes") is None:
            zip_p = super().get("_attachment_zip_path")
            zip_e = super().get("_attachment_zip_entry")
            if zip_p and zip_e:
                try:
                    return _read_attachment_bytes_from_zip(zip_p, zip_e)
                except Exception as e:
                    logger.warning(f"Lazy loading attachment failed from {zip_p} ({zip_e}): {e}")
                    return None
        return super().__getitem__(key)

    def get(self, key, default=None):
        if key == "_attachment_bytes" and super().get("_attachment_bytes") is None:
            zip_p = super().get("_attachment_zip_path")
            zip_e = super().get("_attachment_zip_entry")
            if zip_p and zip_e:
                try:
                    data = _read_attachment_bytes_from_zip(zip_p, zip_e)
                    return data if data is not None else default
                except Exception as e:
                    logger.warning(f"Lazy loading attachment failed from {zip_p} ({zip_e}): {e}")
                    return default
        return super().get(key, default)

    def __contains__(self, key):
        if key == "_attachment_bytes":
            if super().__contains__("_attachment_bytes") and super().get("_attachment_bytes") is not None:
                return True
            return bool(super().get("_attachment_zip_path") and super().get("_attachment_zip_entry"))
        return super().__contains__(key)

    def discard_attachment_bytes(self) -> None:
        """ZIP の遅延読み込みを起こさずにバイト列・ZIP参照情報だけを即時破棄する。"""
        super().pop("_attachment_bytes", None)
        super().pop("_attachment_zip_path", None)
        super().pop("_attachment_zip_entry", None)

    def pop(self, key, *args):
        if key == "_attachment_bytes":
            val = self.get("_attachment_bytes", *args) if args else self.get("_attachment_bytes")
            self.discard_attachment_bytes()
            return val
        return super().pop(key, *args)


def is_notion_page_html_filename(path: str) -> bool:
    """Notion エクスポートのページ本体 HTML（ベース名に 32桁/36桁 UUID を含む .html）かを判定し、添付HTMLファイルと区別する。"""
    if not str(path or "").lower().endswith(".html"):
        return False
    bname = urllib.parse.unquote(os.path.basename(str(path).replace("\\", "/")))
    return bool(UUID_PATTERN.search(bname))


def _build_zip_db_csv_map(
    file_list: List[str],
    base_db_csv_map: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """ZIP内のCSV/HTMLエントリ一覧から db_csv_map を構築する。"""
    db_csv_map = dict(base_db_csv_map or {})
    csv_files = [f for f in file_list if f.endswith(".csv")]
    all_html_files = [f for f in file_list if f.lower().endswith(".html")]
    uuid_html_files = [f for f in all_html_files if is_notion_page_html_filename(f)]
    html_files = uuid_html_files if uuid_html_files else all_html_files
    sorted_csv_files = sorted(csv_files, key=lambda x: (1 if x.endswith("_all.csv") else 0, x))
    for c in sorted_csv_files:
        base_c = os.path.splitext(c)[0]
        clean_base_c = re.sub(r"_all$", "", base_c)
        db_id_match = extract_uuids(c)
        if db_id_match:
            db_id = normalize_id(db_id_match[-1])
            if db_id not in db_csv_map or not c.endswith("_all.csv"):
                db_csv_map[db_id] = c
        if base_c not in db_csv_map or not c.endswith("_all.csv"):
            db_csv_map[base_c] = c
        if clean_base_c not in db_csv_map or not c.endswith("_all.csv"):
            db_csv_map[clean_base_c] = c
    for h in html_files:
        base_h = os.path.splitext(h)[0]
        if base_h in db_csv_map:
            h_uid = extract_uuids(h)
            if h_uid:
                db_csv_map[normalize_id(h_uid[-1])] = db_csv_map[base_h]
    return db_csv_map


def _resolve_zip_parse_workers(total_tasks: int, requested_workers: Optional[int] = None) -> int:
    """HTML並列パースに用いるワーカープロセス数を決定する。"""
    if requested_workers is not None:
        if requested_workers < 1:
            raise ValueError(f"max_workers must be >= 1, got {requested_workers}")
        workers = int(requested_workers)
    else:
        env_val = (os.environ.get("NOTION_MIG_ZIP_WORKERS") or "").strip()
        if env_val.isdigit() and int(env_val) >= 1:
            workers = int(env_val)
        else:
            # メモリ/IPC常駐負荷を抑えるためデフォルト上限は6ワーカーとする
            workers = min(os.cpu_count() or 4, 6)
    if total_tasks <= 0:
        return 1
    max_useful = max(1, total_tasks // 15) if total_tasks >= 30 else total_tasks
    return max(1, min(workers, max_useful))


class _MemoryLogCaptureHandler(logging.Handler):
    """ワーカープロセス内で発火した WARNING 以上（または HTML-EXTRACT INFO）のログを収集するハンドラ。"""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.records: List[Tuple[int, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        msg = self.format(record) if self.formatter else record.getMessage()
        if record.levelno >= logging.WARNING or "[HTML-EXTRACT]" in msg:
            self.records.append((record.levelno, msg))


_MP_WORKER_STATE: Dict[str, Any] = {}


def _close_mp_worker_zips() -> None:
    zf_map = _MP_WORKER_STATE.get("zf_by_zip") or {}
    for zf in list(zf_map.values()):
        try:
            zf.close()
        except Exception:
            pass
    zf_map.clear()


atexit.register(_close_mp_worker_zips)


def _init_html_worker(
    base_global_db_csv_map: Optional[Dict[str, str]],
    global_db_csv_zip_map: Optional[Dict[str, str]],
    global_attachment_index: Optional[Dict[str, Any]],
    mark_unresolved: bool,
) -> None:
    _close_mp_worker_zips()
    handler = _MemoryLogCaptureHandler()
    mod_logger = logging.getLogger(__name__)
    mod_logger.addHandler(handler)
    if mod_logger.level == logging.NOTSET or mod_logger.level > logging.INFO:
        mod_logger.setLevel(logging.INFO)
    mod_logger.propagate = False
    _MP_WORKER_STATE.clear()
    _MP_WORKER_STATE.update(
        {
            "base_global_db_csv_map": base_global_db_csv_map or {},
            "global_db_csv_zip_map": global_db_csv_zip_map or {},
            "global_attachment_index": global_attachment_index or {},
            "mark_unresolved": mark_unresolved,
            "zf_by_zip": {},
            "extractors_by_zip": {},
            "db_map_by_zip": {},
            "log_handler": handler,
        }
    )


def _worker_parse_html_chunk(chunk: List[Tuple[str, str]]) -> List[Tuple[str, str, Dict[str, Any]]]:
    base_global_db_csv_map = _MP_WORKER_STATE["base_global_db_csv_map"]
    global_db_csv_zip_map = _MP_WORKER_STATE["global_db_csv_zip_map"]
    global_attachment_index = _MP_WORKER_STATE["global_attachment_index"]
    mark_unresolved = _MP_WORKER_STATE["mark_unresolved"]
    zf_by_zip = _MP_WORKER_STATE["zf_by_zip"]
    extractors_by_zip = _MP_WORKER_STATE["extractors_by_zip"]
    db_map_by_zip = _MP_WORKER_STATE["db_map_by_zip"]
    log_handler: _MemoryLogCaptureHandler = _MP_WORKER_STATE["log_handler"]

    results: List[Tuple[str, str, Dict[str, Any]]] = []
    for abs_z_path, html_file in chunk:
        zf = zf_by_zip.get(abs_z_path)
        extractor = extractors_by_zip.get(abs_z_path)
        db_map = db_map_by_zip.get(abs_z_path)
        if zf is None or extractor is None or db_map is None:
            zf = zipfile.ZipFile(abs_z_path, "r")
            zf_by_zip[abs_z_path] = zf
            z_namelist = zf.namelist()
            db_map = _build_zip_db_csv_map(z_namelist, base_db_csv_map=base_global_db_csv_map)
            db_map_by_zip[abs_z_path] = db_map
            extractor = HtmlZipExtractor(
                abs_z_path,
                global_db_csv_map=base_global_db_csv_map,
                mark_unresolved=mark_unresolved,
                global_db_csv_zip_map=global_db_csv_zip_map,
                global_attachment_index=global_attachment_index,
                _skip_zip_verify=True,
            )
            extractor._file_list = z_namelist
            extractor._suppress_attachment_progress_log = True
            extractors_by_zip[abs_z_path] = extractor

        log_handler.records.clear()
        extractor._resolved_attachments_count = 0
        payload = extractor._parse_single_html_payload(zf, html_file, db_map)
        payload["resolved_attachments_count"] = extractor._resolved_attachments_count
        if log_handler.records:
            payload["logs"] = list(log_handler.records)
        results.append((abs_z_path, html_file, payload))
    return results


def _terminate_process_pool(executor: ProcessPoolExecutor) -> None:
    """中断時に残留ワーカープロセスを即座に終了させる。"""
    procs = getattr(executor, "_processes", None) or {}
    for proc in list(procs.values()):
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        executor.shutdown(wait=False, cancel_futures=True)
    except Exception:
        pass


def _preparse_htmls_multiprocess(
    tasks: List[Tuple[str, str]],
    base_global_db_csv_map: Optional[Dict[str, str]] = None,
    global_db_csv_zip_map: Optional[Dict[str, str]] = None,
    global_attachment_index: Optional[Dict[str, Any]] = None,
    mark_unresolved: bool = True,
    max_workers: Optional[int] = None,
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """全HTMLファイルをマルチプロセスで並列プリパースし、{abs_zip_path: {html_file: payload}} を返す。"""
    preparsed: Dict[str, Dict[str, Dict[str, Any]]] = {}
    total = len(tasks)
    if total == 0:
        return preparsed

    worker_count = _resolve_zip_parse_workers(total, requested_workers=max_workers)
    if worker_count < 2:
        return preparsed

    chunk_size = max(10, min(40, (total + worker_count * 4 - 1) // (worker_count * 4)))
    chunks: List[List[Tuple[str, str]]] = [
        tasks[i : i + chunk_size] for i in range(0, total, chunk_size)
    ]

    logger.info(
        f"⚙️ HTMLマルチコア並列パース開始: {total} 件 "
        f"(ワーカープロセス数: {worker_count}, チャンク数: {len(chunks)})"
    )
    start_ts = time.monotonic()
    last_log_ts = start_ts
    last_log_pct = -1.0
    done = 0

    try:
        executor = ProcessPoolExecutor(
            max_workers=worker_count,
            initializer=_init_html_worker,
            initargs=(
                base_global_db_csv_map,
                global_db_csv_zip_map,
                global_attachment_index,
                mark_unresolved,
            ),
        )
    except (PermissionError, OSError, RuntimeError) as e:
        logger.warning(
            f"⚠️ マルチプロセス起動に失敗したため通常パースへフォールバックします: {e}"
        )
        return {}

    try:
        futures = [executor.submit(_worker_parse_html_chunk, ch) for ch in chunks]
        for fut in as_completed(futures):
            chunk_res = fut.result()
            for abs_z_path, html_file, payload in chunk_res:
                preparsed.setdefault(abs_z_path, {})[html_file] = payload
            done += len(chunk_res)
            now = time.monotonic()
            pct = (done * 100.0) / total
            if done == total or (now - last_log_ts >= 2.0) or (pct - last_log_pct >= 5.0):
                elapsed = max(0.001, now - start_ts)
                rate = done / elapsed
                eta = (total - done) / rate if rate > 0 else 0.0
                logger.info(
                    f"  ⏳ HTML解析進捗: {done}/{total} 件 ({pct:.1f}%, "
                    f"{rate:.1f} pages/s, 経過 {elapsed:.1f}s, 残り約 {eta:.0f}s)"
                )
                last_log_ts = now
                last_log_pct = pct
        executor.shutdown(wait=True)
        total_elapsed = max(0.001, time.monotonic() - start_ts)
        logger.info(
            f"✅ HTMLマルチコア並列パース完了: {total} 件 "
            f"({total_elapsed:.1f}s, 平均 {total / total_elapsed:.1f} pages/s)"
        )
    except KeyboardInterrupt:
        logger.warning("🛑 HTML並列パース中に中断要求を受けました。ワーカープロセスを停止します。")
        _terminate_process_pool(executor)
        raise
    except BrokenProcessPool as e:
        _terminate_process_pool(executor)
        logger.warning(
            f"⚠️ ワーカープロセスが異常終了したため通常パースへフォールバックします: {e}"
        )
        return {}
    except Exception:
        _terminate_process_pool(executor)
        raise

    return preparsed


def _natural_sort_key(text: str) -> List[Any]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text or "")]


def _list_bundle_inner_zips(zf: zipfile.ZipFile) -> List[str]:
    """まとめZIP内の内包分割ZIPエントリ一覧を返す（通常エクスポートZIPや添付混在時は即 [] を返す）。"""
    content_files: List[str] = []
    for raw_name in zf.namelist():
        norm_name = raw_name.replace("\\", "/")
        if not norm_name or norm_name.endswith("/"):
            continue
        if norm_name.startswith("__MACOSX/"):
            continue
        base = posixpath.basename(norm_name)
        if not base or base.startswith(".") or base.lower() in ("thumbs.db", "desktop.ini"):
            continue
        if not base.lower().endswith(".zip"):
            return []
        content_files.append(raw_name)
    if not content_files:
        return []
    return sorted(content_files, key=_natural_sort_key)


def _bundle_unpack_cache_dir(abs_zip: str, size: int, mtime_ns: int) -> str:
    key_src = f"{abs_zip}\n{size}\n{mtime_ns}".encode("utf-8")
    digest = hashlib.sha1(key_src).hexdigest()[:12]
    parent_dir = os.path.dirname(abs_zip)
    if parent_dir and os.path.isdir(parent_dir) and os.access(parent_dir, os.W_OK):
        return os.path.join(parent_dir, ".nmig_zips", digest)
    return os.path.join(tempfile.gettempdir(), "notion_mig_zips", digest)


def _unpack_single_bundle_zip(zip_path: str) -> Optional[List[str]]:
    """外側のまとめZIPから内包された分割ZIP群を安全に展開してパス一覧を返す。まとめZIPでなければ None。"""
    abs_zip = os.path.abspath(zip_path)
    try:
        st = os.stat(abs_zip)
        with zipfile.ZipFile(abs_zip, "r") as zf:
            inner_zips = _list_bundle_inner_zips(zf)
    except zipfile.BadZipFile:
        return None
    if not inner_zips:
        return None

    size = int(st.st_size)
    mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
    cache_dir = _bundle_unpack_cache_dir(abs_zip, size, mtime_ns)
    manifest_path = os.path.join(cache_dir, ".manifest.json")

    if os.path.isfile(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as mf:
                manifest = json.load(mf)
            if (
                isinstance(manifest, dict)
                and manifest.get("size") == size
                and manifest.get("mtime_ns") == mtime_ns
            ):
                if manifest.get("is_bundle") is False:
                    return None
                cached_zips = manifest.get("extracted_zips")
                if (
                    isinstance(cached_zips, list)
                    and cached_zips
                    and all(isinstance(p, str) and os.path.isfile(p) for p in cached_zips)
                ):
                    logger.info(
                        f"♻️ 展開済みまとめZIPキャッシュを利用します: {os.path.basename(abs_zip)} -> {len(cached_zips)} 件"
                    )
                    return cached_zips
        except Exception:
            pass

    parent_cache_root = os.path.dirname(cache_dir)
    os.makedirs(parent_cache_root, exist_ok=True)
    tmp_dir = f"{cache_dir}.tmp_{os.getpid()}"
    if os.path.exists(tmp_dir):
        shutil.rmtree(tmp_dir, ignore_errors=True)
    os.makedirs(tmp_dir, exist_ok=True)
    real_tmp = os.path.realpath(tmp_dir)

    extracted_paths: List[str] = []
    used_names: Set[str] = set()
    has_notion_content = False
    try:
        logger.info(
            f"📦 分割まとめZIPを展開中: {os.path.basename(abs_zip)} ({len(inner_zips)} 件の内包ZIP)..."
        )
        with zipfile.ZipFile(abs_zip, "r") as zf:
            for idx, entry in enumerate(inner_zips, start=1):
                base_name = posixpath.basename(entry.replace("\\", "/")) or f"part_{idx}.zip"
                # 制御文字やパストラバーサルを無害化
                base_name = base_name.replace("\x00", "_")
                if base_name in (".", ".."):
                    base_name = f"part_{idx}.zip"
                out_name = base_name if base_name not in used_names else f"{idx:03d}_{base_name}"
                used_names.add(out_name)
                out_path = os.path.join(tmp_dir, out_name)
                real_out = os.path.realpath(out_path)
                if os.path.commonpath([real_tmp, real_out]) != real_tmp:
                    raise ValueError(f"Unsafe inner ZIP entry path: {entry}")
                with zf.open(entry, "r") as src_f, open(out_path, "wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f, length=1024 * 1024)
                logger.info(f"  ... [{idx}/{len(inner_zips)}] 展開完了: {out_name}")

                with zipfile.ZipFile(out_path, "r") as inner_zf:
                    inner_names = inner_zf.namelist()
                    if any(n.lower().endswith((".html", ".csv")) for n in inner_names) or _list_bundle_inner_zips(inner_zf):
                        has_notion_content = True
                extracted_paths.append(out_path)

        final_paths: List[str] = []
        if os.path.exists(cache_dir):
            shutil.rmtree(cache_dir, ignore_errors=True)
        if not has_notion_content:
            # 添付ZIPのみをまとめたアーカイブだった場合は展開結果を破棄し、再チェック省略のため記録だけ残す
            shutil.rmtree(tmp_dir, ignore_errors=True)
            os.makedirs(cache_dir, exist_ok=True)
            with open(manifest_path, "w", encoding="utf-8") as mf:
                json.dump(
                    {
                        "is_bundle": False,
                        "source_path": abs_zip,
                        "size": size,
                        "mtime_ns": mtime_ns,
                    },
                    mf,
                    ensure_ascii=False,
                )
            return None

        for p_tmp in extracted_paths:
            final_paths.append(os.path.join(cache_dir, os.path.basename(p_tmp)))
        with open(os.path.join(tmp_dir, ".manifest.json"), "w", encoding="utf-8") as mf:
            json.dump(
                {
                    "is_bundle": True,
                    "source_path": abs_zip,
                    "size": size,
                    "mtime_ns": mtime_ns,
                    "extracted_zips": final_paths,
                },
                mf,
                ensure_ascii=False,
                indent=2,
            )
        os.replace(tmp_dir, cache_dir)
        return final_paths
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def expand_bundle_zips(zip_paths: Sequence[str], _depth: int = 0) -> List[str]:
    """分割エクスポートZIPを内包する外側まとめZIPを透過的に展開し、解析対象ZIPパス一覧を返す。"""
    if _depth >= 3:
        return list(zip_paths)
    expanded: List[str] = []
    seen_abs: Set[str] = set()
    for raw_p in zip_paths:
        if not raw_p or not os.path.isfile(raw_p):
            ap = os.path.abspath(raw_p) if raw_p else raw_p
            if ap not in seen_abs:
                seen_abs.add(ap)
                expanded.append(raw_p)
            continue
        inner_paths = _unpack_single_bundle_zip(raw_p)
        if inner_paths is None:
            ap = os.path.abspath(raw_p)
            if ap not in seen_abs:
                seen_abs.add(ap)
                expanded.append(raw_p)
        else:
            for sub_p in expand_bundle_zips(inner_paths, _depth=_depth + 1):
                ap = os.path.abspath(sub_p)
                if ap not in seen_abs:
                    seen_abs.add(ap)
                    expanded.append(sub_p)
    return expanded


class HtmlZipExtractor:
    """NotionのHTMLエクスポートZIPファイルを解析してPageNodeツリーを構築するクラス。"""

    def __init__(
        self,
        zip_path: str,
        global_db_csv_map: Optional[Dict[str, str]] = None,
        mark_unresolved: bool = True,
        global_db_csv_zip_map: Optional[Dict[str, str]] = None,
        global_attachment_index: Optional[Dict[str, Any]] = None,
        _preparsed_html_map: Optional[Dict[str, Dict[str, Any]]] = None,
        max_workers: Optional[int] = None,
        _skip_zip_verify: bool = False,
        global_has_uuid_page_htmls: bool = False,
    ):
        if max_workers is not None and max_workers < 1:
            raise ValueError(f"max_workers must be >= 1, got {max_workers}")
        self.zip_path = os.path.abspath(zip_path)
        self.global_db_csv_map = global_db_csv_map or {}
        self.global_db_csv_zip_map = global_db_csv_zip_map or {}
        self.global_attachment_index = global_attachment_index or {}
        self.global_has_uuid_page_htmls = bool(global_has_uuid_page_htmls)
        self._has_uuid_page_htmls = bool(global_has_uuid_page_htmls)
        self.mark_unresolved = mark_unresolved
        self._preparsed_html_map = _preparsed_html_map
        self.max_workers = max_workers
        self._resolved_attachments_count = 0
        self._suppress_attachment_progress_log = False
        self._inline_html_parsed_count = 0
        self._inline_html_total = 0
        self._inline_html_start_ts = 0.0
        self._inline_html_last_log_ts = 0.0
        self._tls = threading.local()
        if not os.path.exists(self.zip_path):
            raise FileNotFoundError(f"Export zip file not found: {self.zip_path}")
        if not os.path.isfile(self.zip_path):
            raise IsADirectoryError(f"Export zip path is not a file: {self.zip_path}")
        if not _skip_zip_verify:
            _get_cached_thread_zipfile(self.zip_path)

    def _record_attachment_loaded(self, detail_msg: str):
        """添付ファイル解決ログはDEBUGに抑え、INFOには500件ごとの集約進捗のみ出力する。"""
        logger.debug(detail_msg)
        self._resolved_attachments_count += 1
        if not getattr(self, "_suppress_attachment_progress_log", False) and self._resolved_attachments_count % 500 == 0:
            logger.info(
                f"  ⏳ 添付解決進捗 ({os.path.basename(self.zip_path)}): {self._resolved_attachments_count} 件"
            )

    def _maybe_log_db_build_progress(self, force: bool = False) -> None:
        """DB行結合・単独CSV DB構築の進捗を時間間引き（3秒間隔）で集約出力する。"""
        start_ts = getattr(self, "_tree_build_start_ts", 0.0)
        if start_ts <= 0.0:
            return
        now = time.monotonic()
        last_ts = getattr(self, "_tree_build_last_log_ts", start_ts)
        if not force and (now - last_ts < 3.0):
            return
        db_cnt = getattr(self, "_attached_db_count", 0)
        standalone_cnt = getattr(self, "_standalone_db_count", 0)
        if not force and db_cnt == 0 and standalone_cnt == 0:
            return
        row_cnt = getattr(self, "_attached_db_row_total", 0)
        att_cnt = getattr(self, "_resolved_attachments_count", 0)
        elapsed = max(0.0, now - start_ts)
        logger.info(
            f"  ⏳ DB行結合進捗 ({os.path.basename(self.zip_path)}): "
            f"DB={db_cnt}件/{row_cnt}行, 単独CSV={standalone_cnt}件, 添付解決={att_cnt}件 (経過={elapsed:.1f}s)"
        )
        self._tree_build_last_log_ts = now

    @staticmethod
    def _strip_html_title_base(html_path: str) -> Tuple[str, bool]:
        """HTMLパスから末尾UUIDを除去したベースパスと、タイトル部が非空か否かを返す。
        無題ページ（`<space><32hex>.html` / `<32hex>.html`）で親フォルダ自身が誤認されるのを防ぐ。
        """
        norm_p = html_path.replace("\\", "/")
        dir_part, base_part = posixpath.split(norm_p)
        prefix = f"{dir_part}/" if dir_part else ""
        m_uid = re.match(r"^(.*?)\s+[0-9a-fA-F]{32}\.html$", base_part)
        if m_uid:
            title_part = m_uid.group(1)
            has_title = bool(title_part.strip())
            return f"{prefix}{title_part}", has_title
        if re.match(r"^[0-9a-fA-F]{32}\.html$", base_part):
            return prefix.rstrip("/"), False
        stem = os.path.splitext(base_part)[0]
        return f"{prefix}{stem}", bool(stem.strip())

    @staticmethod
    def _compute_child_dir_candidates(parent_html_file: str) -> List[str]:
        """親HTMLファイルに対応する Notion エクスポート仕様の子ディレクトリ候補リストを返す。"""
        norm_parent = parent_html_file.replace("\\", "/")
        stripped_base, has_title = HtmlZipExtractor._strip_html_title_base(norm_parent)

        parent_base_uids = UUID_PATTERN.findall(posixpath.basename(norm_parent))
        raw_uid = re.sub(r"[^0-9a-fA-F]", "", parent_base_uids[-1]).lower() if parent_base_uids else ""

        dir_candidates: List[str] = []
        if has_title:
            if len(raw_uid) == 32:
                for cand in (
                    f"{stripped_base} {raw_uid[:4]}-{raw_uid[-4:]}/",
                    f"{stripped_base} {raw_uid}/",
                    os.path.splitext(norm_parent)[0] + "/",
                ):
                    if cand not in dir_candidates:
                        dir_candidates.append(cand)
            unsuffixed_sub_dir = f"{stripped_base}/"
            if unsuffixed_sub_dir not in dir_candidates:
                dir_candidates.append(unsuffixed_sub_dir)
        else:
            # タイトルが空のページ（` <32hex>.html` 等）は親ディレクトリ自身を子フォルダ候補にしてはならない
            dir_part = posixpath.dirname(norm_parent)
            prefix = f"{dir_part}/" if dir_part else ""
            if len(raw_uid) == 32:
                for cand in (
                    f"{prefix} {raw_uid[:4]}-{raw_uid[-4:]}/",
                    os.path.splitext(norm_parent)[0] + "/",
                ):
                    if cand not in dir_candidates:
                        dir_candidates.append(cand)
            else:
                dir_candidates.append(os.path.splitext(norm_parent)[0] + "/")
        return dir_candidates

    def extract_root_nodes(self, include_deeper_unparented: bool = False) -> List[PageNode]:
        """ZIPファイル全体を解析し、親HTML/DBがZIP内に存在しないルートPageNodeリストを返す。"""
        if not getattr(self, "_skip_bundle_check", False):
            expanded_paths = expand_bundle_zips([self.zip_path])
            if len(expanded_paths) > 1:
                tree = MultiZipExtractor(expanded_paths, max_workers=self.max_workers).extract_tree()
                if getattr(tree, "_is_virtual_container", False):
                    return list(tree.children or [])
                return [tree]
            if len(expanded_paths) == 1 and os.path.abspath(expanded_paths[0]) != os.path.abspath(self.zip_path):
                sub_ext = HtmlZipExtractor(
                    expanded_paths[0],
                    global_db_csv_map=self.global_db_csv_map,
                    mark_unresolved=self.mark_unresolved,
                    global_db_csv_zip_map=self.global_db_csv_zip_map,
                    global_attachment_index=self.global_attachment_index,
                    _preparsed_html_map=self._preparsed_html_map,
                    max_workers=self.max_workers,
                    _skip_zip_verify=True,
                    global_has_uuid_page_htmls=self.global_has_uuid_page_htmls,
                )
                setattr(sub_ext, "_skip_bundle_check", True)
                return sub_ext.extract_root_nodes(include_deeper_unparented=include_deeper_unparented)
        self._resolved_attachments_count = 0
        self._standalone_db_count = 0
        self._attached_db_count = 0
        self._attached_db_row_total = 0
        self._zero_row_collection_count = 0
        self._tree_build_start_ts = time.monotonic()
        self._tree_build_last_log_ts = self._tree_build_start_ts
        logger.info(f"Opening and scanning Notion HTML export ZIP: {self.zip_path}")
        zf, _ = _get_cached_thread_zipfile(self.zip_path)
        if True:
            file_list = zf.namelist()
            self._file_list = file_list
            self._file_set = set(file_list)
            self._name_map = {f.replace("\\", "/"): f for f in file_list}
            self._nfc_name_map = {unicodedata.normalize("NFC", k): v for k, v in self._name_map.items()}
            self._basename_map: Dict[str, str] = {}
            self._nfc_basename_map: Dict[str, List[str]] = {}
            for norm_f, orig_f in self._name_map.items():
                bname = os.path.basename(norm_f)
                self._basename_map.setdefault(bname, orig_f)
                nfc_bname = unicodedata.normalize("NFC", bname)
                self._nfc_basename_map.setdefault(nfc_bname, []).append(orig_f)

            from collections import defaultdict
            self._dir_direct_children = defaultdict(list)
            self._known_dirs: Set[str] = set()
            for f in file_list:
                norm_f = f.replace("\\", "/")
                parent = os.path.dirname(norm_f)
                parent_key = (parent.rstrip("/") + "/") if parent else ""
                self._dir_direct_children[parent_key].append(f)
                cur = parent
                while cur:
                    dk = cur.rstrip("/") + "/"
                    if dk in self._known_dirs:
                        break
                    self._known_dirs.add(dk)
                    cur = os.path.dirname(cur)

            # 1. HTMLファイルとCSVファイルをインデックス化
            all_html_files = [f for f in file_list if f.lower().endswith(".html")]
            uuid_html_files = [f for f in all_html_files if is_notion_page_html_filename(f)]
            self._has_uuid_page_htmls = bool(self.global_has_uuid_page_htmls or uuid_html_files)
            html_files = uuid_html_files if self._has_uuid_page_htmls else all_html_files
            csv_files = [f for f in file_list if f.endswith(".csv")]

            # 2. ルートHTMLファイルおよび最浅DB CSVの特定
            root_candidates = sorted(html_files, key=lambda f: (f.replace("\\", "/").count("/"), f))
            sorted_csv_files = sorted(csv_files, key=lambda x: (1 if x.endswith("_all.csv") else 0, x))

            def _is_root_db_csv_candidate(c_path: str) -> bool:
                b_name = os.path.basename(c_path)
                if re.search(r"\s+[0-9a-fA-F]{32}(?:_all)?\.csv$", b_name, re.IGNORECASE):
                    return True
                fake_html = re.sub(r"_all$", "", os.path.splitext(c_path.replace("\\", "/"))[0]) + ".html"
                for cand_dir in self._compute_child_dir_candidates(fake_html):
                    if cand_dir in self._known_dirs or self._dir_direct_children.get(cand_dir):
                        return True
                return False

            db_csv_candidates = [c for c in sorted_csv_files if _is_root_db_csv_candidate(c)]
            if not root_candidates and not db_csv_candidates:
                if include_deeper_unparented:
                    return []
                raise ValueError("No HTML files found in ZIP archive.")

            min_html_depth = root_candidates[0].replace("\\", "/").count("/") if root_candidates else 10**9
            min_csv_depth = (
                min(c.replace("\\", "/").count("/") for c in db_csv_candidates)
                if db_csv_candidates
                else 10**9
            )
            min_depth = min(min_html_depth, min_csv_depth)
            top_root_files = [f for f in root_candidates if f.replace("\\", "/").count("/") == min_depth]
            if top_root_files:
                logger.info(
                    f"Identified shallowest HTML file(s): {top_root_files[0]}"
                    + (f" (+{len(top_root_files) - 1} at depth {min_depth})" if len(top_root_files) > 1 else "")
                )

            # 3. データベースの特定: CSVファイルと同名(拡張子違い)のHTML、またはUUID一致するCSVをデータベースと判定
            db_csv_map = _build_zip_db_csv_map(file_list, base_db_csv_map=self.global_db_csv_map)
            logger.info(f"Detected {len(db_csv_map)} database CSV mappings in ZIP.")

            # 単一ZIPでもHTML件数が閾値以上ならマルチコア並列プリパースを実行
            if self._preparsed_html_map is None:
                try:
                    mp_min_files = int((os.environ.get("NOTION_MIG_ZIP_MP_MIN_FILES") or "80").strip())
                except ValueError:
                    mp_min_files = 80
                if len(html_files) >= mp_min_files and _resolve_zip_parse_workers(len(html_files), self.max_workers) >= 2:
                    preparsed_all = _preparse_htmls_multiprocess(
                        [(self.zip_path, hf) for hf in html_files],
                        base_global_db_csv_map=db_csv_map,
                        global_db_csv_zip_map=self.global_db_csv_zip_map,
                        global_attachment_index=self.global_attachment_index,
                        mark_unresolved=self.mark_unresolved,
                        max_workers=self.max_workers,
                    )
                    self._preparsed_html_map = preparsed_all.get(self.zip_path) or {}
                    if not self._preparsed_html_map:
                        self._preparsed_html_map = None

            self._inline_html_parsed_count = 0
            self._inline_html_total = len(html_files) if self._preparsed_html_map is None else 0
            self._inline_html_start_ts = time.monotonic()
            self._inline_html_last_log_ts = self._inline_html_start_ts

            # 4. 浅い階層から順に未到達（親HTML/DBがZIP内に存在しない）全PageNodeを構築
            self._consumed_files: Set[str] = set()
            root_nodes: List[PageNode] = []
            seen_root_ids: Set[str] = set()
            seen_root_bases: Set[str] = set()

            ordered_items: List[Tuple[int, int, str, str]] = []
            for rf in root_candidates:
                ordered_items.append((rf.replace("\\", "/").count("/"), 0, rf, "html"))
            for rc in db_csv_candidates:
                ordered_items.append((rc.replace("\\", "/").count("/"), 1, rc, "csv"))
            ordered_items.sort()

            try:
                for item_depth, _, item_path, item_kind in ordered_items:
                    if not include_deeper_unparented and item_depth != min_depth:
                        continue
                    if item_path in self._consumed_files:
                        continue
                    if item_kind == "html":
                        rn = self._build_page_node(zf, item_path, db_csv_map)
                        root_nodes.append(rn)
                        seen_root_bases.add(re.sub(r"_all$", "", os.path.splitext(item_path.replace("\\", "/"))[0]))
                        if getattr(rn, "id", None):
                            seen_root_ids.add(normalize_id(rn.id))
                    else:
                        clean_base = re.sub(r"_all$", "", os.path.splitext(item_path.replace("\\", "/"))[0])
                        rc_uids = extract_uuids(item_path)
                        rc_norm_id = normalize_id(rc_uids[-1]) if rc_uids else ""
                        if clean_base in seen_root_bases or (rc_norm_id and rc_norm_id in seen_root_ids):
                            continue
                        db_root = self._build_database_node_from_csv(zf, item_path, db_csv_map=db_csv_map)
                        if item_depth > min_depth:
                            setattr(db_root, "_zip_deeper_csv_root", True)
                        root_nodes.append(db_root)
                        seen_root_bases.add(clean_base)
                        if getattr(db_root, "id", None):
                            seen_root_ids.add(normalize_id(db_root.id))
            finally:
                # 消費済み／未到達のプリパースキャッシュを解放
                self._preparsed_html_map = None
            build_elapsed = max(0.0, time.monotonic() - getattr(self, "_tree_build_start_ts", time.monotonic()))
            html_root_cnt = sum(1 for rn in root_nodes if not getattr(rn, "_is_synthetic_csv_db", False))
            csv_root_cnt = len(root_nodes) - html_root_cnt
            zero_view_cnt = getattr(self, "_zero_row_collection_count", 0)
            zero_view_sfx = f", 0件View={zero_view_cnt}件" if zero_view_cnt > 0 else ""
            logger.info(
                f"✅ ZIPツリー構築完了 ({os.path.basename(self.zip_path)}): "
                f"ルート={len(root_nodes)}件 (HTML={html_root_cnt}, 単独CSV={csv_root_cnt}), "
                f"DB結合={self._attached_db_count}件/{self._attached_db_row_total}行, "
                f"添付解決={self._resolved_attachments_count}件{zero_view_sfx} "
                f"(所要={build_elapsed:.1f}s)"
            )
            if self.mark_unresolved:
                for rn in root_nodes:
                    mark_unresolved_external_references(rn)
            return root_nodes

    def extract_tree(self) -> PageNode:
        """ZIPファイル全体を解析し、ルートPageNodeを返す。"""
        root_nodes = self.extract_root_nodes()
        if len(root_nodes) == 1:
            return root_nodes[0]
        container = PageNode(
            id="multi_block_root_page",
            title=os.path.splitext(os.path.basename(self.zip_path))[0],
            node_type="page",
            icon="🌐",
            properties={},
            blocks=[],
            children=root_nodes,
        )
        setattr(container, "_is_virtual_container", True)
        return container

    def _extract_icon_from_soup(self, soup: BeautifulSoup) -> Optional[str]:
        """BeautifulSoupオブジェクトからNotionのページアイコン（絵文字またはNotion標準SVG）を抽出する。"""
        from src.icon_mapper import resolve_notion_icon_to_emoji, is_unicode_emoji

        # 1. meta[name=data-notion-page-icon] または link[rel=icon]
        icon_meta = soup.find("meta", attrs={"name": "data-notion-page-icon"})
        if icon_meta and icon_meta.get("content"):
            icon = resolve_notion_icon_to_emoji(icon_meta["content"])
            if icon:
                return icon

        icon_link = soup.find("link", attrs={"rel": lambda r: r and "icon" in (r if isinstance(r, list) else [r])})
        if icon_link and icon_link.get("href"):
            icon = resolve_notion_icon_to_emoji(icon_link["href"])
            if icon:
                return icon

        # 2. article または div.page の data-notion-page-icon / data-icon 属性
        page_art = (
            soup.find("article", class_=lambda c: c and "page" in c)
            or soup.find("article")
            or soup.find(class_="page")
        )
        if page_art:
            for attr_name in ("data-notion-page-icon", "data-icon", "data-emoji"):
                if page_art.get(attr_name):
                    icon = resolve_notion_icon_to_emoji(page_art[attr_name])
                    if icon:
                        return icon

        # 3. page-header-icon コンテナ内の探索
        header_icon_div = soup.find(class_=lambda c: c and "page-header-icon" in c)
        if header_icon_div:
            for attr_name in ("data-notion-page-icon", "data-icon", "data-emoji"):
                if header_icon_div.get(attr_name):
                    icon = resolve_notion_icon_to_emoji(header_icon_div[attr_name])
                    if icon:
                        return icon
            img = header_icon_div.find("img")
            if img:
                for attr_name in ("src", "data-src", "alt"):
                    if img.get(attr_name):
                        icon = resolve_notion_icon_to_emoji(img[attr_name])
                        if icon:
                            return icon
            icon_span = header_icon_div.find("span", class_="icon") or header_icon_div.find("span")
            if icon_span:
                for attr_name in ("data-emoji", "data-icon", "aria-label"):
                    if icon_span.get(attr_name):
                        icon = resolve_notion_icon_to_emoji(icon_span[attr_name])
                        if icon:
                            return icon
                txt = icon_span.get_text(strip=True)
                if txt:
                    icon = resolve_notion_icon_to_emoji(txt)
                    if icon:
                        return icon
            txt = header_icon_div.get_text(strip=True)
            if txt:
                icon = resolve_notion_icon_to_emoji(txt)
                if icon:
                    return icon

        # 4. header コンテナ内の探索 (プロパティテーブル内 .property-icon は除外)
        header = soup.find("header")
        if header:
            for img in header.find_all("img"):
                if "page-cover-image" in (img.get("class") or []):
                    continue
                if img.find_parent("table", class_="properties"):
                    continue
                for attr_name in ("src", "alt"):
                    if img.get(attr_name):
                        icon = resolve_notion_icon_to_emoji(img[attr_name])
                        if icon:
                            return icon
            for icon_span in header.find_all("span", class_="icon"):
                if "property-icon" in (icon_span.get("class") or []) or icon_span.find_parent("table", class_="properties"):
                    continue
                if icon_span.get("data-emoji"):
                    icon = resolve_notion_icon_to_emoji(icon_span["data-emoji"])
                    if icon:
                        return icon
                txt = icon_span.get_text(strip=True)
                if txt:
                    icon = resolve_notion_icon_to_emoji(txt)
                    if icon:
                        return icon

        return None

    def _extract_cover_from_soup(
        self,
        soup: BeautifulSoup,
        zf: Optional[zipfile.ZipFile] = None,
        current_dir: str = "",
        html_file: str = "",
    ) -> Optional[Dict[str, Any]]:
        """HTMLの <img class="page-cover-image"> からカバー画像情報と垂直表示位置(position)を抽出する。"""
        cover_img = soup.find("img", class_="page-cover-image")
        if not cover_img or not cover_img.get("src"):
            return None
        cover_src = str(cover_img["src"]).strip()
        if not cover_src:
            return None

        position = 50
        style_attr = str(cover_img.get("style") or "")
        m_pos = re.search(r"object-position\s*:\s*[^;]*?(\d+(?:\.\d+)?)%", style_attr, re.IGNORECASE)
        if m_pos:
            try:
                position = max(0, min(100, int(round(float(m_pos.group(1))))))
            except Exception:
                position = 50

        if cover_src.lower().startswith(("http://", "https://")):
            return {
                "type": "external",
                "external": {"url": cover_src},
                "position": position,
            }

        data_uri_info = self._parse_data_uri(cover_src)
        if data_uri_info:
            data_bytes, data_fname, _mime = data_uri_info
            return {
                "type": "file",
                "file": {"url": data_fname},
                "_local_bytes": data_bytes,
                "_filename": unicodedata.normalize("NFC", data_fname),
                "position": position,
            }

        if zf is not None:
            raw_bytes, resolved_path = self._read_zip_attachment_bytes(zf, current_dir, cover_src)
            if raw_bytes is None and html_file:
                raw_bytes, resolved_path = self._read_cover_from_page_dirs(zf, html_file, cover_src)
            if raw_bytes is not None:
                fname = os.path.basename(urllib.parse.unquote(resolved_path or cover_src).split("?", 1)[0].split("#", 1)[0])
                return {
                    "type": "file",
                    "file": {"url": resolved_path or cover_src},
                    "_local_bytes": raw_bytes,
                    "_filename": unicodedata.normalize("NFC", fname),
                    "position": position,
                }

        if cover_src.startswith("/images/"):
            return {
                "type": "external",
                "external": {"url": f"https://www.notion.so{cover_src}"},
                "position": position,
            }

        clean_local = urllib.parse.unquote(cover_src.split("?", 1)[0].split("#", 1)[0]).strip()
        fname = os.path.basename(clean_local.replace("\\", "/")) or "cover.png"
        return {
            "type": "file",
            "file": {"url": cover_src},
            "_missing_in_zip": True,
            "_filename": unicodedata.normalize("NFC", fname),
            "position": position,
        }

    def _parse_single_html_payload(
        self,
        zf: zipfile.ZipFile,
        html_file: str,
        db_csv_map: Dict[str, str],
        force_parse_body: bool = False,
    ) -> Dict[str, Any]:
        """単一HTMLファイルをパースし、再帰構築・DB行統合に必要な属性辞書を返す。"""
        raw_html = self._decode_text_bytes(zf.read(html_file))
        soup = BeautifulSoup(raw_html, _BS4_PARSER)

        uid_matches = UUID_PATTERN.findall(html_file)
        node_id = normalize_id(uid_matches[-1]) if uid_matches else "root"

        title = "Untitled Page"
        title_el = soup.find("title") or soup.find(class_="page-title")
        if title_el:
            title = title_el.text.strip()
        title = re.sub(r"\s*\([^)]*\.html\)$", "", title).strip()
        title = urllib.parse.unquote(title)

        icon = self._extract_icon_from_soup(soup)
        has_explicit_icon = bool(icon)
        cover = self._extract_cover_from_soup(
            soup, zf=zf, current_dir=os.path.dirname(html_file), html_file=html_file
        )

        header_description = ""
        header_el = soup.find("header")
        if header_el:
            for desc_el in header_el.find_all(
                class_=lambda c: c and any(
                    ("page-description" in cls or cls == "description") and "verif" not in cls
                    for cls in (c if isinstance(c, list) else [c])
                )
            ):
                txt = desc_el.get_text("\n", strip=True)
                if txt:
                    header_description = txt
                    break

        is_database = (node_id in db_csv_map) and not force_parse_body
        if is_database:
            if not icon:
                icon = "🗄️"
            if title in ("Untitled Page", "Untitled", ""):
                title = "Untitled Database"

        blocks: List[Dict[str, Any]] = []
        page_body = soup.find(class_="page-body")
        if page_body and not is_database:
            tls = getattr(self, "_tls", None)
            prev_cands = getattr(tls, "current_child_dir_candidates", None) if tls is not None else None
            if tls is not None:
                tls.current_child_dir_candidates = self._compute_child_dir_candidates(html_file)
            try:
                blocks = self._parse_elements_to_blocks(page_body, zf, os.path.dirname(html_file), db_csv_map=db_csv_map)
            finally:
                if tls is not None:
                    tls.current_child_dir_candidates = prev_cands
            dom_collections = [
                cc for cc in page_body.find_all("div", class_="collection-content")
                if not cc.find_parent("div", class_="collection-content")
            ]
            if dom_collections:
                def _count_child_dbs(blks: List[Dict[str, Any]]) -> int:
                    cnt = 0
                    for blk in blks or []:
                        if isinstance(blk, dict):
                            if blk.get("type") == "child_database":
                                cnt += 1
                            if blk.get("children_blocks"):
                                cnt += _count_child_dbs(blk["children_blocks"])
                    return cnt
                ext_cnt = _count_child_dbs(blocks)
                if ext_cnt < len(dom_collections):
                    parents_info = [
                        f"{cc.parent.name if cc.parent else None}(class={cc.parent.get('class') if cc.parent else None}, id={cc.get('id')})"
                        for cc in dom_collections
                    ]
                    logger.debug(
                        f"[HTML-EXTRACT] Unextracted div.collection-content in [{title}] ({html_file}): "
                        f"dom={len(dom_collections)}, extracted_child_db={ext_cnt}, parents={parents_info}"
                    )

        comments = self._extract_page_comments(soup)

        col_html_types: Dict[str, str] = {}
        prop_table = soup.find("table", class_="properties")
        page_properties = self._extract_properties_from_table(prop_table, col_types_out=col_html_types)
        if is_database:
            if has_explicit_icon:
                page_properties["_db_has_explicit_icon"] = True
            if header_description:
                page_properties["_db_description"] = header_description

        ext_synced = collect_external_synced_blocks_from_blocks(blocks)
        dir_cands = self._compute_child_dir_candidates(html_file)
        child_ref_ids: Set[str] = set()
        if not is_database and raw_html:
            dir_basenames = {unicodedata.normalize("NFC", os.path.basename(d.rstrip("/"))) for d in dir_cands if d}
            for m_href in re.finditer(r'href=["\']([^"\']+)["\']', raw_html, re.IGNORECASE):
                raw_href = m_href.group(1).strip()
                if not raw_href or raw_href.startswith(("http://", "https://", "#", "mailto:", "tel:")):
                    continue
                clean_href = urllib.parse.unquote(raw_href.split("?", 1)[0].split("#", 1)[0]).replace("\\", "/").lstrip("./")
                if "/" not in clean_href:
                    continue
                first_seg = unicodedata.normalize("NFC", clean_href.split("/", 1)[0])
                if first_seg in dir_basenames:
                    for u in UUID_PATTERN.findall(clean_href):
                        child_ref_ids.add(normalize_id(u))

        soup.decompose()
        return {
            "node_id": node_id,
            "is_database": is_database,
            "title": title,
            "icon": icon,
            "has_explicit_icon": has_explicit_icon,
            "cover": cover,
            "blocks": blocks,
            "comments": comments,
            "page_properties": page_properties,
            "col_html_types": col_html_types,
            "ext_synced": ext_synced,
            "dir_cands": dir_cands,
            "child_ref_ids": child_ref_ids,
        }

    def _consume_preparsed_payload(
        self,
        zf: zipfile.ZipFile,
        html_file: str,
        db_csv_map: Dict[str, str],
        force_parse_body: bool = False,
    ) -> Dict[str, Any]:
        preparsed_map = getattr(self, "_preparsed_html_map", None)
        parsed = preparsed_map.pop(html_file, None) if preparsed_map is not None else None
        if parsed is not None and not (force_parse_body and parsed.get("is_database")):
            for lvl, msg in parsed.pop("logs", None) or ():
                logger.log(lvl, msg)
            att_inc = int(parsed.pop("resolved_attachments_count", 0) or 0)
            if att_inc > 0:
                prev_cnt = self._resolved_attachments_count
                self._resolved_attachments_count += att_inc
                if prev_cnt // 500 < self._resolved_attachments_count // 500:
                    logger.info(
                        f"  ⏳ 添付解決進捗 ({os.path.basename(self.zip_path)}): "
                        f"{(self._resolved_attachments_count // 500) * 500} 件"
                    )
            return parsed
        payload = self._parse_single_html_payload(zf, html_file, db_csv_map, force_parse_body=force_parse_body)
        if getattr(self, "_inline_html_total", 0) >= 80:
            self._inline_html_parsed_count += 1
            now = time.monotonic()
            if (
                self._inline_html_parsed_count == self._inline_html_total
                or self._inline_html_parsed_count % 100 == 0
                or now - self._inline_html_last_log_ts >= 3.0
            ):
                elapsed = max(0.001, now - self._inline_html_start_ts)
                rate = self._inline_html_parsed_count / elapsed
                pct = min(100.0, (self._inline_html_parsed_count * 100.0) / self._inline_html_total)
                logger.info(
                    f"  ⏳ HTML解析進捗 ({os.path.basename(self.zip_path)}): "
                    f"{self._inline_html_parsed_count}/{self._inline_html_total} 件 "
                    f"({pct:.1f}%, {rate:.1f} pages/s)"
                )
                self._inline_html_last_log_ts = now
        return payload

    def _build_page_node(
        self,
        zf: zipfile.ZipFile,
        html_file: str,
        db_csv_map: Dict[str, str],
        parent_dir: str = "",
    ) -> PageNode:
        """指定されたHTMLファイルをパースしてPageNodeを構築し、配下の子ページ・子DBを再帰的に紐付ける。"""
        if hasattr(self, "_consumed_files"):
            self._consumed_files.add(html_file)

        parsed = self._consume_preparsed_payload(zf, html_file, db_csv_map)
        node_id = parsed["node_id"]
        is_database = parsed["is_database"]
        node_type = "database" if is_database else "page"
        title = parsed["title"]
        icon = parsed["icon"]
        cover = parsed["cover"]
        blocks = parsed["blocks"]
        comments = parsed["comments"]
        page_properties = parsed["page_properties"]
        ext_synced = parsed["ext_synced"]
        dir_cands = parsed["dir_cands"]
        child_ref_ids = parsed["child_ref_ids"]

        page_created_by = None
        page_last_edited_by = None
        for p_val in page_properties.values():
            if isinstance(p_val, dict):
                if p_val.get("type") == "created_by" and not page_created_by:
                    users_list = p_val.get("users") or []
                    if users_list:
                        page_created_by = users_list[0]
                elif p_val.get("type") == "last_edited_by" and not page_last_edited_by:
                    users_list = p_val.get("users") or []
                    if users_list:
                        page_last_edited_by = users_list[0]

        if ext_synced:
            logger.warning(
                f"External/unexpanded synced_block detected in [{title}] ({node_id}): {len(ext_synced)} block(s)"
            )

        node = PageNode(
            id=node_id,
            title=title,
            node_type=node_type,
            icon=icon,
            cover=cover,
            properties=page_properties,
            blocks=blocks,
            children=[],
            comments=comments,
            created_by=page_created_by,
            last_edited_by=page_last_edited_by,
            external_synced_blocks=ext_synced,
        )
        setattr(node, "_source_html_path", html_file.replace("\\", "/"))
        setattr(node, "_child_dir_candidates", dir_cands)
        if child_ref_ids:
            setattr(node, "_child_dir_ref_ids", child_ref_ids)

        # データベースの場合、CSVから各行レコードを抽出して子ノードとして追加
        if is_database:
            csv_path = db_csv_map[node_id]
            if hasattr(self, "_consumed_files"):
                self._consumed_files.add(csv_path)
            self._attach_database_rows(zf, node, csv_path, html_file, db_csv_map=db_csv_map)
            return node

        # 通常ページの場合、同名フォルダ内の子ページ/子データベースを走査
        node.children.extend(self._collect_child_nodes_in_dir(zf, html_file, db_csv_map))
        return node

    def _collect_child_nodes_in_dir(
        self,
        zf: zipfile.ZipFile,
        parent_html_file: str,
        db_csv_map: Dict[str, str],
        parent_raw_html: Optional[str] = None,
    ) -> List[PageNode]:
        """親HTMLファイルと同名のサブフォルダ内にある子ページ(.html)および単独DB(.csv)を再帰構築する。"""
        import html as _html
        import unicodedata as _ud

        dir_candidates = self._compute_child_dir_candidates(parent_html_file)
        stripped_base, parent_has_title = self._strip_html_title_base(parent_html_file)
        unsuffixed_sub_dir = f"{stripped_base}/" if parent_has_title else dir_candidates[-1]

        has_dir_map = hasattr(self, "_dir_direct_children")
        dir_map = getattr(self, "_dir_direct_children", {})
        sub_dir = unsuffixed_sub_dir
        dir_children = None
        for cand in dir_candidates:
            cand_children = dir_map.get(cand)
            if cand_children:
                sub_dir = cand
                dir_children = list(cand_children)
                break

        if dir_children is None and not has_dir_map:
            namelist = getattr(self, "_file_list", None) or zf.namelist()
            for cand in dir_candidates:
                matched = [
                    f for f in namelist
                    if f.startswith(cand) and f != parent_html_file and len(f[len(cand):].split("/")) == 1
                ]
                if matched:
                    sub_dir = cand
                    dir_children = matched
                    break

        if dir_children is None:
            dir_children = []

        def _extract_html_link_refs(raw_html: str) -> Tuple[Set[str], Set[str]]:
            ref_uuids: Set[str] = set()
            ref_basenames: Set[str] = set()
            for m_href in re.finditer(r'(?:href|src)=["\']([^"\']+)["\']', raw_html, re.IGNORECASE):
                href_clean = _html.unescape(urllib.parse.unquote(m_href.group(1).split("?", 1)[0].split("#", 1)[0]))
                b_name = _ud.normalize("NFC", os.path.basename(href_clean))
                if b_name:
                    ref_basenames.add(b_name)
                for u in UUID_PATTERN.findall(href_clean):
                    ref_uuids.add(normalize_id(u))
            for u in UUID_PATTERN.findall(re.sub(r"<pre\b[^>]*>.*?</pre>", " ", raw_html or "", flags=re.IGNORECASE | re.DOTALL)):
                ref_uuids.add(normalize_id(u))
            return ref_uuids, ref_basenames

        parent_raw = ""
        # 同一親ディレクトリ内に同名HTML（同じ stripped_base に帰着する兄弟）が複数あり、
        # かつ共有の無印フォルダ `{タイトル}/` を参照している場合は、各親HTML内のリンク有無で所属先を切り分ける
        if parent_has_title and sub_dir == unsuffixed_sub_dir and dir_children:
            if parent_raw_html is not None:
                parent_raw = parent_raw_html
            else:
                try:
                    parent_raw = self._decode_text_bytes(zf.read(parent_html_file))
                except Exception:
                    parent_raw = ""
            parent_dir_path = os.path.dirname(parent_html_file.replace("\\", "/"))
            parent_dir_key = (parent_dir_path.rstrip("/") + "/") if parent_dir_path else ""
            sibling_entries = dir_map.get(parent_dir_key)
            if sibling_entries is None and not has_dir_map:
                file_list = getattr(self, "_file_list", None) or zf.namelist()
                sibling_entries = [
                    f for f in file_list
                    if ((os.path.dirname(f.replace("\\", "/")).rstrip("/") + "/") if os.path.dirname(f.replace("\\", "/")) else "") == parent_dir_key
                ]
            elif sibling_entries is None:
                sibling_entries = []
            competing_siblings: List[str] = []
            for sib in sibling_entries:
                if not sib.endswith(".html") or sib == parent_html_file:
                    continue
                sib_stripped, sib_has_title = self._strip_html_title_base(sib)
                if not sib_has_title or sib_stripped != stripped_base:
                    continue
                sib_uids = UUID_PATTERN.findall(os.path.basename(sib))
                sib_uid = re.sub(r"[^0-9a-fA-F]", "", sib_uids[-1]).lower() if sib_uids else ""
                has_own_suffixed_dir = False
                if len(sib_uid) == 32:
                    for own_cand in (
                        f"{stripped_base} {sib_uid[:4]}-{sib_uid[-4:]}/",
                        f"{stripped_base} {sib_uid}/",
                        os.path.splitext(sib)[0] + "/",
                    ):
                        if dir_map.get(own_cand):
                            has_own_suffixed_dir = True
                            break
                if not has_own_suffixed_dir:
                    competing_siblings.append(sib)

            if competing_siblings:
                self_uuids, self_basenames = _extract_html_link_refs(parent_raw)
                other_uuids: Set[str] = set()
                other_basenames: Set[str] = set()
                other_raws: List[str] = []
                for sib in competing_siblings:
                    try:
                        sib_raw = self._decode_text_bytes(zf.read(sib))
                        s_u, s_b = _extract_html_link_refs(sib_raw)
                        other_uuids.update(s_u)
                        other_basenames.update(s_b)
                        other_raws.append(sib_raw)
                    except Exception:
                        continue

                is_primary_sibling = parent_html_file == min([parent_html_file] + competing_siblings)
                filtered_children: List[str] = []
                for f in dir_children:
                    is_page_html_cand = f.lower().endswith(".html") and (
                        is_notion_page_html_filename(f) or not self._has_uuid_page_htmls
                    )
                    if not (is_page_html_cand or f.endswith(".csv")):
                        filtered_children.append(f)
                        continue
                    f_base_norm = _ud.normalize("NFC", os.path.basename(urllib.parse.unquote(f)))
                    f_uids = UUID_PATTERN.findall(os.path.basename(f))
                    f_norm_id = normalize_id(f_uids[-1]) if f_uids else ""
                    in_self = (bool(f_norm_id) and f_norm_id in self_uuids) or (f_base_norm in self_basenames)
                    in_other = (bool(f_norm_id) and f_norm_id in other_uuids) or (f_base_norm in other_basenames)
                    if not in_self and not in_other:
                        f_title_guess = re.sub(r"\s+[0-9a-fA-F]{32}(?:_all)?\.(?:html|csv)$", "", f_base_norm).strip()
                        if f_title_guess:
                            in_self = f_title_guess in parent_raw
                            in_other = any(f_title_guess in sr for sr in other_raws)
                    if in_self or (not in_other and is_primary_sibling):
                        filtered_children.append(f)
                dir_children = filtered_children

        # 親HTML内で添付リンクとして参照されている .csv / 非UUID .html ファイル名を収集
        # （添付ファイルをサブページや単独DBと誤認しないため）
        attached_csv_names: Set[str] = set()
        attached_html_names: Set[str] = set()
        try:
            for m_href in re.finditer(r'(<a\b[^>]*\bhref=["\']([^"\']+\.(?:csv|html)(?:[?#][^"\']*)?)["\'][^>]*>)', parent_raw, re.IGNORECASE):
                a_open_tag = m_href.group(1)
                href_raw = m_href.group(2)
                href_clean = _html.unescape(urllib.parse.unquote(href_raw.split("?", 1)[0].split("#", 1)[0]))
                b_name = _ud.normalize("NFC", os.path.basename(href_clean))
                if not b_name:
                    continue
                if href_clean.lower().endswith(".csv"):
                    attached_csv_names.add(b_name)
                elif href_clean.lower().endswith(".html"):
                    if "data-notion-page-id" not in a_open_tag.lower() and not UUID_PATTERN.search(b_name):
                        attached_html_names.add(b_name)
        except Exception:
            pass

        # .html ファイルを優先して処理し、同一DBに対する単独CSVノードの重複生成を防止する
        sorted_dir_children = sorted(dir_children, key=lambda x: (0 if x.endswith(".html") else 1, x))
        processed_bases = set()
        processed_uuids = set()
        children_nodes: List[PageNode] = []
        consumed_files = getattr(self, "_consumed_files", None)
        for f in sorted_dir_children:
            if f != parent_html_file:
                if consumed_files is not None and f in consumed_files:
                    continue
                base_f = os.path.splitext(f)[0]
                f_uids = UUID_PATTERN.findall(os.path.basename(f))
                f_norm_id = normalize_id(f_uids[-1]) if f_uids else None
                if f.lower().endswith(".html"):
                    html_basename = _ud.normalize("NFC", os.path.basename(urllib.parse.unquote(f)))
                    if not is_notion_page_html_filename(f) and (
                        self._has_uuid_page_htmls or html_basename in attached_html_names
                    ):
                        continue
                    child_node = self._build_page_node(zf, f, db_csv_map, parent_dir=sub_dir)
                    children_nodes.append(child_node)
                    processed_bases.add(base_f)
                    if f_norm_id:
                        processed_uuids.add(f_norm_id)
                    if getattr(child_node, "id", None):
                        processed_uuids.add(normalize_id(child_node.id))
                elif f.endswith(".csv"):
                    # Notion DB用の32桁UUIDサフィックスを持たないCSVは、
                    # UUID付きNotion HTMLエクスポート内または親HTMLから添付リンク参照されている場合に添付ファイルとして扱う
                    import unicodedata as _ud
                    csv_basename = _ud.normalize("NFC", os.path.basename(urllib.parse.unquote(f)))
                    has_space_uuid = bool(re.search(r"\s+[0-9a-fA-F]{32}(?:_all)?\.csv$", csv_basename, re.IGNORECASE))
                    if not has_space_uuid and (self._has_uuid_page_htmls or csv_basename in attached_csv_names):
                        continue
                    # 対応するHTMLが存在しない単独CSVデータベースの場合
                    already_processed = base_f in processed_bases or (f_norm_id and f_norm_id in processed_uuids)
                    if not already_processed:
                        child_db_node = self._build_database_node_from_csv(zf, f, db_csv_map=db_csv_map)
                        children_nodes.append(child_db_node)
                        processed_bases.add(base_f)
                        if f_norm_id:
                            processed_uuids.add(f_norm_id)
                        if getattr(child_db_node, "id", None):
                            processed_uuids.add(normalize_id(child_db_node.id))

        return children_nodes

    def _build_database_node_from_csv(
        self,
        zf: zipfile.ZipFile,
        csv_file: str,
        db_csv_map: Optional[Dict[str, str]] = None,
    ) -> PageNode:
        """HTMLファイルが存在しない単独のCSVファイルから直接データベースPageNodeを構築する。"""
        if hasattr(self, "_consumed_files"):
            self._consumed_files.add(csv_file)
        filename = os.path.basename(csv_file)
        base_name = re.sub(r"_all$", "", os.path.splitext(filename)[0])

        # タイトルとIDの抽出
        uid_matches = UUID_PATTERN.findall(filename)
        is_synthetic_csv_db = False
        if uid_matches:
            db_id = normalize_id(uid_matches[-1])
            title = re.sub(r"\s+[0-9a-fA-F]{32}$", "", base_name).strip()
        else:
            is_synthetic_csv_db = True
            db_id = str(uuid.uuid5(uuid.NAMESPACE_URL, csv_file))
            title = base_name.strip()

        title = re.sub(r"\s*\([^)]*\.html\)$", "", title).strip()
        title = urllib.parse.unquote(title)

        db_node = PageNode(
            id=db_id,
            title=title or "Untitled Database",
            node_type="database",
            icon="🗄️",
            properties={"schema": {}},
            blocks=[],
            children=[],
        )
        db_node._is_synthetic_csv_db = is_synthetic_csv_db

        # レコードの読み込み（仮想的なHTMLパスを渡して同名フォルダ内の行HTMLも探す）
        clean_csv_stem = re.sub(r"_all$", "", os.path.splitext(csv_file.replace("\\", "/"))[0])
        fake_html_path = clean_csv_stem + ".html"
        setattr(db_node, "_source_html_path", fake_html_path)
        setattr(db_node, "_child_dir_candidates", self._compute_child_dir_candidates(fake_html_path))
        self._attach_database_rows(zf, db_node, csv_file, fake_html_path, db_csv_map=db_csv_map)
        self._standalone_db_count = getattr(self, "_standalone_db_count", 0) + 1
        logger.debug(f"Built database PageNode from standalone CSV: [{db_node.title}] (ID: {db_id}, {len(db_node.children)} rows)")
        self._maybe_log_db_build_progress()
        return db_node

    @staticmethod
    def _decode_text_bytes(raw_bytes: bytes) -> str:
        """テキスト(HTML/CSV)バイト列をBOM・エンコーディング自動判別でデコードする（UTF-8-SIG / UTF-16 / CP932対応）。"""
        if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
            try:
                return raw_bytes.decode("utf-16")
            except UnicodeDecodeError:
                return raw_bytes.decode("utf-16", errors="replace")
        if raw_bytes.startswith(b"\xef\xbb\xbf"):
            try:
                return raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError:
                pass
        for enc in ("utf-8", "cp932"):
            try:
                return raw_bytes.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw_bytes.decode("utf-8", errors="replace")

    @staticmethod
    def _decode_csv_bytes(raw_bytes: bytes) -> str:
        """CSVバイト列をBOM・エンコーディング自動判別でデコードする（UTF-8-SIG / UTF-16 / CP932対応）。"""
        return HtmlZipExtractor._decode_text_bytes(raw_bytes)

    def _attach_database_rows(
        self,
        zf: zipfile.ZipFile,
        db_node: PageNode,
        csv_path: str,
        db_html_path: str,
        db_csv_map: Optional[Dict[str, str]] = None,
    ):
        """CSVおよび同名ディレクトリ内の行レコードHTMLファイルを解析し、db_node.childrenに格納する。"""
        file_set = getattr(self, "_file_set", None)
        if (file_set is not None and csv_path in file_set) or (file_set is None and csv_path in zf.namelist()):
            raw_csv = self._decode_csv_bytes(zf.read(csv_path))
        else:
            alt_zip_path = getattr(self, "global_db_csv_zip_map", {}).get(csv_path)
            if alt_zip_path and os.path.exists(alt_zip_path):
                try:
                    alt_zf, _ = _get_cached_thread_zipfile(alt_zip_path)
                    raw_csv = self._decode_csv_bytes(alt_zf.read(csv_path))
                except KeyError:
                    logger.warning(
                        f"DB CSV '{csv_path}' not found in {self.zip_path} or {alt_zip_path}; "
                        f"skipping CSV rows for [{db_node.title}] ({db_node.id})."
                    )
                    return
                except Exception as alt_e:
                    logger.warning(
                        f"Failed reading DB CSV '{csv_path}' from {alt_zip_path}: {alt_e}; "
                        f"skipping CSV rows for [{db_node.title}] ({db_node.id})."
                    )
                    return
            else:
                logger.warning(
                    f"DB CSV '{csv_path}' not found in {self.zip_path}; "
                    f"skipping CSV rows for [{db_node.title}] ({db_node.id})."
                )
                return
        sio = io.StringIO(raw_csv, newline="")
        del raw_csv
        reader = csv.DictReader(sio)
        rows = list(reader)
        fieldnames = [fn.lstrip("\ufeff").strip() for fn in (reader.fieldnames or []) if fn is not None]
        del reader
        sio.close()
        del sio

        # 同名ディレクトリ内の各行HTMLファイルをインデックス化（無題DBで親ディレクトリを誤認しないよう共通ヘルパーを利用）
        clean_db_path = re.sub(r"_all\.html$", ".html", db_html_path)
        dir_candidates = self._compute_child_dir_candidates(clean_db_path)

        dir_map = getattr(self, "_dir_direct_children", {})
        base_dir = dir_candidates[-1]
        row_candidates = None
        for cand_dir in dir_candidates:
            if cand_dir in dir_map:
                base_dir = cand_dir
                row_candidates = dir_map[cand_dir]
                break
        if row_candidates is None:
            known_dirs = getattr(self, "_known_dirs", None)
            namelist = getattr(self, "_file_list", None) or zf.namelist()
            for cand_dir in dir_candidates:
                if known_dirs is not None and cand_dir not in known_dirs:
                    continue
                matched = [f for f in namelist if f.startswith(cand_dir)]
                if matched:
                    base_dir = cand_dir
                    row_candidates = matched
                    break
        if row_candidates is None:
            row_candidates = []

        def _norm_title_key(t: str) -> str:
            if not t:
                return ""
            # 句読点・記号・連続空白を除去して照合用の正規化キーを生成
            t = urllib.parse.unquote(t).strip().lower()
            return re.sub(r"[\s_:\-\.,\(\)\[\]#]+", "", t)

        consumed_files = getattr(self, "_consumed_files", None)
        preparsed_map = getattr(self, "_preparsed_html_map", None)

        # 同一親ディレクトリに同名兄弟DBがあり無印フォルダ ({DB名}/) を共有している場合、
        # 他方DBが参照している行HTMLを誤消費（特に Step 5 部分一致 / Step 6 無題一致）しないよう事前除外する
        other_claimed_row_ids: Set[str] = set()
        other_claimed_title_keys: Set[str] = set()
        has_competing_db_siblings = False
        stripped_db_base, db_has_title = self._strip_html_title_base(clean_db_path)
        unsuffixed_db_dir = f"{stripped_db_base}/" if db_has_title else ""
        if db_has_title and base_dir == unsuffixed_db_dir and row_candidates:
            parent_dir_path = os.path.dirname(clean_db_path.replace("\\", "/"))
            parent_dir_key = (parent_dir_path.rstrip("/") + "/") if parent_dir_path else ""
            sibling_entries = dir_map.get(parent_dir_key)
            if sibling_entries is None:
                all_names = getattr(self, "_file_list", None) or zf.namelist()
                sibling_entries = [
                    fn for fn in all_names
                    if ((os.path.dirname(fn.replace("\\", "/")).rstrip("/") + "/") if os.path.dirname(fn.replace("\\", "/")) else "") == parent_dir_key
                ]
            self_uid_norm = normalize_id(getattr(db_node, "id", "") or "")
            competing_db_files: Dict[str, Dict[str, str]] = {}
            for sib in sibling_entries:
                if not sib.endswith((".html", ".csv")):
                    continue
                sib_norm = sib.replace("\\", "/")
                sib_base = os.path.basename(sib_norm)
                sib_m_html = re.match(r"^(.*?)\s+([0-9a-fA-F]{32})\.html$", sib_base)
                sib_m_csv = re.match(r"^(.*?)\s+([0-9a-fA-F]{32})(?:_all)?\.csv$", sib_base) if not sib_m_html else None
                sib_m = sib_m_html or sib_m_csv
                if not sib_m:
                    continue
                sib_title_part = sib_m.group(1)
                sib_uid_norm = normalize_id(sib_m.group(2))
                if not sib_title_part.strip() or sib_uid_norm == self_uid_norm:
                    continue
                sib_stripped = f"{parent_dir_key}{sib_title_part}" if parent_dir_key else sib_title_part
                if sib_stripped != stripped_db_base:
                    continue
                # 独自の suffix 付きフォルダを持つ兄弟は無印フォルダと競合しない
                sib_hex = re.sub(r"[^0-9a-fA-F]", "", sib_uid_norm).lower()
                has_own_dir = False
                if len(sib_hex) == 32:
                    for own_cand in (
                        f"{sib_stripped} {sib_hex[:4]}-{sib_hex[-4:]}/",
                        f"{sib_stripped} {sib_hex}/",
                    ):
                        if dir_map.get(own_cand):
                            has_own_dir = True
                            break
                if has_own_dir:
                    continue
                slot = competing_db_files.setdefault(sib_uid_norm, {})
                if sib_m_html:
                    slot["html"] = sib
                elif "csv" not in slot or not sib.endswith("_all.csv"):
                    slot["csv"] = sib

            if competing_db_files:
                has_competing_db_siblings = True
                _re_sib_uid_attr = re.compile(r'data-notion-page-id=["\']([^"\']+)["\']', re.IGNORECASE)
                _re_sib_href = re.compile(r'href=["\']([^"\']+)["\']', re.IGNORECASE)
                for _sib_uid, _sib_paths in competing_db_files.items():
                    sib_h = _sib_paths.get("html")
                    if sib_h:
                        try:
                            sib_h_txt = self._decode_text_bytes(zf.read(sib_h))
                            for m_pid in _re_sib_uid_attr.finditer(sib_h_txt):
                                other_claimed_row_ids.add(normalize_id(m_pid.group(1)))
                            for m_hr in _re_sib_href.finditer(sib_h_txt):
                                for u in extract_uuids(m_hr.group(1)):
                                    other_claimed_row_ids.add(normalize_id(u))
                        except Exception:
                            pass
                    sib_c = _sib_paths.get("csv")
                    if sib_c:
                        try:
                            sib_c_txt = self._decode_csv_bytes(zf.read(sib_c))
                            sib_reader = csv.DictReader(io.StringIO(sib_c_txt, newline=""))
                            sib_fns = [fn.lstrip("\ufeff").strip() for fn in (sib_reader.fieldnames or []) if fn is not None]
                            sib_tcol = next((cand for cand in ("タスク名", "名前", "Title", "Name", "タイトル") if cand in sib_fns), sib_fns[0] if sib_fns else None)
                            if sib_tcol:
                                for sr in sib_reader:
                                    sval = ""
                                    for sk, sv in sr.items():
                                        if sk is not None and sk.lstrip("\ufeff").strip() == sib_tcol:
                                            sval = sv or ""
                                            break
                                    sval_c = urllib.parse.unquote(re.sub(r"[\r\n]+", " ", re.sub(r"\s*\([^)]*\.html\)$", "", sval)).strip())
                                    snk = _norm_title_key(sval_c)
                                    if snk:
                                        other_claimed_title_keys.add(snk)
                        except Exception:
                            pass

        row_html_map: Dict[str, str] = {}  # row_id -> html_path
        row_html_by_title: Dict[str, List[Tuple[str, str]]] = {}  # norm_title -> [(row_id, html_path), ...]
        row_html_by_stem: Dict[str, List[Tuple[str, str]]] = {}  # norm_stem -> [(row_id, html_path), ...]

        for f in row_candidates:
            if f.endswith(".html"):
                m = extract_uuids(f)
                r_id = normalize_id(m[-1]) if m else normalize_id(f)
                row_html_map[r_id] = f

                # ファイル名ステム
                stem = os.path.splitext(os.path.basename(f))[0]
                stem_no_id = re.sub(r"\s+[0-9a-fA-F]{32}$", "", stem).strip()
                row_html_by_stem.setdefault(_norm_title_key(stem_no_id), []).append((r_id, f))

                # プリパース済みタイトルがあれば再読込をスキップ
                pre_entry = preparsed_map.get(f) if isinstance(preparsed_map, dict) else None
                pre_title = (pre_entry.get("title") or "").strip() if isinstance(pre_entry, dict) else ""
                if pre_title:
                    row_html_by_title.setdefault(_norm_title_key(pre_title), []).append((r_id, f))
                    continue

                # HTML内のタイトルを事前読み込み（BeautifulSoup DOM生成を回避し正規表現で高速・省メモリ抽出）
                try:
                    raw_html_bytes = zf.read(f)
                    title_match = re.search(rb"<title>(.*?)</title>", raw_html_bytes, re.IGNORECASE | re.DOTALL)
                    if not title_match:
                        title_match = re.search(rb'class="page-title"[^>]*>(.*?)</h1>', raw_html_bytes, re.IGNORECASE | re.DOTALL)
                    if title_match:
                        title_raw = title_match.group(1).decode("utf-8", errors="ignore")
                        f_title = re.sub(r"<[^>]+>", "", title_raw).strip()
                        if f_title:
                            row_html_by_title.setdefault(_norm_title_key(f_title), []).append((r_id, f))
                except Exception:
                    pass

        # DB HTML（テーブル表示用HTML）が存在する場合、正規表現で cell-title 内のリンクから行タイトルと行UUIDを抽出（巨大DOM展開を回避）
        import html as _html_mod
        html_title_to_uuid: Dict[str, List[str]] = {}
        file_set = getattr(self, "_file_set", None)
        target_db_html = None
        if file_set is not None:
            if db_html_path in file_set:
                target_db_html = db_html_path
            elif clean_db_path in file_set:
                target_db_html = clean_db_path
        else:
            target_db_html = db_html_path if db_html_path in zf.namelist() else (clean_db_path if clean_db_path in zf.namelist() else None)
        if target_db_html:
            if hasattr(self, "_consumed_files"):
                self._consumed_files.add(target_db_html)
            try:
                db_html_text = self._decode_text_bytes(zf.read(target_db_html))
                _re_cell_title = re.compile(
                    r'<td\b[^>]*class=["\'][^"\']*\bcell-title\b[^"\']*["\'][^>]*>(.*?)</td>',
                    re.IGNORECASE | re.DOTALL,
                )
                _re_anchor = re.compile(r'<a\b([^>]*)>(.*?)</a>', re.IGNORECASE | re.DOTALL)
                _re_data_pid = re.compile(r'data-notion-page-id=["\']([^"\']+)["\']', re.IGNORECASE)
                _re_href = re.compile(r'href=["\']([^"\']+)["\']', re.IGNORECASE)

                for m_cell in _re_cell_title.finditer(db_html_text):
                    m_a = _re_anchor.search(m_cell.group(1))
                    if not m_a:
                        continue
                    attrs, inner_html = m_a.group(1), m_a.group(2)
                    a_txt = _html_mod.unescape(re.sub(r"<[^>]+>", "", inner_html)).strip()
                    if not a_txt:
                        continue
                    a_target_id = None
                    m_pid = _re_data_pid.search(attrs)
                    if m_pid:
                        a_target_id = normalize_id(m_pid.group(1))
                    else:
                        m_href = _re_href.search(attrs)
                        if m_href:
                            a_uids = extract_uuids(m_href.group(1))
                            if a_uids:
                                a_target_id = normalize_id(a_uids[-1])
                    if a_target_id:
                        html_title_to_uuid.setdefault(_norm_title_key(a_txt), []).append(a_target_id)

                if not html_title_to_uuid and row_html_map:
                    for m_a in _re_anchor.finditer(db_html_text):
                        attrs, inner_html = m_a.group(1), m_a.group(2)
                        m_href = _re_href.search(attrs)
                        if not m_href:
                            continue
                        a_uids = extract_uuids(m_href.group(1))
                        if not a_uids:
                            continue
                        a_target_id = normalize_id(a_uids[-1])
                        if a_target_id in row_html_map:
                            a_txt = _html_mod.unescape(re.sub(r"<[^>]+>", "", inner_html)).strip()
                            if a_txt:
                                html_title_to_uuid.setdefault(_norm_title_key(a_txt), []).append(a_target_id)
                del db_html_text
            except Exception as e:
                logger.debug(f"Failed parsing db_html_path for row mapping: {e}")

        # DB HTML 自身がリンク・data-notion-page-id で参照している行 UUID は self 専有として保護する
        self_html_row_ids: Set[str] = {
            u for u_list in html_title_to_uuid.values() for u in u_list if u
        }
        if has_competing_db_siblings and other_claimed_row_ids:
            blocked_ids = other_claimed_row_ids - self_html_row_ids
            if blocked_ids:
                row_html_map = {rid: rpath for rid, rpath in row_html_map.items() if rid not in blocked_ids}
                row_html_by_title = {
                    k: [(rid, rp) for rid, rp in lst if rid not in blocked_ids]
                    for k, lst in row_html_by_title.items()
                }
                row_html_by_title = {k: v for k, v in row_html_by_title.items() if v}
                row_html_by_stem = {
                    k: [(rid, rp) for rid, rp in lst if rid not in blocked_ids]
                    for k, lst in row_html_by_stem.items()
                }
                row_html_by_stem = {k: v for k, v in row_html_by_stem.items() if v}

        self._attached_db_count = getattr(self, "_attached_db_count", 0) + 1
        self._attached_db_row_total = getattr(self, "_attached_db_row_total", 0) + len(rows)
        logger.debug(f"Extracting {len(rows)} records from database CSV: [{db_node.title}]")
        self._maybe_log_db_build_progress()
        used_row_ids = set()

        known_title_keys = set(html_title_to_uuid.keys()) | set(row_html_by_title.keys()) | set(row_html_by_stem.keys())

        def _score_title_col(col_name: str) -> int:
            if not col_name or (not known_title_keys and not row_html_map):
                return 0
            hits = 0
            for r in rows[:200]:
                raw_v = ""
                for rk, rv in r.items():
                    if rk is not None and rk.lstrip("\ufeff").strip() == col_name:
                        raw_v = rv or ""
                        break
                if not raw_v:
                    continue
                v_uids = extract_uuids(raw_v)
                if v_uids and normalize_id(v_uids[-1]) in row_html_map:
                    hits += 1
                    continue
                v_clean = re.sub(r"\s*\([^)]*\.html\)$", "", raw_v).strip()
                v_clean = urllib.parse.unquote(re.sub(r"[\r\n]+", " ", v_clean).strip())
                nk = _norm_title_key(v_clean)
                if nk and nk in known_title_keys:
                    hits += 1
            return hits

        title_col_name: Optional[str] = None
        for cand in ("タスク名", "名前", "Title", "Name", "タイトル"):
            if cand in fieldnames:
                title_col_name = cand
                break
        if (not title_col_name or (_score_title_col(title_col_name) == 0 and (known_title_keys or row_html_map))) and fieldnames:
            best_col = title_col_name or fieldnames[0]
            best_score = _score_title_col(best_col)
            for col in fieldnames:
                sc = _score_title_col(col)
                if sc > best_score:
                    best_score = sc
                    best_col = col
            title_col_name = best_col
        if title_col_name and isinstance(getattr(db_node, "properties", None), dict):
            db_node.properties["title_column"] = title_col_name

        def _is_csv_relation_val(val_str: str) -> bool:
            unquoted = urllib.parse.unquote(val_str)
            uids = extract_uuids(unquoted) or extract_uuids(val_str)
            return bool(uids and (".html" in val_str or "notion.so" in val_str or "notion.com" in val_str))

        def _build_csv_relation_prop(val_str: str) -> Dict[str, Any]:
            rel_items = []
            token_matches = re.findall(r"([^,\(\)]*?)\s*\(([^)]+)\)", val_str)
            if token_matches:
                for t_name, t_ref in token_matches:
                    t_uids = extract_uuids(t_ref)
                    if t_uids:
                        tid = normalize_id(t_uids[-1])
                        rel_items.append({
                            "id": tid,
                            "text": t_name.strip() or tid[:8],
                        })
            if not rel_items:
                unquoted = urllib.parse.unquote(val_str)
                rel_uids = extract_uuids(unquoted) or extract_uuids(val_str)
                for u in rel_uids:
                    tid = normalize_id(u)
                    rel_items.append({
                        "id": tid,
                        "text": val_str.split("(")[0].strip() or tid[:8],
                    })
            return {
                "type": "relation",
                "relations": rel_items,
                "relation": rel_items,
                "value": rel_items,
            }

        col_html_types: Dict[str, str] = {}
        col_infer_state: Dict[str, Dict[str, bool]] = {}
        extra_html_cols: List[str] = []
        row_html_norm_paths: List[Tuple[str, str, str]] = [
            (r_id, r_path, _norm_title_key(r_path))
            for r_id, r_path in row_html_map.items()
        ]
        norm_paths_used_since_compact = 0

        def _update_col_infer(col_name: str, val: str) -> None:
            st = col_infer_state.get(col_name)
            if st is None:
                st = {
                    "has_val": True,
                    "can_rel": True,
                    "can_bool": True,
                    "can_date": True,
                    "can_num": True,
                    "can_url": True,
                    "saw_comma": False,
                    "saw_newline": False,
                }
                col_infer_state[col_name] = st
            if st["can_rel"] and not _is_csv_relation_val(val):
                st["can_rel"] = False
            if st["can_bool"] and not (val in _CSV_CHECKBOX_TRUE or val in _CSV_CHECKBOX_FALSE):
                st["can_bool"] = False
            if st["can_date"] and _parse_date_range(val) is None:
                st["can_date"] = False
            if st["can_num"] and not _is_safe_number(val):
                st["can_num"] = False
            if st["can_url"] and not _is_valid_http_url(val):
                st["can_url"] = False
            if not st["saw_comma"] and "," in val:
                st["saw_comma"] = True
            if not st["saw_newline"] and ("\n" in val or "\r" in val):
                st["saw_newline"] = True

        # Pass 1: 行ID紐付け・列型ストリーミング推論（row_blocks/DOMを溜め込まない省メモリ処理）
        row_metas: List[Tuple[str, str, str, Optional[str], Dict[str, str]]] = []
        total_csv_rows = len(rows)
        for idx, row in enumerate(rows, 1):
            rows[idx - 1] = None  # 処理済み生辞書を即解放
            clean_row = {k.lstrip("\ufeff").strip(): (v or "") for k, v in row.items() if k is not None}
            if title_col_name and title_col_name in clean_row:
                raw_title = clean_row.get(title_col_name, "")
            else:
                raw_title = (
                    clean_row.get("タスク名")
                    or clean_row.get("名前")
                    or clean_row.get("Title")
                    or clean_row.get("Name")
                    or clean_row.get("タイトル")
                    or next(iter(clean_row.values()), "")
                )
            title_col_val = raw_title

            # NotionのCSVエクスポートにおけるリンクアーティファクト " (パス/ファイル名.html)" を除去
            raw_title = re.sub(r"\s*\([^)]*\.html\)$", "", raw_title).strip()
            # タイトル内の改行文字をスペースに正規化（ファイル名やConfluenceタイトルとの不整合を防止）
            row_title = re.sub(r"[\r\n]+", " ", raw_title).strip() if raw_title else "Untitled Record"
            row_title = urllib.parse.unquote(row_title)
            norm_k = _norm_title_key(row_title)

            # 行IDの特定（タイトル列のみを検査し、リレーション列のID誤爆を防止）
            row_id = None
            row_html_file = None

            # 1. タイトル列に埋め込まれたUUID（同名DB間での二重消費を防止）
            if title_col_val:
                t_uids = extract_uuids(title_col_val)
                if t_uids:
                    cand_id = normalize_id(t_uids[-1])
                    if (
                        cand_id in row_html_map
                        and cand_id not in used_row_ids
                        and (consumed_files is None or row_html_map[cand_id] not in consumed_files)
                    ):
                        row_id = cand_id
                        row_html_file = row_html_map[cand_id]

            # 2. DB HTML の cell-title からのマッピング（同名DB間での二重消費を防止）
            if not row_html_file and norm_k in html_title_to_uuid:
                for cand_id in html_title_to_uuid[norm_k]:
                    if (
                        cand_id in row_html_map
                        and cand_id not in used_row_ids
                        and (consumed_files is None or row_html_map[cand_id] not in consumed_files)
                    ):
                        row_id = cand_id
                        row_html_file = row_html_map[cand_id]
                        break

            # 3. HTML内の <title> 完全一致・正規化一致（同名DB間での二重消費を防止）
            if not row_html_file and norm_k in row_html_by_title:
                for cand_id, cand_path in row_html_by_title[norm_k]:
                    if cand_id not in used_row_ids and (consumed_files is None or cand_path not in consumed_files):
                        row_id = cand_id
                        row_html_file = cand_path
                        break

            # 4. ファイル名ステム一致
            if not row_html_file and norm_k in row_html_by_stem:
                for cand_id, cand_path in row_html_by_stem[norm_k]:
                    if cand_id not in used_row_ids and (consumed_files is None or cand_path not in consumed_files):
                        row_id = cand_id
                        row_html_file = cand_path
                        break

            # 5. 部分一致（消費済み要素を適宜圧縮して O(N^2) ハングを回避）
            if not row_html_file and norm_k and row_html_norm_paths:
                if norm_paths_used_since_compact >= max(64, len(row_html_norm_paths) // 4):
                    row_html_norm_paths = [
                        item for item in row_html_norm_paths
                        if item[0] not in used_row_ids and (consumed_files is None or item[1] not in consumed_files)
                    ]
                    norm_paths_used_since_compact = 0
                for r_id, r_path, r_norm_path in row_html_norm_paths:
                    if r_id in used_row_ids or (consumed_files is not None and r_path in consumed_files):
                        continue
                    if has_competing_db_siblings and r_id not in self_html_row_ids and r_id not in row_html_map:
                        continue
                    if has_competing_db_siblings and r_id not in self_html_row_ids and other_claimed_title_keys:
                        r_stem_no_id = re.sub(r"\s+[0-9a-fA-F]{32}$", "", os.path.splitext(os.path.basename(r_path))[0]).strip()
                        if _norm_title_key(r_stem_no_id) in other_claimed_title_keys:
                            continue
                    if norm_k in r_norm_path:
                        row_id = r_id
                        row_html_file = r_path
                        break

            # 6. 無題行のフォールバック一致（CSVが空タイトル・HTMLが「無題」/「Untitled」の場合）
            if not row_html_file and not raw_title:
                for untitled_key in (_norm_title_key("無題"), _norm_title_key("Untitled"), _norm_title_key("Untitled Page")):
                    if untitled_key in row_html_by_title:
                        for cand_id, cand_path in row_html_by_title[untitled_key]:
                            if cand_id not in used_row_ids and (consumed_files is None or cand_path not in consumed_files):
                                row_id = cand_id
                                row_html_file = cand_path
                                break
                        if row_html_file:
                            break
                    if untitled_key in row_html_by_stem:
                        for cand_id, cand_path in row_html_by_stem[untitled_key]:
                            if cand_id not in used_row_ids and (consumed_files is None or cand_path not in consumed_files):
                                row_id = cand_id
                                row_html_file = cand_path
                                break
                        if row_html_file:
                            break

            if not row_id:
                row_id = f"{db_node.id}_row_{idx - 1}"
            used_row_ids.add(row_id)
            if row_html_file:
                norm_paths_used_since_compact += 1
                if hasattr(self, "_consumed_files"):
                    self._consumed_files.add(row_html_file)
                # プリパース済みなら型情報のみ先取りして HTML 型を優先確定
                pre_p = preparsed_map.get(row_html_file) if isinstance(preparsed_map, dict) else None
                if isinstance(pre_p, dict):
                    for col_k, col_t in (pre_p.get("col_html_types") or {}).items():
                        if col_t == "multi_select" or col_k not in col_html_types:
                            col_html_types[col_k] = col_t
                    for hp_name in (pre_p.get("page_properties") or {}).keys():
                        if hp_name and hp_name != title_col_name and hp_name not in fieldnames and hp_name not in extra_html_cols:
                            extra_html_cols.append(hp_name)

            for col_name, val in clean_row.items():
                if not col_name or col_name == title_col_name:
                    continue
                clean_val = val.strip()
                if clean_val:
                    _update_col_infer(col_name, clean_val)

            row_metas.append((row_id, row_title, raw_title, row_html_file, clean_row))
            if idx % 200 == 0:
                self._maybe_log_db_build_progress()

        del rows
        row_html_norm_paths.clear()

        # 列単位の型確定（HTML解析結果を最優先し、未確定列のみストリーミング推論フラグから確定）
        non_title_cols = [c for c in fieldnames if c and c != title_col_name]
        for c in extra_html_cols:
            if c not in non_title_cols:
                non_title_cols.append(c)

        resolved_col_types: Dict[str, str] = {}
        for col_name in non_title_cols:
            if col_name in col_html_types:
                resolved_col_types[col_name] = col_html_types[col_name]
                continue
            st = col_infer_state.get(col_name)
            if not st or not st["has_val"]:
                resolved_col_types[col_name] = "text"
            elif st["can_rel"]:
                resolved_col_types[col_name] = "relation"
            elif st["can_bool"]:
                resolved_col_types[col_name] = "checkbox"
            elif st["can_date"]:
                resolved_col_types[col_name] = "date"
            elif st["can_num"]:
                resolved_col_types[col_name] = "number"
            elif st["can_url"]:
                resolved_col_types[col_name] = "url"
            elif col_name.lower() in _EXPLICIT_MULTI_SELECT_COLS and st["saw_comma"] and not st["saw_newline"]:
                resolved_col_types[col_name] = "multi_select"
            else:
                resolved_col_types[col_name] = "text"

        # db_node.properties["schema"] および title_column へ確定した列型を整合的に反映
        if not isinstance(db_node.properties, dict):
            db_node.properties = {}
        schema = db_node.properties.setdefault("schema", {})
        if title_col_name:
            db_node.properties["title_column"] = title_col_name
            schema[title_col_name] = {"type": "title"}
        for col_name in non_title_cols:
            existing_meta = schema.get(col_name) if isinstance(schema.get(col_name), dict) else {}
            schema[col_name] = {**existing_meta, "type": resolved_col_types[col_name]}

        def _convert_csv_cell_by_type(col_name: str, clean_val: str, ctype: str) -> Dict[str, Any]:
            if ctype == "relation" or _is_csv_relation_val(clean_val):
                return _build_csv_relation_prop(clean_val)
            if ctype == "multi_select":
                items = [item.strip() for item in clean_val.split(",") if item.strip()]
                item_objs = [{"name": item, "value": item} for item in items]
                return {
                    "type": "multi_select",
                    "items": item_objs,
                    "multi_select": [{"name": item} for item in items],
                    "value": [{"name": item} for item in items],
                }
            if ctype in ("select", "status"):
                if "\n" in clean_val or "\r" in clean_val:
                    return {"type": "text", "value": clean_val}
                return {"type": ctype, ctype: {"name": clean_val}, "value": clean_val}
            if ctype == "checkbox":
                if clean_val in _CSV_CHECKBOX_TRUE:
                    is_checked = True
                elif clean_val in _CSV_CHECKBOX_FALSE:
                    is_checked = False
                else:
                    is_checked = clean_val.lower() in ("yes", "true", "1")
                return {"type": "checkbox", "checkbox": is_checked, "value": is_checked}
            if ctype in ("date", "created_time", "last_edited_time"):
                dr = _parse_date_range(clean_val)
                if dr:
                    st_d, en_d = dr
                    prop_d: Dict[str, Any] = {"type": ctype, "start": st_d, "value": st_d}
                    if en_d:
                        prop_d["end"] = en_d
                    return prop_d
                return {"type": ctype, "start": clean_val, "value": clean_val}
            if ctype == "number":
                num_val = _parse_safe_number(clean_val)
                final_num = num_val if num_val is not None else clean_val
                return {"type": "number", "number": final_num, "value": final_num}
            if ctype == "url":
                return {"type": "url", "url": clean_val, "value": clean_val}
            if ctype in ("people", "created_by", "last_edited_by"):
                users_csv: List[Dict[str, Any]] = []
                for raw_n in clean_val.split(","):
                    tok = raw_n.strip().lstrip("@").strip()
                    if not tok:
                        continue
                    if is_uuid_like_user_label(tok):
                        users_csv.append({"id": normalize_id(tok)})
                    else:
                        users_csv.append({"name": tok})
                prop_u_csv: Dict[str, Any] = {
                    "type": ctype,
                    "users": users_csv,
                    "value": ", ".join((u.get("name") or DELETED_USER_LABEL) for u in users_csv),
                }
                if ctype in ("created_by", "last_edited_by") and users_csv:
                    prop_u_csv[ctype] = users_csv[0]
                return prop_u_csv
            return {"type": "text", "value": clean_val}

        # Pass 2: HTML本体を読み込みながら PageNode を逐次構築（staged_rows による二重保持を排除）
        import gc
        late_upgraded_cols: Dict[str, str] = {}
        for m_idx, meta in enumerate(row_metas, 1):
            row_metas[m_idx - 1] = None  # type: ignore[assignment]
            row_id, row_title, raw_title, row_html_file, clean_row = meta

            row_blocks = []
            row_comments = []
            row_icon = None
            row_cover = None
            row_children: List[PageNode] = []
            row_html_props: Dict[str, Dict[str, Any]] = {}
            if row_html_file and (row_html_file in file_set if file_set is not None else row_html_file in zf.namelist()):
                row_parsed = self._consume_preparsed_payload(
                    zf, row_html_file, db_csv_map or {}, force_parse_body=True
                )
                row_icon = row_parsed["icon"]
                row_cover = row_parsed["cover"]
                row_html_props = row_parsed["page_properties"]
                for col_k, col_t in (row_parsed.get("col_html_types") or {}).items():
                    if col_t == "multi_select" or col_k not in col_html_types:
                        col_html_types[col_k] = col_t
                        if resolved_col_types.get(col_k) != col_t:
                            resolved_col_types[col_k] = col_t
                            existing_meta = schema.get(col_k) if isinstance(schema.get(col_k), dict) else {}
                            schema[col_k] = {**existing_meta, "type": col_t}
                            late_upgraded_cols[col_k] = col_t
                for hp_name in row_html_props.keys():
                    if hp_name and hp_name != title_col_name and hp_name not in schema:
                        hp_t = (row_html_props.get(hp_name) or {}).get("type") or "text"
                        schema[hp_name] = {"type": hp_t}
                row_blocks = row_parsed["blocks"]
                row_comments = row_parsed["comments"]
                row_children = self._collect_child_nodes_in_dir(
                    zf, row_html_file, db_csv_map or {}
                )

            row_properties: Dict[str, Any] = {}
            if title_col_name and raw_title:
                row_properties[title_col_name] = {"type": "title", "value": row_title}

            for col_name, val in clean_row.items():
                if not col_name or col_name == title_col_name or not val:
                    continue
                clean_val = val.strip()
                if not clean_val:
                    continue
                row_properties[col_name] = _convert_csv_cell_by_type(
                    col_name, clean_val, resolved_col_types.get(col_name, "text")
                )

            # HTMLプロパティテーブルから取得した全プロパティ型を優先マージ（CSV側の複数リレーション補完は維持）
            row_created_by = None
            row_last_edited_by = None
            for hp_name, hp_val in row_html_props.items():
                if not isinstance(hp_val, dict) or not hp_name or hp_name == title_col_name:
                    continue
                hp_type = hp_val.get("type")
                if hp_type == "relation":
                    existing_csv_prop = row_properties.get(hp_name)
                    if (
                        isinstance(existing_csv_prop, dict)
                        and existing_csv_prop.get("type") == "relation"
                        and len(existing_csv_prop.get("relations") or []) > len(hp_val.get("relations") or [])
                    ):
                        continue
                row_properties[hp_name] = hp_val
                if hp_type in ("created_by", "last_edited_by"):
                    users_list = hp_val.get("users") or []
                    if hp_type == "created_by" and users_list and not row_created_by:
                        row_created_by = users_list[0]
                    elif hp_type == "last_edited_by" and users_list and not row_last_edited_by:
                        row_last_edited_by = users_list[0]

            row_ext_synced = collect_external_synced_blocks_from_blocks(row_blocks)
            if row_ext_synced:
                logger.warning(
                    f"External/unexpanded synced_block detected in DB row [{row_title}] ({row_id}): {len(row_ext_synced)} block(s)"
                )

            row_node = PageNode(
                id=row_id,
                title=row_title,
                node_type="database_row",
                icon=row_icon,
                cover=row_cover,
                properties=row_properties,
                blocks=row_blocks,
                children=row_children,
                comments=row_comments,
                created_by=row_created_by,
                last_edited_by=row_last_edited_by,
                external_synced_blocks=row_ext_synced,
            )
            if row_html_file:
                setattr(row_node, "_source_html_path", row_html_file.replace("\\", "/"))
                setattr(row_node, "_child_dir_candidates", self._compute_child_dir_candidates(row_html_file))
            db_node.children.append(row_node)
            if m_idx % 200 == 0:
                self._maybe_log_db_build_progress()
            if m_idx % 500 == 0:
                gc.collect(0)

        # 後続行HTMLで列型が判明・格上げされた場合のみ、先行行のCSV由来セルを補正
        if late_upgraded_cols:
            for rn in db_node.children:
                r_props = getattr(rn, "properties", None)
                if not isinstance(r_props, dict):
                    continue
                for col_k, new_t in late_upgraded_cols.items():
                    cur_p = r_props.get(col_k)
                    if not isinstance(cur_p, dict) or cur_p.get("type") == new_t:
                        continue
                    # CSVフォールバックで text/select 等のままだった文字列値のみ再変換
                    cur_val = cur_p.get("value")
                    if isinstance(cur_val, str) and cur_val.strip():
                        r_props[col_k] = _convert_csv_cell_by_type(col_k, cur_val.strip(), new_t)

        if total_csv_rows >= 500:
            gc.collect(0)

    @staticmethod
    def _parse_date_string(val: str) -> Optional[str]:
        return _parse_date_string(val)

    def _extract_properties_from_table(
        self,
        prop_table: Optional[Tag],
        col_types_out: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """<table class="properties"> から各行の型と値を抽出する。"""
        result: Dict[str, Dict[str, Any]] = {}
        if not prop_table:
            return result

        for tr in prop_table.find_all("tr"):
            th = tr.find("th")
            td = tr.find("td")
            if not th or not td:
                continue
            p_name = th.get_text(strip=True)
            if not p_name:
                continue

            tr_classes = tr.get("class") or []
            if isinstance(tr_classes, str):
                tr_classes = [tr_classes]

            detected_type = None
            for cls in tr_classes:
                if cls.startswith("property-row-") and cls != "property-row":
                    raw_t = cls[len("property-row-"):]
                    if raw_t in ("multi_select",):
                        detected_type = "multi_select"
                    elif raw_t in ("select",):
                        detected_type = "select"
                    elif raw_t in ("status",):
                        detected_type = "status"
                    elif raw_t in ("date", "created_time", "last_edited_time"):
                        detected_type = raw_t
                    elif raw_t in ("checkbox",):
                        detected_type = "checkbox"
                    elif raw_t in ("url",):
                        detected_type = "url"
                    elif raw_t in ("number",):
                        detected_type = "number"
                    elif raw_t in ("relation",):
                        detected_type = "relation"
                    elif raw_t in ("people", "person"):
                        detected_type = "people"
                    elif raw_t in ("created_by", "last_edited_by"):
                        detected_type = raw_t
                    elif raw_t in ("text", "rich_text", "email", "phone_number"):
                        detected_type = "text"

            if col_types_out is not None and detected_type:
                if detected_type == "multi_select" or p_name not in col_types_out:
                    col_types_out[p_name] = detected_type

            # 1. リレーションリンクの検出（url/text等と誤認しないよう未確定またはrelation列のみ対象）
            if detected_type in (None, "relation"):
                rel_links = td.find_all("a")
                relations = []
                for a in rel_links:
                    target_id = None
                    if a.get("data-notion-page-id"):
                        target_id = normalize_id(a["data-notion-page-id"])
                    else:
                        href = a.get("href", "")
                        if not href.startswith(("http://", "https://")) or "notion.so" in href or "notion.com" in href:
                            href_uids = extract_uuids(href)
                            if href_uids:
                                target_id = normalize_id(href_uids[-1])
                    if target_id:
                        relations.append({
                            "id": target_id,
                            "text": a.get_text(strip=True) or target_id[:8],
                        })
                if relations or detected_type == "relation":
                    if col_types_out is not None:
                        col_types_out.setdefault(p_name, "relation")
                    if relations:
                        result[p_name] = {
                            "type": "relation",
                            "relations": relations,
                            "relation": relations,
                            "value": relations,
                        }
                    continue

            # 1.5. ユーザー / 作成者 / 最終更新者 (property-row-people / person / created_by / last_edited_by)
            if detected_type in ("people", "created_by", "last_edited_by"):
                if col_types_out is not None:
                    col_types_out.setdefault(p_name, detected_type)
                users_list: List[Dict[str, Any]] = []
                user_els = td.find_all(class_="user")
                if user_els:
                    for u_el in user_els:
                        b_tag = u_el.find("b")
                        raw_uname = (b_tag.get_text(strip=True) if b_tag else u_el.get_text(strip=True)).lstrip("@").strip()
                        if not raw_uname:
                            continue
                        u_obj: Dict[str, Any] = {}
                        if is_uuid_like_user_label(raw_uname):
                            u_obj["id"] = normalize_id(raw_uname)
                        else:
                            u_obj["name"] = raw_uname
                        u_id = u_el.get("data-notion-user-id") or u_el.get("data-user-id")
                        u_email = u_el.get("data-email")
                        if u_id:
                            u_obj["id"] = normalize_id(u_id)
                        if u_email:
                            u_obj["person"] = {"email": u_email}
                        users_list.append(u_obj)
                else:
                    sel_spans_u = td.find_all("span", class_=lambda c: c and "selected-value" in c)
                    if sel_spans_u:
                        raw_names = [s.get_text(strip=True).lstrip("@").strip() for s in sel_spans_u if s.get_text(strip=True)]
                    else:
                        raw_txt = td.get_text(strip=True)
                        raw_names = [x.strip().lstrip("@").strip() for x in raw_txt.split(",") if x.strip()] if raw_txt else []
                    for rn in raw_names:
                        if rn:
                            if is_uuid_like_user_label(rn):
                                users_list.append({"id": normalize_id(rn)})
                            else:
                                users_list.append({"name": rn})
                if users_list:
                    prop_u: Dict[str, Any] = {
                        "type": detected_type,
                        "users": users_list,
                        "value": ", ".join((u.get("name") or DELETED_USER_LABEL) for u in users_list),
                    }
                    if detected_type in ("created_by", "last_edited_by"):
                        prop_u[detected_type] = users_list[0]
                    result[p_name] = prop_u
                continue

            # 2. 日付 / 作成日時 / 最終更新日時 (property-row-date / created_time / last_edited_time または <time> タグ)
            time_tags = td.find_all("time")
            if detected_type in ("date", "created_time", "last_edited_time") or (detected_type is None and time_tags):
                actual_dt_type = detected_type if detected_type in ("created_time", "last_edited_time") else "date"
                iso_start = None
                iso_end = None
                if time_tags:
                    t0 = time_tags[0]
                    raw_s = t0.get("datetime") or t0.get_text(strip=True)
                    iso_start = _parse_date_or_datetime(raw_s) or _parse_date_or_datetime(t0.get_text(strip=True))
                    if len(time_tags) >= 2:
                        t1 = time_tags[1]
                        raw_e = t1.get("datetime") or t1.get_text(strip=True)
                        iso_end = _parse_date_or_datetime(raw_e) or _parse_date_or_datetime(t1.get_text(strip=True))
                    elif any(sep in t0.get_text() for sep in ("→", "->", "〜")):
                        parts = re.split(r"\s*(?:→|->|〜)\s*", t0.get_text(strip=True))
                        if len(parts) >= 2:
                            iso_end = _parse_date_or_datetime(parts[1])
                else:
                    td_txt = td.get_text(strip=True)
                    dr = _parse_date_range(td_txt)
                    if dr:
                        iso_start, iso_end = dr

                if col_types_out is not None:
                    col_types_out.setdefault(p_name, actual_dt_type)
                if iso_start:
                    prop_obj: Dict[str, Any] = {
                        "type": actual_dt_type,
                        "start": iso_start,
                        "value": iso_start,
                    }
                    if iso_end:
                        prop_obj["end"] = iso_end
                    result[p_name] = prop_obj
                continue

            # 3. 複数選択 / 単一選択 / ステータス (<span class="selected-value">)
            sel_spans = td.find_all("span", class_=lambda c: c and "selected-value" in c)
            if detected_type == "multi_select" or (detected_type in (None, "select", "status") and len(sel_spans) > 1):
                if col_types_out is not None:
                    col_types_out[p_name] = "multi_select"
                if sel_spans:
                    items = [s.get_text(strip=True) for s in sel_spans if s.get_text(strip=True)]
                else:
                    raw_t = td.get_text(strip=True)
                    items = [x.strip() for x in raw_t.split(",") if x.strip()] if raw_t else []
                if items:
                    item_objs = [{"name": it, "value": it} for it in items]
                    result[p_name] = {
                        "type": "multi_select",
                        "items": item_objs,
                        "multi_select": item_objs,
                        "value": item_objs,
                    }
                continue

            if detected_type in ("select", "status") or (detected_type is None and len(sel_spans) == 1):
                actual_t = "status" if detected_type == "status" else "select"
                if col_types_out is not None and col_types_out.get(p_name) != "multi_select":
                    col_types_out.setdefault(p_name, actual_t)
                val_str = sel_spans[0].get_text(strip=True) if sel_spans else td.get_text(strip=True)
                if val_str:
                    result[p_name] = {
                        "type": actual_t,
                        actual_t: {"name": val_str},
                        "value": val_str,
                    }
                continue

            # 4. チェックボックス
            cb_el = td.find(class_=lambda c: c and "checkbox" in c) or td.find("input", attrs={"type": "checkbox"})
            if detected_type == "checkbox" or cb_el is not None:
                if col_types_out is not None:
                    col_types_out.setdefault(p_name, "checkbox")
                if cb_el is not None:
                    cb_cls = cb_el.get("class") or []
                    if isinstance(cb_cls, str):
                        cb_cls = [cb_cls]
                    is_checked = any("checkbox-on" in c for c in cb_cls) or (
                        cb_el.has_attr("checked") and not any("checkbox-off" in c for c in cb_cls)
                    )
                else:
                    txt = td.get_text(strip=True)
                    is_checked = txt in _CSV_CHECKBOX_TRUE
                result[p_name] = {
                    "type": "checkbox",
                    "checkbox": is_checked,
                    "value": is_checked,
                }
                continue

            # 5. URL
            if detected_type == "url":
                a_el = td.find("a")
                u_val = a_el.get("href") if (a_el and a_el.get("href")) else td.get_text(strip=True)
                if u_val:
                    result[p_name] = {
                        "type": "url",
                        "url": u_val,
                        "value": u_val,
                    }
                continue

            # 6. 数値
            if detected_type == "number":
                n_val = td.get_text(strip=True)
                if n_val:
                    parsed_n = _parse_safe_number(n_val)
                    final_n = parsed_n if parsed_n is not None else n_val
                    result[p_name] = {
                        "type": "number",
                        "number": final_n,
                        "value": final_n,
                    }
                continue

            # 7. その他テキスト (未指定型かつ日付形式なら日付として判別、改行 <br> は保持)
            if td.find("br"):
                for br in td.find_all("br"):
                    br.replace_with("\n")
                p_val = td.get_text().strip()
            else:
                p_val = td.get_text(strip=True)
            if p_val:
                dr = _parse_date_range(p_val) if detected_type != "text" else None
                if dr:
                    iso_d, iso_d_end = dr
                    if col_types_out is not None:
                        col_types_out.setdefault(p_name, "date")
                    prop_d_fb: Dict[str, Any] = {
                        "type": "date",
                        "start": iso_d,
                        "value": iso_d,
                    }
                    if iso_d_end:
                        prop_d_fb["end"] = iso_d_end
                    result[p_name] = prop_d_fb
                else:
                    if col_types_out is not None:
                        col_types_out.setdefault(p_name, "text")
                    prop_text: Dict[str, Any] = {"type": "text", "value": p_val}
                    if td.find("a") or td.find(class_="user"):
                        rt_items = self._parse_inline_rich_text(td)
                        if rt_items:
                            prop_text["rich_text"] = rt_items
                    result[p_name] = prop_text

        return result


    @staticmethod
    def _parse_data_uri(src: str) -> Optional[Tuple[bytes, str, str]]:
        """Data URI (data:image/...;base64,... または URLエンコード形式) を解析し、
        バイナリデータ、一意なファイル名、MIMEタイプを返す。
        """
        if not src or not src.startswith("data:image/"):
            return None
        header, sep, raw_data = src.partition(",")
        if not sep:
            return None

        parts = header[5:].split(";")
        mime_type = parts[0].strip().lower()
        is_base64 = any(p.strip().lower() == "base64" for p in parts[1:])

        try:
            if is_base64:
                clean_b64 = re.sub(r"\s+", "", raw_data)
                data_bytes = base64.b64decode(clean_b64)
            else:
                data_bytes = urllib.parse.unquote_to_bytes(raw_data)
        except Exception as e:
            logger.warning(f"Failed to decode data URI image: {e}")
            return None

        ext_map = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/jpg": ".jpg",
            "image/gif": ".gif",
            "image/webp": ".webp",
            "image/svg+xml": ".svg",
            "image/bmp": ".bmp",
        }
        ext = ext_map.get(mime_type.lower(), ".png")
        content_hash = hashlib.md5(data_bytes).hexdigest()[:10]
        filename = f"embedded_image_{content_hash}{ext}"
        return data_bytes, filename, mime_type

    @staticmethod
    def _strip_url_fragment_and_unquote(raw_ref: str) -> str:
        """URLフラグメント(#...)とクエリ(?...)を除去してからパーセントデコードする（先頭や%23の#を含むパスを壊さないため）。"""
        s = str(raw_ref).strip()
        if s.startswith("#") and "/" in s:
            s = s[0] + s[1:].split("#", 1)[0].split("?", 1)[0]
        else:
            s = s.split("#", 1)[0].split("?", 1)[0]
        return urllib.parse.unquote(s)

    def _prepare_attachment_candidates(self, src: str) -> Tuple[Optional[str], List[str]]:
        raw_unquoted = urllib.parse.unquote(str(src)).strip()
        ref_uuid = None
        att_match = ATTACHMENT_REF_PATTERN.match(raw_unquoted)
        if att_match:
            ref_uuid = att_match.group(1).replace("-", "").lower()
            candidate_raw_paths = [att_match.group(2).strip()]
        else:
            no_query = raw_unquoted.split("?", 1)[0].strip()
            stripped_frag = self._strip_url_fragment_and_unquote(src)
            candidate_raw_paths = [no_query]
            if stripped_frag and stripped_frag != no_query:
                candidate_raw_paths.append(stripped_frag)
            # 二重URLエンコード (%2520 等) や + 空白表記、Notionの特殊文字置換 (_ 等) へのフォールバック候補
            for extra_cand in (
                urllib.parse.unquote(no_query),
                urllib.parse.unquote_plus(str(src).split("?", 1)[0].split("#", 1)[0].strip()),
            ):
                if extra_cand and extra_cand not in candidate_raw_paths:
                    candidate_raw_paths.append(extra_cand)
        return ref_uuid, candidate_raw_paths

    @staticmethod
    def _normalize_sanitized_attachment_name(name: str) -> str:
        s = unicodedata.normalize("NFC", str(name or "").strip()).lower()
        return re.sub(r'[\\/:*?"<>|\s_+]+', "_", s).strip("_")

    def _read_cover_from_page_dirs(
        self,
        zf: zipfile.ZipFile,
        html_file: str,
        cover_src: str,
    ) -> Tuple[Optional[bytes], Optional[str]]:
        """カバー画像パスが通常探索で一致しない場合、当該ページの子フォルダ候補内の画像からサニタイズ一致・プレフィックス一致で探索する。"""
        raw_once = urllib.parse.unquote(str(cover_src).split("?", 1)[0].split("#", 1)[0]).replace("\\", "/").strip()
        clean_src = urllib.parse.unquote(raw_once)
        raw_bname = os.path.basename(clean_src)
        if not raw_bname:
            return None, None
        raw_stem, raw_ext = os.path.splitext(raw_bname)
        norm_target = self._normalize_sanitized_attachment_name(raw_bname)
        norm_stem = self._normalize_sanitized_attachment_name(raw_stem)
        image_exts = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp")
        dir_cands = [d.rstrip("/") + "/" for d in self._compute_child_dir_candidates(html_file) if d]
        if not dir_cands:
            return None, None

        def _match_entry(entry_path: str) -> bool:
            bname = os.path.basename(entry_path.replace("\\", "/"))
            if not bname.lower().endswith(image_exts):
                return False
            if self._normalize_sanitized_attachment_name(bname) == norm_target:
                return True
            e_stem, e_ext = os.path.splitext(bname)
            if raw_ext and e_ext.lower() != raw_ext.lower():
                return False
            norm_e_stem = self._normalize_sanitized_attachment_name(e_stem)
            if norm_stem and norm_e_stem and (norm_stem.startswith(norm_e_stem) or norm_e_stem.startswith(norm_stem)):
                if min(len(norm_stem), len(norm_e_stem)) >= 8:
                    return True
            return False

        dir_map = getattr(self, "_dir_direct_children", None) or {}
        for d_cand in dir_cands:
            for entry in dir_map.get(d_cand, ()):
                if _match_entry(entry):
                    try:
                        return zf.read(entry), entry
                    except Exception:
                        pass

        # _dir_direct_children 未構築時や MultiZipExtractor のグローバルインデックスを走査
        g_idx = getattr(self, "global_attachment_index", None) or {}
        if g_idx:
            for norm_f, (azp, orig_f) in (g_idx.get("name_map") or {}).items():
                if any(norm_f.startswith(dc) for dc in dir_cands) and _match_entry(norm_f):
                    try:
                        if azp == getattr(self, "zip_path", None):
                            return zf.read(orig_f), orig_f
                        return _read_attachment_bytes_from_zip(azp, orig_f), orig_f
                    except Exception:
                        pass

        name_map = getattr(self, "_name_map", None) or {}
        for norm_f, orig_f in name_map.items():
            if any(norm_f.startswith(dc) for dc in dir_cands) and _match_entry(norm_f):
                try:
                    return zf.read(orig_f), orig_f
                except Exception:
                    pass
        return None, None

    @staticmethod
    def _lookup_in_attachment_maps(
        candidate_raw_paths: List[str],
        current_dir: str,
        ref_uuid: Optional[str],
        name_map: Dict[str, Any],
        nfc_name_map: Dict[str, Any],
        basename_map: Dict[str, Any],
        nfc_basename_map: Dict[str, List[Any]],
        entry_path_extractor: Any = lambda v: v,
    ) -> Optional[Any]:
        for raw_path in candidate_raw_paths:
            clean_src = raw_path.replace("\\", "/").lstrip("/")
            if not clean_src:
                continue
            cand1 = os.path.normpath(os.path.join(current_dir, clean_src)).replace("\\", "/")
            cand2 = clean_src
            basename = os.path.basename(clean_src)
            nfc_cand1 = unicodedata.normalize("NFC", cand1)
            nfc_cand2 = unicodedata.normalize("NFC", cand2)
            nfc_basename = unicodedata.normalize("NFC", basename)

            if cand1 in name_map:
                return name_map[cand1]
            if nfc_cand1 in nfc_name_map:
                return nfc_name_map[nfc_cand1]
            if cand2 in name_map:
                return name_map[cand2]
            if nfc_cand2 in nfc_name_map:
                return nfc_name_map[nfc_cand2]

            if ref_uuid:
                for val in nfc_basename_map.get(nfc_basename, ()):
                    orig_f = entry_path_extractor(val)
                    nfc_norm_f = unicodedata.normalize("NFC", orig_f.replace("\\", "/"))
                    if ref_uuid in nfc_norm_f.replace("-", "").lower():
                        return val

            if basename in basename_map:
                return basename_map[basename]
            nfc_matches = nfc_basename_map.get(nfc_basename)
            if nfc_matches:
                return nfc_matches[0]
        return None

    def _resolve_zip_attachment_location(
        self, zf: zipfile.ZipFile, current_dir: str, src: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """現在ZIPおよび分割ZIP全体から添付ファイルの実体 (zip_path, entry_path) を探索する。"""
        if not src or src.startswith(("http://", "https://", "data:")):
            return None, None

        ref_uuid, candidate_raw_paths = self._prepare_attachment_candidates(src)

        name_map = getattr(self, "_name_map", None)
        nfc_name_map = getattr(self, "_nfc_name_map", None)
        basename_map = getattr(self, "_basename_map", None)
        nfc_basename_map = getattr(self, "_nfc_basename_map", None)
        if name_map is None or nfc_name_map is None or basename_map is None or nfc_basename_map is None:
            file_list = getattr(self, "_file_list", None) or zf.namelist()
            name_map = {f.replace("\\", "/"): f for f in file_list}
            nfc_name_map = {unicodedata.normalize("NFC", k): v for k, v in name_map.items()}
            basename_map = {}
            nfc_basename_map = {}
            for norm_f, orig_f in name_map.items():
                bname = os.path.basename(norm_f)
                basename_map.setdefault(bname, orig_f)
                nfc_bname = unicodedata.normalize("NFC", bname)
                nfc_basename_map.setdefault(nfc_bname, []).append(orig_f)
            self._name_map = name_map
            self._nfc_name_map = nfc_name_map
            self._basename_map = basename_map
            self._nfc_basename_map = nfc_basename_map

        local_hit = self._lookup_in_attachment_maps(
            candidate_raw_paths,
            current_dir,
            ref_uuid,
            name_map,
            nfc_name_map,
            basename_map,
            nfc_basename_map,
        )
        if local_hit:
            return self.zip_path, local_hit

        g_idx = getattr(self, "global_attachment_index", None) or {}
        if g_idx:
            global_hit = self._lookup_in_attachment_maps(
                candidate_raw_paths,
                current_dir,
                ref_uuid,
                g_idx.get("name_map", {}),
                g_idx.get("nfc_name_map", {}),
                g_idx.get("basename_map", {}),
                g_idx.get("nfc_basename_map", {}),
                entry_path_extractor=lambda v: v[1],
            )
            if global_hit:
                return global_hit[0], global_hit[1]

        return None, None

    def _resolve_zip_attachment_path(
        self, zf: zipfile.ZipFile, current_dir: str, src: str
    ) -> Optional[str]:
        """ZIP内から相対パス指定されたファイルの実体エントリパスを安全に探索・特定する（実体読込は行わない）。"""
        _, entry = self._resolve_zip_attachment_location(zf, current_dir, src)
        return entry

    def _read_zip_attachment_bytes(
        self, zf: zipfile.ZipFile, current_dir: str, src: str
    ) -> Tuple[Optional[bytes], Optional[str]]:
        """ZIP内から相対パス指定されたファイルの実体バイナリを安全に探索・取得する。"""
        target_zip, target = self._resolve_zip_attachment_location(zf, current_dir, src)
        if target and target_zip:
            try:
                if target_zip == self.zip_path:
                    data = zf.read(target)
                else:
                    data = _read_attachment_bytes_from_zip(target_zip, target)
                return data, target
            except Exception as e:
                logger.warning(f"Error reading attachment from ZIP ({target}): {e}")
                return None, target

        clean_src = urllib.parse.unquote(src).replace("\\", "/").lstrip("/")
        cand1 = os.path.normpath(os.path.join(current_dir, clean_src)).replace("\\", "/")
        return None, cand1

    def _extract_page_comments(self, soup: BeautifulSoup) -> List[Dict[str, Any]]:
        """Notion HTMLエクスポートから最上位ページコメントを抽出する。"""
        comments = []
        for details in soup.find_all("details"):
            summary = details.find("summary")
            if not summary:
                continue
            stext = summary.get_text().strip()
            if stext in ("ページコメント", "Page comments", "Comments"):
                for li in details.find_all("li"):
                    user_span = li.find(class_="user")
                    author = "Notion User"
                    created_time = ""
                    if user_span:
                        b_tag = user_span.find("b")
                        if b_tag:
                            author = b_tag.get_text().strip()
                        else:
                            author = user_span.get_text().strip()
                        time_tag = user_span.find("time") or li.find("time")
                        if time_tag:
                            created_time = time_tag.get_text().strip()

                    text_divs = [d for d in li.find_all("div", recursive=False) if not d.find(class_="user")]
                    c_text = ""
                    if text_divs:
                        c_text = text_divs[0].get_text().strip()
                    elif li.find("div"):
                        all_divs = li.find_all("div")
                        if len(all_divs) >= 2:
                            c_text = all_divs[1].get_text().strip()

                    if c_text:
                        comments.append({
                            "created_by": {"name": author},
                            "created_time": created_time,
                            "rich_text": [{"type": "text", "text": {"content": c_text}, "plain_text": c_text}],
                        })
        return comments

    def _parse_elements_to_blocks(
        self,
        container: Tag,
        zf: zipfile.ZipFile,
        current_dir: str,
        db_csv_map: Optional[Dict[str, str]] = None,
        in_synced_wrapper: bool = False,
    ) -> List[Dict[str, Any]]:
        """HTMLコンテナ配下の要素をNotion互換のブロック辞書リストに変換する。"""
        db_csv_map = db_csv_map or {}
        blocks = []

        def _mark_missing_zip_attachment(obj: Dict[str, Any], raw_src: str, filename_label: str) -> None:
            obj["_attachment_missing_in_zip"] = True
            obj["_attachment_uploaded"] = False
            obj["_missing_attachment_src"] = raw_src
            label = filename_label or raw_src or "不明ファイル"
            obj["_missing_attachment_warning"] = (
                f"ZIP未収録の添付ファイル・メディア '{label}' ({obj.get('type', 'file')}) を検出しました"
            )

        def _tag_synced_blocks(blk_list: List[Dict[str, Any]]) -> None:
            for b in blk_list:
                if not isinstance(b, dict):
                    continue
                b["_via_synced_block"] = True
                if b.get("_missing_attachment_warning") and "[同期ブロック経由]" not in b["_missing_attachment_warning"]:
                    b["_missing_attachment_warning"] += " [同期ブロック経由]"
                if b.get("children_blocks"):
                    _tag_synced_blocks(b["children_blocks"])

        def _normalize_extracted_color(col: Optional[str]) -> str:
            if not col:
                return "default"
            c_norm = str(col).strip()
            if c_norm == "teal":
                return "green"
            elif c_norm == "teal_background":
                return "green_background"
            return c_norm or "default"

        def _get_element_block_color(classes_list: Any, tag_el: Optional[Tag] = None) -> str:
            if isinstance(classes_list, str):
                classes_list = [classes_list]
            for c in classes_list or []:
                if c.startswith("block-color-"):
                    return _normalize_extracted_color(c.replace("block-color-", ""))
            if tag_el is not None:
                hl = tag_el.get("data-notion-highlight")
                if hl:
                    return _normalize_extracted_color(hl)
            return "default"

        for el in container.children:
            if not isinstance(el, Tag):
                continue

            tag = el.name.lower()
            el_id = el.get("id") or f"b_{len(blocks)}"
            classes = el.get("class", [])

            # 1. 見出し
            if tag in ("h1", "h2", "h3", "h4"):
                b_color = _get_element_block_color(classes, el)
                h_type = f"heading_{tag[1]}"
                blocks.append({
                    "id": el_id,
                    "type": h_type,
                    h_type: {"rich_text": self._parse_inline_rich_text(el, ignore_block_color=True), "color": b_color, "is_toggleable": False},
                })

            # 2. 段落
            elif tag == "p":
                b_color = _get_element_block_color(classes, el)
                blocks.append({
                    "id": el_id,
                    "type": "paragraph",
                    "paragraph": {"rich_text": self._parse_inline_rich_text(el, ignore_block_color=True), "color": b_color},
                })

            # 3. 箇条書きリスト
            elif tag == "ul" and "bulleted-list" in classes:
                for li in el.find_all("li", recursive=False):
                    li_id = li.get("id") or el_id
                    li_color = _get_element_block_color(li.get("class", []), li)
                    rich_texts, child_blocks = self._extract_list_item_content(
                        li, zf, current_dir, db_csv_map=db_csv_map
                    )
                    blocks.append({
                        "id": li_id,
                        "type": "bulleted_list_item",
                        "bulleted_list_item": {"rich_text": rich_texts, "color": li_color},
                        "children_blocks": child_blocks,
                        "has_children": bool(child_blocks),
                    })

            # 4. 番号付きリスト
            elif tag == "ol" and "numbered-list" in classes:
                for li in el.find_all("li", recursive=False):
                    li_id = li.get("id") or el_id
                    li_color = _get_element_block_color(li.get("class", []), li)
                    rich_texts, child_blocks = self._extract_list_item_content(
                        li, zf, current_dir, db_csv_map=db_csv_map
                    )
                    blocks.append({
                        "id": li_id,
                        "type": "numbered_list_item",
                        "numbered_list_item": {"rich_text": rich_texts, "color": li_color},
                        "children_blocks": child_blocks,
                        "has_children": bool(child_blocks),
                    })

            # 5. ToDoリスト
            elif tag == "ul" and "to-do-list" in classes:
                for li in el.find_all("li", recursive=False):
                    li_id = li.get("id") or el_id
                    li_color = _get_element_block_color(li.get("class", []), li)
                    inp = li.find("input", type="checkbox", recursive=False) or li.find("input", type="checkbox")
                    is_checked = False
                    if inp:
                        is_checked = inp.has_attr("checked") or "checkbox-on" in inp.get("class", [])

                    rich_texts, child_blocks = self._extract_list_item_content(
                        li, zf, current_dir, db_csv_map=db_csv_map, skip_classes=["indented", "checkbox"]
                    )

                    blocks.append({
                        "id": li_id,
                        "type": "to_do",
                        "to_do": {
                            "rich_text": rich_texts,
                            "checked": is_checked,
                            "color": li_color,
                        },
                        "children_blocks": child_blocks,
                        "has_children": bool(child_blocks),
                    })

            # 6. トグル
            elif tag == "details":
                b_color = _get_element_block_color(classes, el)
                summary = el.find("summary")
                summary_text = self._parse_inline_rich_text(summary, ignore_block_color=True) if summary else []
                child_blocks = []
                indented = el.find(class_="indented")
                if indented:
                    child_blocks = self._parse_elements_to_blocks(indented, zf, current_dir, db_csv_map=db_csv_map)
                else:
                    # summary 以外の要素
                    content_div = soup_tag = Tag(name="div")
                    for c in el.children:
                        if c != summary and isinstance(c, Tag):
                            content_div.append(c)
                    child_blocks = self._parse_elements_to_blocks(content_div, zf, current_dir, db_csv_map=db_csv_map)

                blocks.append({
                    "id": el_id,
                    "type": "toggle",
                    "toggle": {"rich_text": summary_text, "color": b_color},
                    "children_blocks": child_blocks,
                    "has_children": bool(child_blocks),
                })

            # 7. 引用
            elif tag == "blockquote":
                b_color = _get_element_block_color(classes, el)
                rich_texts, child_blocks = self._extract_list_item_content(el, zf, current_dir, db_csv_map=db_csv_map)
                blocks.append({
                    "id": el_id,
                    "type": "quote",
                    "quote": {"rich_text": rich_texts, "color": b_color},
                    "children_blocks": child_blocks,
                    "has_children": bool(child_blocks),
                })

            # 8. コールアウト
            elif tag == "aside" or "callout" in classes:
                from src.icon_mapper import resolve_notion_icon_to_emoji, is_unicode_emoji
                bg_color = el.get("data-notion-callout-background") or el.get("data-notion-highlight") or "default"
                if "block-color-" in str(classes):
                    for c in classes:
                        if c.startswith("block-color-"):
                            bg_color = c.replace("block-color-", "")
                            break
                bg_color = _normalize_extracted_color(bg_color)

                icon_val = el.get("data-notion-callout-icon")
                if not icon_val:
                    icon_el = el.find("span", class_="icon")
                    if icon_el:
                        if icon_el.get("data-emoji"):
                            icon_val = icon_el["data-emoji"]
                        elif is_unicode_emoji(icon_el.get_text(strip=True)):
                            icon_val = icon_el.get_text(strip=True)
                if not icon_val:
                    icon_img = el.find("img", class_="icon")
                    if icon_img and icon_img.get("src"):
                        icon_val = icon_img["src"]

                resolved_emoji = resolve_notion_icon_to_emoji(icon_val) if icon_val else None

                callout_rich_text, callout_children = self._extract_callout_content(
                    el, zf, current_dir, db_csv_map=db_csv_map
                )

                blocks.append({
                    "id": el_id,
                    "type": "callout",
                    "callout": {
                        "rich_text": callout_rich_text,
                        "icon": {"type": "emoji", "emoji": resolved_emoji} if resolved_emoji else None,
                        "color": bg_color,
                    },
                    "children_blocks": callout_children,
                    "has_children": bool(callout_children),
                })

            # 9. コードブロック（素の <pre> またはキャプション付き <figure><pre class="code">...</pre><figcaption>...</figcaption></figure>）
            elif (code_block := self._extract_code_block_element(el, el_id, classes)) is not None:
                blocks.append(code_block)

            # 10. 数式 (Equation)
            elif (tag == "figure" and "equation" in classes) or el.get("data-notion-equation"):
                expr = el.get("data-notion-equation") or el.text.strip()
                blocks.append({
                    "id": el_id,
                    "type": "equation",
                    "equation": {"expression": expr},
                })

            # 11. シンプルテーブル
            elif tag == "table" and ("simple-table" in classes or "table" in classes):
                has_col_header = bool(el.find("thead") or el.find("th"))
                table_rows = []
                for tr in el.find_all("tr"):
                    row_cells = []
                    for td in tr.find_all(["td", "th"]):
                        row_cells.append(self._parse_inline_rich_text(td))
                    table_rows.append({
                        "type": "table_row",
                        "table_row": {"cells": row_cells},
                    })
                blocks.append({
                    "id": el_id,
                    "type": "table",
                    "table": {
                        "table_width": len(table_rows[0]["table_row"]["cells"]) if table_rows else 0,
                        "has_column_header": has_col_header,
                        "has_row_header": False,
                    },
                    "children_blocks": table_rows,
                })

            # 12. 区切り線
            elif tag == "hr":
                blocks.append({"id": el_id, "type": "divider", "divider": {}})

            # 12-b. 目次 (Table of Contents)
            elif tag == "nav" or "table-of-contents" in classes or "table_of_contents" in classes:
                blocks.append({
                    "id": el_id,
                    "type": "table_of_contents",
                    "table_of_contents": {},
                })

            # 12-c. マルチコラム (Multi-columns / column_list)
            elif "column-list" in classes or "column_list" in classes:
                col_blocks = []
                col_divs = el.find_all(class_=lambda c: c and ("column" in c and "column-list" not in c), recursive=False)
                if not col_divs:
                    col_divs = el.find_all(class_="column")
                for c_idx, c_div in enumerate(col_divs):
                    c_id = c_div.get("id") or f"{el_id}_col_{c_idx}"
                    c_children = self._parse_elements_to_blocks(c_div, zf, current_dir, db_csv_map=db_csv_map)
                    col_blocks.append({
                        "id": c_id,
                        "type": "column",
                        "column": {},
                        "children_blocks": c_children,
                    })
                blocks.append({
                    "id": el_id,
                    "type": "column_list",
                    "column_list": {},
                    "children_blocks": col_blocks,
                })

            # 13. データベースビュー (collection-content)
            elif "collection-content" in classes or "collection-content-wrapper" in classes or el.find(class_="collection-title"):
                collection_el = el if "collection-content" in classes else el.find(class_="collection-content")
                db_el_id = (
                    collection_el.get("id")
                    if isinstance(collection_el, Tag) and collection_el.get("id")
                    else None
                ) or el_id
                via_synced_wrapper = bool(
                    collection_el is not None
                    and collection_el is not el
                    and tag == "div"
                    and el.get("dir") == "auto"
                )
                db_title = "Untitled Database"
                title_el = el.find(class_="collection-title")
                if title_el:
                    db_title = title_el.text.strip()

                # 直前の見出しからビュータイプやグループ化を推測
                prev_text = ""
                heading_sibling = el.find_previous_sibling(["h2", "h3", "h1"])
                if heading_sibling:
                    prev_text = heading_sibling.text.strip()
                elif el.find_previous_sibling(["p"]):
                    prev_text = el.find_previous_sibling(["p"]).text.strip()

                view_type = "table"
                group_field = None
                if "カンバン" in prev_text or "Board" in prev_text or "board" in prev_text:
                    view_type = "board"
                    group_field = "優先度"
                elif "ギャラリー" in prev_text or "Gallery" in prev_text:
                    view_type = "gallery"
                elif "グループ化" in prev_text or "Group by" in prev_text:
                    view_type = "table"
                    group_field = "ステータス"

                view_info = {
                    "name": prev_text or db_title,
                    "type": view_type,
                    "configuration": {"group_by": {"property_name": group_field} if group_field else None},
                }

                # 実DBノードとのID一致を最優先し、一致しない場合のみタイトル正規化紐付けを行う
                real_db_id = None
                norm_el_id = normalize_id(db_el_id) if db_el_id else ""
                if norm_el_id and db_csv_map and norm_el_id in db_csv_map:
                    real_db_id = norm_el_id
                norm_db_title = normalize_db_title(db_title)
                if not real_db_id and norm_db_title and db_csv_map:
                    tls = getattr(self, "_tls", None)
                    raw_cands = getattr(tls, "current_child_dir_candidates", None) if tls is not None else None
                    child_dir_cands = [
                        c.replace("\\", "/").rstrip("/") + "/"
                        for c in (raw_cands or [])
                        if c
                    ]
                    cur_dir_norm = (current_dir or "").replace("\\", "/").strip("/")
                    cur_dir_parts = [p for p in cur_dir_norm.split("/") if p] if cur_dir_norm else []

                    def _db_locality_score(csv_path: str, cand_id: str) -> Tuple[int, int, int, str]:
                        v_norm = urllib.parse.unquote(str(csv_path or "")).replace("\\", "/").lstrip("/")
                        v_dir = os.path.dirname(v_norm).strip("/")
                        tier = 5
                        extra = 0
                        if child_dir_cands:
                            for cd in child_dir_cands:
                                cd_unq = urllib.parse.unquote(cd).lstrip("/")
                                if v_norm.startswith(cd_unq):
                                    rel = v_norm[len(cd_unq):]
                                    if "/" not in rel:
                                        tier = 0
                                    else:
                                        tier = min(tier, 1)
                                        extra = rel.count("/")
                                    break
                        if tier > 2 and cur_dir_norm:
                            if v_dir == cur_dir_norm:
                                tier = 2
                            elif v_norm.startswith(cur_dir_norm + "/"):
                                tier = 3
                                extra = v_norm[len(cur_dir_norm) + 1 :].count("/")
                            elif cur_dir_parts:
                                v_parts = [p for p in v_dir.split("/") if p] if v_dir else []
                                common = 0
                                for a_p, b_p in zip(cur_dir_parts, v_parts):
                                    if a_p == b_p:
                                        common += 1
                                    else:
                                        break
                                if common > 0:
                                    tier = 4
                                    extra = -common
                        is_all = 1 if v_norm.lower().endswith("_all.csv") else 0
                        return (tier, extra, is_all, v_norm)

                    best_score: Optional[Tuple[int, int, int, str]] = None
                    best_db_id: Optional[str] = None
                    for k, v in db_csv_map.items():
                        cand_id: Optional[str] = None
                        base_v = os.path.splitext(os.path.basename(urllib.parse.unquote(str(v))))[0]
                        v_title = re.sub(r"\s+[0-9a-fA-F]{32}(?:_all)?$", "", base_v).strip()
                        if normalize_db_title(v_title) == norm_db_title:
                            v_uids = UUID_PATTERN.findall(base_v)
                            if v_uids:
                                cand_id = normalize_id(v_uids[-1])
                            elif len(k) in (32, 36) and k != base_v:
                                cand_id = k
                        elif normalize_db_title(os.path.basename(urllib.parse.unquote(str(k)))) == norm_db_title:
                            k_uids = UUID_PATTERN.findall(k)
                            if k_uids:
                                cand_id = normalize_id(k_uids[-1])
                        if cand_id:
                            sc = _db_locality_score(v, cand_id)
                            if best_score is None or sc < best_score:
                                best_score = sc
                                best_db_id = cand_id
                    if best_db_id:
                        real_db_id = best_db_id

                target_db_id = real_db_id or db_el_id

                fallback_rows: List[List[str]] = []
                table_el = collection_el.find("table") if isinstance(collection_el, Tag) else el.find("table")
                if isinstance(table_el, Tag):
                    for tr in table_el.find_all("tr"):
                        cells = tr.find_all(["th", "td"], recursive=False)
                        if not cells:
                            cells = tr.find_all(["th", "td"])
                        row_vals = [c.get_text(" ", strip=True) for c in cells]
                        if any(row_vals):
                            fallback_rows.append(row_vals)

                db_block: Dict[str, Any] = {
                    "id": db_el_id,
                    "type": "child_database",
                    "is_linked_database": True,
                    "data_sources": [{"name": db_title, "id": target_db_id}],
                    "database_id": target_db_id,
                    "views": [view_info],
                }
                if fallback_rows:
                    db_block["fallback_rows"] = fallback_rows
                if via_synced_wrapper:
                    db_block["_via_synced_block"] = True
                if len(el.find_all("tr")) <= 1:
                    self._zero_row_collection_count = getattr(self, "_zero_row_collection_count", 0) + 1
                    logger.debug(
                        f"[HTML-EXTRACT] 0-row collection-content extracted: "
                        f"id={db_el_id!r}, db_title={db_title!r}, target_db_id={target_db_id!r}, "
                        f"view_name={view_info.get('name')!r}, html_dir={current_dir!r}"
                    )
                blocks.append(db_block)

            # 14. 画像 / 子ページリンク / 外部ファイル・動画・音声・埋め込み
            elif (
                tag in ("figure", "iframe", "embed", "object")
                or "link-to-page" in classes
                or "file" in classes
                or "source" in classes
                or "pdf" in classes
            ):
                if tag in ("iframe", "embed", "object"):
                    a_tag = None
                    media_tag = el
                    href = (el.get("src") or el.get("data") or "").strip()
                    raw_link_text = (el.get("title") or el.get("aria-label") or el.get_text(" ", strip=True) or "").strip()
                else:
                    a_tag = el.find("a")
                    media_tag = el.find(["embed", "iframe", "object"])
                    href = (a_tag.get("href") or "") if a_tag else ""
                    if (not href.strip() or href.strip().startswith("#")) and media_tag:
                        media_src = (media_tag.get("src") or media_tag.get("data") or "").strip()
                        if media_src:
                            href = media_src
                    if not href.strip():
                        av_tag = el.find(["video", "audio"])
                        if av_tag:
                            src_tag = av_tag.find("source")
                            href = (av_tag.get("src") or (src_tag.get("src") if src_tag else "") or "").strip()
                    raw_link_text = (
                        (a_tag.get_text(" ", strip=True) or a_tag.get("data-notion-file-alias") or "")
                        if a_tag
                        else ""
                    )
                    if not raw_link_text and media_tag:
                        raw_link_text = (media_tag.get("title") or media_tag.get("aria-label") or "").strip()

                img_tag = el.find("img")
                figcaption = el.find("figcaption")
                caption_text = normalize_attachment_display_name(figcaption.get_text().strip()) if figcaption else ""
                caption_rich = [{"type": "text", "text": {"content": caption_text}}] if caption_text else []

                unquoted_href = urllib.parse.unquote(href).strip() if href else ""
                att_ref_match = ATTACHMENT_REF_PATTERN.match(unquoted_href) if unquoted_href else None
                has_file_attr = bool(
                    a_tag and (a_tag.has_attr("data-notion-file") or a_tag.has_attr("data-notion-file-alias"))
                )
                is_explicit_file_el = "file" in classes or has_file_attr or bool(att_ref_match)
                href_no_q = unquoted_href.split("?", 1)[0].split("#", 1)[0]
                href_basename = os.path.basename(href_no_q.replace("\\", "/"))
                is_notion_html_target = (
                    href_no_q.lower().endswith(".html")
                    and not href_no_q.lower().startswith(("http://", "https://"))
                    and bool(UUID_PATTERN.search(href_basename))
                )

                # 子ページリンク判定
                # 注: 子ページアイコンとして <img> (例: airplane_purple.svg) が内包されるため、画像ブロック判定より優先して評価する
                # 添付 HTML ファイル（32桁UUID無し、または file 属性付き）は子ページではなく添付ファイルとして扱う
                is_subpage_link = "link-to-page" in classes or (
                    a_tag is not None
                    and not is_explicit_file_el
                    and (bool(a_tag.get("data-notion-page-id")) or (is_notion_html_target and "image" not in classes))
                )

                href_path_lower = (
                    att_ref_match.group(2).strip().lower()
                    if att_ref_match
                    else (
                        unquoted_href.split("?", 1)[0].lower()
                        if (href and not str(href).strip().startswith(("http://", "https://")))
                        else urllib.parse.unquote(urllib.parse.urlparse(str(href or "").strip().split("#", 1)[0]).path).lower()
                    )
                )
                is_non_image_attachment = bool(
                    href_path_lower.endswith(
                        (".pdf", ".mp3", ".wav", ".m4a", ".aac", ".mp4", ".mov", ".webm", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".csv", ".txt")
                    )
                    or (href_path_lower.endswith(".html") and not is_subpage_link)
                    or "pdf" in classes
                    or "file" in classes
                    or "source" in classes
                )
                is_icon_only_img = bool(
                    img_tag and (
                        any(ic in (img_tag.get("class") or []) for ic in ("icon", "notion-static-icon", "property-icon"))
                        or is_non_image_attachment
                    )
                )

                if is_subpage_link:
                    p_title = a_tag.get_text().strip() if a_tag else "Subpage"
                    target_id = None
                    if a_tag:
                        page_id_attr = a_tag.get("data-notion-page-id")
                        if page_id_attr:
                            target_id = normalize_id(page_id_attr)
                        else:
                            m = UUID_PATTERN.findall(unquoted_href) if unquoted_href else []
                            if not m and href:
                                m = UUID_PATTERN.findall(href)
                            if m:
                                target_id = normalize_id(m[-1])

                    is_db = target_id in db_csv_map if target_id else False
                    if is_db:
                        blocks.append({
                            "id": target_id or el_id,
                            "type": "child_database",
                            "is_linked_database": False,
                            "_is_simple_link": True,
                            "database_title": p_title,
                            "child_database": {"title": p_title},
                        })
                    else:
                        blocks.append({
                            "id": target_id or el_id,
                            "type": "child_page",
                            "child_page": {"title": p_title},
                        })

                # 画像ブロック (figure.image または内部にimgタグを含む場合; 添付ファイルアイコンは除外)
                elif "image" in classes or (img_tag and not is_icon_only_img):
                    src = img_tag.get("src") if img_tag else href
                    if src:
                        data_uri_info = self._parse_data_uri(src)
                        if data_uri_info:
                            data_bytes, filename, mime = data_uri_info
                            block_obj = AttachmentBlockDict({
                                "id": el_id,
                                "type": "image",
                                "image": {
                                    "type": "file",
                                    "caption": caption_rich,
                                    "external": None,
                                    "file": {"url": filename},
                                },
                                "_attachment_filename": filename,
                                "_attachment_bytes": data_bytes,
                            })
                            self._record_attachment_loaded(f"Loaded inline base64/data URI image: {filename} ({len(data_bytes)} bytes)")
                            blocks.append(block_obj)
                        elif src.startswith(("http://", "https://")) and is_broken_or_placeholder_url(src):
                            blocks.append(
                                build_unsupported_external_embed_block(
                                    block_id=el_id,
                                    block_type="unsupported",
                                    service_name="画像埋め込み / 未対応リンク",
                                    url="",
                                    raw_label=caption_text,
                                    reason="broken_or_placeholder_url",
                                    caption=caption_rich,
                                )
                            )
                        else:
                            is_external = src.startswith(("http://", "https://"))
                            resolved_zip, resolved_path = (None, None)
                            if not is_external:
                                resolved_zip, resolved_path = self._resolve_zip_attachment_location(zf, current_dir, src)
                            if resolved_path:
                                img_filename = unicodedata.normalize("NFC", os.path.basename(resolved_path))
                            else:
                                img_filename = unicodedata.normalize("NFC", os.path.basename(self._strip_url_fragment_and_unquote(src)))

                            block_obj = AttachmentBlockDict({
                                "id": el_id,
                                "type": "image",
                                "image": {
                                    "type": "external" if is_external else "file",
                                    "caption": caption_rich,
                                    "external": {"url": src} if is_external else None,
                                    "file": {"url": src} if (resolved_path or not is_external) else None,
                                },
                                "_attachment_filename": img_filename,
                            })
                            if resolved_path:
                                block_obj["_attachment_zip_path"] = resolved_zip or self.zip_path
                                block_obj["_attachment_zip_entry"] = resolved_path
                                self._record_attachment_loaded(f"Resolved inline image attachment in ZIP: {resolved_path}")
                            elif not is_external:
                                logger.debug(f"Image attachment not found in ZIP: src='{src}'")
                                _mark_missing_zip_attachment(block_obj, src, img_filename)
                            blocks.append(block_obj)
                else:
                    clean_href = href.strip() if href else ""
                    lower_href = clean_href.lower()
                    is_external = clean_href.startswith(("http://", "https://"))
                    display_name = normalize_attachment_display_name(raw_link_text)
                    raw_label = display_name or caption_text
                    media_tag_present = tag in ("iframe", "embed", "object") or el.find(["embed", "iframe", "object"]) is not None
                    is_bookmark = "bookmark" in classes or el.find(class_="bookmark") is not None

                    if is_bookmark:
                        if is_broken_or_placeholder_url(clean_href, allow_notion_page_url=True):
                            blocks.append(
                                build_unsupported_external_embed_block(
                                    block_id=el_id,
                                    block_type="unsupported",
                                    service_name="Web Bookmark",
                                    url="",
                                    raw_label=raw_label,
                                    reason="broken_or_placeholder_url",
                                    caption=caption_rich,
                                )
                            )
                        else:
                            blocks.append({
                                "id": el_id,
                                "type": "bookmark",
                                "bookmark": {"url": clean_href},
                            })
                    elif is_broken_or_placeholder_url(clean_href):
                        hint_svc = (
                            "Google Drive"
                            if "drive" in raw_label.lower()
                            else ("<iframe> 埋め込み" if media_tag_present else "外部埋め込み / 未対応リンク")
                        )
                        blocks.append(
                            build_unsupported_external_embed_block(
                                block_id=el_id,
                                block_type="unsupported",
                                service_name=hint_svc,
                                url="",
                                raw_label=raw_label,
                                reason="broken_or_placeholder_url",
                                caption=caption_rich,
                            )
                        )
                    elif any(svc in lower_href for svc in ("figma.com", "maps.google", "codepen.io")):
                        blocks.append({
                            "id": el_id,
                            "type": "embed",
                            "embed": {"url": clean_href},
                        })
                    elif (ext_app := classify_external_app_url(clean_href)) is not None:
                        svc_name, ext_block_type = ext_app
                        blocks.append(
                            build_unsupported_external_embed_block(
                                block_id=el_id,
                                block_type=ext_block_type,
                                service_name=svc_name,
                                url=clean_href,
                                raw_label=raw_label,
                                reason="external_app_auth_required",
                                caption=caption_rich,
                            )
                        )
                    else:
                        has_notion_file_attr = bool(
                            a_tag and (a_tag.has_attr("data-notion-file") or a_tag.has_attr("data-notion-file-alias"))
                        )
                        is_preview_disabled_file = bool(
                            has_notion_file_attr
                            and "pdf" not in classes
                            and not media_tag_present
                        )

                        if att_ref_match:
                            att_filename = unicodedata.normalize("NFC", os.path.basename(att_ref_match.group(2).strip()))
                        else:
                            href_path = urllib.parse.urlparse(unquoted_href).path if is_external else self._strip_url_fragment_and_unquote(clean_href)
                            att_filename = unicodedata.normalize("NFC", os.path.basename(href_path))

                        resolved_path = None
                        resolved_zip = None
                        if not is_external:
                            resolved_zip, resolved_path = self._resolve_zip_attachment_location(zf, current_dir, clean_href)
                            if not resolved_path and display_name and display_name != att_filename:
                                resolved_zip, resolved_path = self._resolve_zip_attachment_location(zf, current_dir, display_name)
                        if resolved_path:
                            att_filename = unicodedata.normalize("NFC", os.path.basename(resolved_path))
                        if not att_filename and display_name:
                            att_filename = unicodedata.normalize("NFC", os.path.basename(display_name))

                        is_attachment_uri = bool(att_ref_match)
                        fallback_external = {"url": clean_href} if (is_external or (not resolved_path and not is_attachment_uri)) else None
                        resolved_type = "file" if (resolved_path or is_attachment_uri) else "external"

                        if (
                            not is_preview_disabled_file
                            and (
                                att_filename.lower().endswith(".pdf")
                                or href_path_lower.endswith(".pdf")
                                or (resolved_path or "").lower().endswith(".pdf")
                                or "pdf" in classes
                            )
                        ):
                            pdf_obj = AttachmentBlockDict({
                                "id": el_id,
                                "type": "pdf",
                                "pdf": {
                                    "type": resolved_type,
                                    "caption": caption_rich,
                                    "external": None if resolved_path else fallback_external,
                                    "file": {"url": att_filename} if (resolved_path or is_attachment_uri) else None,
                                },
                                "_attachment_filename": att_filename,
                            })
                            if display_name:
                                pdf_obj["_display_name"] = display_name
                            if resolved_path:
                                pdf_obj["_attachment_zip_path"] = resolved_zip or self.zip_path
                                pdf_obj["_attachment_zip_entry"] = resolved_path
                                self._record_attachment_loaded(f"Resolved inline PDF attachment in ZIP: {resolved_path}")
                            elif not is_external:
                                logger.debug(f"PDF attachment not found in ZIP: href='{clean_href}', filename='{att_filename}'")
                                _mark_missing_zip_attachment(pdf_obj, clean_href, display_name or att_filename)
                            blocks.append(pdf_obj)
                        elif href_path_lower.endswith((".mp3", ".wav", ".m4a", ".aac")) or att_filename.lower().endswith((".mp3", ".wav", ".m4a", ".aac")):
                            audio_obj = AttachmentBlockDict({
                                "id": el_id,
                                "type": "audio",
                                "audio": {
                                    "type": resolved_type,
                                    "caption": caption_rich,
                                    "external": None if resolved_path else fallback_external,
                                    "file": {"url": att_filename} if (resolved_path or is_attachment_uri) else None,
                                },
                                "_attachment_filename": att_filename,
                            })
                            if resolved_path:
                                audio_obj["_attachment_zip_path"] = resolved_zip or self.zip_path
                                audio_obj["_attachment_zip_entry"] = resolved_path
                                self._record_attachment_loaded(f"Resolved inline audio attachment in ZIP: {resolved_path}")
                            elif not is_external:
                                logger.debug(f"Audio attachment not found in ZIP: href='{clean_href}', filename='{att_filename}'")
                                _mark_missing_zip_attachment(audio_obj, clean_href, display_name or att_filename)
                            blocks.append(audio_obj)
                        elif (
                            href_path_lower.endswith((".mp4", ".mov", ".webm"))
                            or att_filename.lower().endswith((".mp4", ".mov", ".webm"))
                            or "youtube.com" in lower_href
                            or "youtu.be" in lower_href
                        ):
                            video_obj = AttachmentBlockDict({
                                "id": el_id,
                                "type": "video",
                                "video": {
                                    "type": resolved_type,
                                    "caption": caption_rich,
                                    "external": None if resolved_path else fallback_external,
                                    "file": {"url": att_filename} if (resolved_path or is_attachment_uri) else None,
                                },
                                "_attachment_filename": att_filename,
                            })
                            if resolved_path:
                                video_obj["_attachment_zip_path"] = resolved_zip or self.zip_path
                                video_obj["_attachment_zip_entry"] = resolved_path
                                self._record_attachment_loaded(f"Resolved inline video attachment in ZIP: {resolved_path}")
                            elif not is_external:
                                logger.debug(f"Video attachment not found in ZIP: href='{clean_href}', filename='{att_filename}'")
                                _mark_missing_zip_attachment(video_obj, clean_href, display_name or att_filename)
                            blocks.append(video_obj)
                        elif media_tag_present and not resolved_path and not is_attachment_uri:
                            if is_external and not is_broken_or_placeholder_url(clean_href) and classify_external_app_url(clean_href) is None:
                                embed_obj: Dict[str, Any] = {
                                    "id": el_id,
                                    "type": "embed",
                                    "embed": {"url": clean_href, "caption": caption_rich},
                                    "_iframe_embed": True,
                                }
                                if display_name:
                                    embed_obj["_display_name"] = display_name
                                blocks.append(embed_obj)
                            else:
                                parsed_host = (urllib.parse.urlparse(clean_href).hostname or "") if is_external else ""
                                blocks.append(
                                    build_unsupported_external_embed_block(
                                        block_id=el_id,
                                        block_type="embed",
                                        service_name=parsed_host or "外部埋め込み (iframe)",
                                        url=clean_href if is_external else "",
                                        raw_label=raw_label,
                                        reason="unsupported_iframe_embed",
                                        caption=caption_rich,
                                    )
                                )
                        elif is_external and not is_explicit_file_el and is_external_embed_webpage_url(clean_href):
                            embed_obj = {
                                "id": el_id,
                                "type": "embed",
                                "embed": {"url": clean_href, "caption": caption_rich},
                                "_iframe_embed": True,
                            }
                            if display_name:
                                embed_obj["_display_name"] = display_name
                            blocks.append(embed_obj)
                        else:
                            file_obj = AttachmentBlockDict({
                                "id": el_id,
                                "type": "file",
                                "file": {
                                    "type": resolved_type,
                                    "caption": caption_rich,
                                    "external": None if resolved_path else fallback_external,
                                    "file": {"url": att_filename} if (resolved_path or is_attachment_uri) else None,
                                },
                                "_attachment_filename": att_filename,
                            })
                            if display_name:
                                file_obj["_display_name"] = display_name
                            if resolved_path:
                                file_obj["_attachment_zip_path"] = resolved_zip or self.zip_path
                                file_obj["_attachment_zip_entry"] = resolved_path
                                self._record_attachment_loaded(f"Resolved inline file attachment in ZIP: {resolved_path}")
                            elif not is_external:
                                logger.debug(f"File attachment not found in ZIP: href='{clean_href}', filename='{att_filename}'")
                                _mark_missing_zip_attachment(file_obj, clean_href, display_name or att_filename)
                            blocks.append(file_obj)

            # 15. 単独のimgタグ
            elif tag == "img":
                src = el.get("src")
                if src:
                    data_uri_info = self._parse_data_uri(src)
                    if data_uri_info:
                        data_bytes, filename, mime = data_uri_info
                        block_obj = AttachmentBlockDict({
                            "id": el_id,
                            "type": "image",
                            "image": {
                                "type": "file",
                                "caption": [],
                                "external": None,
                                "file": {"url": filename},
                            },
                            "_attachment_filename": filename,
                            "_attachment_bytes": data_bytes,
                        })
                        self._record_attachment_loaded(f"Loaded inline base64/data URI image: {filename} ({len(data_bytes)} bytes)")
                        blocks.append(block_obj)
                    else:
                        is_external = src.startswith(("http://", "https://"))
                        img_filename = os.path.basename(urllib.parse.unquote(src))
                        resolved_zip, resolved_path = (None, None)
                        if not is_external:
                            resolved_zip, resolved_path = self._resolve_zip_attachment_location(zf, current_dir, src)
                        block_obj = AttachmentBlockDict({
                            "id": el_id,
                            "type": "image",
                            "image": {
                                "type": "external" if is_external else "file",
                                "caption": [],
                                "external": {"url": src} if is_external else None,
                                "file": {"url": src} if (resolved_path or not is_external) else None,
                            },
                            "_attachment_filename": img_filename,
                        })
                        if resolved_path:
                            block_obj["_attachment_zip_path"] = resolved_zip or self.zip_path
                            block_obj["_attachment_zip_entry"] = resolved_path
                            self._record_attachment_loaded(f"Resolved inline image attachment in ZIP: {resolved_path}")
                        elif not is_external:
                            logger.debug(f"Image attachment not found in ZIP: src='{src}'")
                            _mark_missing_zip_attachment(block_obj, src, img_filename)
                        blocks.append(block_obj)

            # 16. 同期ブロック（内容欠落・外部参照のみの未収録検知）およびネストされたラッパー
            elif (ext_sync_block := self._detect_external_synced_block(el, el_id)) is not None:
                blocks.append(ext_sync_block)

            elif (
                any(self._is_block_tag(sub) for sub in el.children if isinstance(sub, Tag))
                or (
                    tag in ("div", "section")
                    and "column-list" not in classes
                    and "column" not in classes
                    and any(
                        self._is_block_tag(sub) or sub.name.lower() == "p"
                        for sub in el.find_all()
                        if isinstance(sub, Tag)
                    )
                )
            ):
                is_synced_wrapper_el = (
                    tag in ("div", "section")
                    and not any(c in self._STRUCTURAL_DIV_CLASSES for c in classes)
                    and (el.get("dir") == "auto" or self._has_synced_marker(el))
                )
                sub_blocks = self._parse_elements_to_blocks(
                    el,
                    zf,
                    current_dir,
                    db_csv_map=db_csv_map,
                    in_synced_wrapper=(in_synced_wrapper or is_synced_wrapper_el),
                )
                parent_el_id = el.get("id")
                if parent_el_id:
                    for sb in sub_blocks:
                        if (
                            isinstance(sb, dict)
                            and sb.get("type") == "child_database"
                            and str(sb.get("id") or "").startswith("b_")
                        ):
                            sb["id"] = parent_el_id
                            if str(sb.get("database_id") or "").startswith("b_"):
                                sb["database_id"] = parent_el_id
                            for ds in sb.get("data_sources") or []:
                                if isinstance(ds, dict) and str(ds.get("id") or "").startswith("b_"):
                                    ds["id"] = parent_el_id
                blocks.extend(sub_blocks)

            # 17. その他・未知のNotion固有要素 (例: breadcrumb 等)
            else:
                # テキストが存在していれば段落として拾う
                el_text = el.text.strip()
                if el_text:
                    blocks.append({
                        "id": el_id,
                        "type": "paragraph",
                        "paragraph": {"rich_text": self._parse_inline_rich_text(el)},
                    })

        if in_synced_wrapper:
            _tag_synced_blocks(blocks)
        return blocks

    _STRUCTURAL_DIV_CLASSES = frozenset({
        "page-body", "column-list", "column_list", "column", "indented",
        "collection-content", "collection-content-wrapper", "icon",
        "checkbox", "user", "properties", "table-of-contents",
        "table_of_contents", "link-to-page", "source", "file", "pdf",
        "bookmark", "image", "callout",
    })
    _SYNCED_MARKER_CLASSES = frozenset({"synced-block", "synced_block", "notion-synced-block"})
    _SYNC_CONTENT_TAGS = (
        "img", "video", "audio", "iframe", "svg", "hr", "table", "figure",
        "aside", "pre", "ul", "ol", "details", "blockquote", "h1", "h2",
        "h3", "p", "nav", "a", "input", "canvas",
    )
    _SYNC_BLOCK_CONTENT_TAGS = (
        "img", "video", "audio", "iframe", "svg", "hr", "table", "figure",
        "aside", "pre", "ul", "ol", "details", "blockquote", "h1", "h2",
        "h3", "nav", "input", "canvas",
    )

    @classmethod
    def _has_synced_marker(cls, node: Tag) -> bool:
        raw_cls = node.get("class") or []
        cls_list = [raw_cls] if isinstance(raw_cls, str) else raw_cls
        if any(c in cls._SYNCED_MARKER_CLASSES for c in cls_list):
            return True
        if node.has_attr("data-notion-synced-block") or node.has_attr("data-synced-from"):
            return True
        return node.get("data-block-type") == "synced_block"

    @staticmethod
    def _extract_sync_ref_from_attrs(el: Tag) -> Optional[str]:
        candidates = [el] + [d for d in el.find_all(["div", "section"]) if isinstance(d, Tag)]
        for node in candidates:
            ref = node.get("data-synced-from")
            if isinstance(ref, str) and ref.strip():
                return ref.strip()
            attr_val = node.get("data-notion-synced-block")
            if isinstance(attr_val, str) and attr_val.strip() and attr_val.strip().lower() not in ("true", "false", "1", "0"):
                return attr_val.strip()
        return None

    def _detect_external_synced_block(self, el: Tag, default_id: str) -> Optional[Dict[str, Any]]:
        """HTMLエクスポート内で本文が欠落または外部参照のみの同期ブロックを検出する。
        正常に本文が展開済みの同期ブロック（コールアウトや段落等を内包）は None を返し誤検知しない。
        """
        if not isinstance(el, Tag) or not el.name or el.name.lower() not in ("div", "section"):
            return None

        raw_cls = el.get("class") or []
        classes = [raw_cls] if isinstance(raw_cls, str) else raw_cls
        if any(c in self._STRUCTURAL_DIV_CLASSES for c in classes):
            return None

        has_marker = self._has_synced_marker(el) or any(
            self._has_synced_marker(d) for d in el.find_all(["div", "section"]) if isinstance(d, Tag)
        )
        sync_ref_attr = self._extract_sync_ref_from_attrs(el)
        is_empty = not el.get_text(strip=True) and el.find(self._SYNC_CONTENT_TAGS) is None

        detected = False
        sync_ref = sync_ref_attr
        reason = "missing_content"

        if is_empty:
            has_uuid_id = bool(el.get("id") and UUID_PATTERN.search(str(el.get("id"))))
            is_notion_wrapper = (
                has_marker
                or (el.get("dir") == "auto" and not has_uuid_id)
            )
            if is_notion_wrapper:
                detected = True
                reason = "external_reference_only" if sync_ref else "missing_content"
        elif has_marker and el.find(self._SYNC_BLOCK_CONTENT_TAGS) is None:
            links = el.find_all("a")
            if links:
                link_text = "".join(a.get_text(strip=True) for a in links)
                if el.get_text(strip=True) == link_text:
                    href = links[0].get("href") or ""
                    if sync_ref_attr or "notion.so" in href or "notion.site" in href or links[0].get("data-notion-page-id"):
                        detected = True
                        reason = "external_reference_only"
                        if not sync_ref:
                            sync_ref = links[0].get("data-notion-page-id") or href or None

        if not detected:
            return None

        block_id = el.get("id")
        if not block_id:
            for d in el.find_all(["div", "section"]):
                if isinstance(d, Tag) and d.get("id"):
                    block_id = d.get("id")
                    break
        block_id = block_id or default_id

        warn_msg = (
            "外部同期ブロックの本文がHTMLエクスポートに含まれていません"
            + (f" (同期元: {sync_ref})" if sync_ref else " (同期元がエクスポート対象外または未展開)")
        )
        return {
            "id": block_id,
            "type": "synced_block",
            "synced_block": {
                "synced_from": {"type": "block_id", "block_id": sync_ref} if sync_ref else None,
            },
            "children_blocks": [],
            "_is_external_synced_block": True,
            "_external_synced_reason": reason,
            "_external_synced_warning": warn_msg,
        }

    def _is_block_tag(self, node: Tag) -> bool:
        """与えられたHTML要素がブロック要素（リスト・コールアウト・画像・テーブル・コード等）であるかを判定する。"""
        if not isinstance(node, Tag) or not node.name:
            return False
        t_name = node.name.lower()
        t_classes = node.get("class") or []
        if isinstance(t_classes, str):
            t_classes = [t_classes]
        if t_name in ("ul", "ol", "aside", "figure", "blockquote", "pre", "table", "details", "hr", "h1", "h2", "h3", "nav", "iframe", "embed", "object"):
            return True
        if any(
            c in t_classes
            for c in (
                "indented",
                "callout",
                "column-list",
                "column_list",
                "collection-content",
                "collection-content-wrapper",
                "link-to-page",
                "image",
                "table-of-contents",
                "table_of_contents",
                "file",
                "source",
                "pdf",
            )
        ):
            return True
        if t_name == "img" and "icon" not in t_classes and "page-header-icon" not in t_classes and "property-icon" not in t_classes:
            return True
        return False

    def _extract_code_block_element(
        self, el: Tag, el_id: str, classes: List[str]
    ) -> Optional[Dict[str, Any]]:
        """素の <pre> またはキャプション付き <figure><pre class="code">...</pre><figcaption>...</figcaption></figure> から
        type="code" ブロックを抽出する。該当しない要素の場合は None を返す。"""
        tag = (el.name or "").lower()
        pre_el: Optional[Tag] = None
        code_el: Optional[Tag] = None
        figcaption: Optional[Tag] = None

        if tag == "pre" and ("code" in classes or el.find("code") is not None):
            pre_el = el
            code_el = el.find("code") or el
        elif tag == "figure" and "equation" not in classes and not el.get("data-notion-equation"):
            cand_pre = el.find("pre")
            if cand_pre is not None:
                pre_cls = cand_pre.get("class") or []
                if isinstance(pre_cls, str):
                    pre_cls = [pre_cls]
                if "code" in pre_cls or cand_pre.find("code") is not None or "code" in classes:
                    pre_el = cand_pre
                    code_el = cand_pre.find("code") or cand_pre
            elif "code" in classes:
                cand_code = el.find("code")
                if cand_code is not None:
                    code_el = cand_code
            if code_el is not None:
                figcaption = el.find("figcaption")

        if code_el is None:
            return None

        lang = (
            code_el.get("data-notion-code-syntax")
            or (pre_el.get("data-notion-code-syntax") if pre_el is not None else None)
            or el.get("data-notion-code-syntax")
        )
        if not lang:
            cls_sources = [code_el.get("class") or []]
            if pre_el is not None and pre_el is not code_el:
                cls_sources.append(pre_el.get("class") or [])
            cls_sources.append(classes)
            for cls_list in cls_sources:
                if isinstance(cls_list, str):
                    cls_list = [cls_list]
                for c in cls_list:
                    if str(c).startswith("language-"):
                        lang = str(c)[len("language-"):]
                        break
                if lang:
                    break
        lang = lang or "plain text"

        if pre_el is not None and code_el is pre_el and code_el.find(["script", "style"]) is not None:
            import copy
            code_clone = copy.copy(code_el)
            for bad in code_clone.find_all(["script", "style"]):
                bad.decompose()
            code_text = code_clone.get_text()
        else:
            code_text = code_el.get_text()

        # Mermaid構文の自動検知 (Task B.8)
        if lang.lower() in ("plain text", "text", ""):
            from src.converter import NotionToConfluenceConverter
            is_mermaid, _ = NotionToConfluenceConverter.is_mermaid_code(lang, code_text)
            if is_mermaid:
                lang = "mermaid"

        code_payload: Dict[str, Any] = {
            "rich_text": [{"type": "text", "text": {"content": code_text}, "plain_text": code_text}],
            "language": lang,
        }
        if figcaption is not None:
            caption_rich = [
                rt for rt in self._parse_inline_rich_text(figcaption, ignore_block_color=True)
                if rt.get("plain_text")
            ]
            if caption_rich:
                code_payload["caption"] = caption_rich

        resolved_id = el_id or (pre_el.get("id") if pre_el is not None else "") or el_id
        return {
            "id": resolved_id,
            "type": "code",
            "code": code_payload,
        }

    def _extract_list_item_content(
        self,
        li: Tag,
        zf: zipfile.ZipFile,
        current_dir: str,
        db_csv_map: Optional[Dict[str, str]] = None,
        skip_classes: Optional[List[str]] = None,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """<li> 要素から、自身のインライン rich_text と配下のネストされた子ブロック群 (children_blocks) を分離して抽出する。
        コールアウト (<aside>) やネストされたリスト (<ul>/<ol>)、画像 (<figure>) 等が .indented 内にある場合も、
        <li> 直下に配置されている場合も、本文テキストに混入させず正確に子ブロックとして抽出する。
        """
        import copy
        skip_cls = list(skip_classes or ["indented"])
        inline_container = Tag(name="span")
        block_container = Tag(name="div")
        first_p_consumed = False

        for child in li.children:
            if isinstance(child, NavigableString):
                inline_container.append(copy.copy(child))
            elif isinstance(child, Tag):
                c_name = child.name.lower()
                c_classes = child.get("class") or []
                if isinstance(c_classes, str):
                    c_classes = [c_classes]

                if "indented" in c_classes:
                    for sub in child.children:
                        if isinstance(sub, Tag):
                            block_container.append(copy.copy(sub))
                elif self._is_block_tag(child):
                    block_container.append(copy.copy(child))
                elif c_name == "p":
                    # 最初の <p> かつ既存のインラインテキストが空の場合はリスト項目自身のテキストとして採用
                    has_nested_block = any(self._is_block_tag(sub) for sub in child.children if isinstance(sub, Tag))
                    if not first_p_consumed and not inline_container.get_text(strip=True) and not has_nested_block:
                        first_p_consumed = True
                        for sub in child.children:
                            inline_container.append(copy.copy(sub))
                    else:
                        block_container.append(copy.copy(child))
                elif c_name in ("span", "div") and any(self._is_block_tag(sub) for sub in child.children if isinstance(sub, Tag)):
                    for sub in child.children:
                        if isinstance(sub, NavigableString):
                            inline_container.append(copy.copy(sub))
                        elif isinstance(sub, Tag):
                            sub_cls = sub.get("class") or []
                            if isinstance(sub_cls, str):
                                sub_cls = [sub_cls]
                            if "indented" in sub_cls:
                                for s2 in sub.children:
                                    if isinstance(s2, Tag):
                                        block_container.append(copy.copy(s2))
                            elif self._is_block_tag(sub) or sub.name.lower() == "p":
                                block_container.append(copy.copy(sub))
                            else:
                                inline_container.append(copy.copy(sub))
                else:
                    inline_container.append(copy.copy(child))

        rich_texts = self._parse_inline_rich_text(inline_container, skip_classes=skip_cls, ignore_block_color=True)
        # 先頭・末尾の改行や空白のみのノードを整理
        if rich_texts:
            rich_texts[0]["plain_text"] = rich_texts[0]["plain_text"].lstrip("\n\r ")
            if "text" in rich_texts[0] and isinstance(rich_texts[0]["text"], dict):
                rich_texts[0]["text"]["content"] = rich_texts[0]["text"].get("content", "").lstrip("\n\r ")
            rich_texts[-1]["plain_text"] = rich_texts[-1]["plain_text"].rstrip("\n\r ")
            if "text" in rich_texts[-1] and isinstance(rich_texts[-1]["text"], dict):
                rich_texts[-1]["text"]["content"] = rich_texts[-1]["text"].get("content", "").rstrip("\n\r ")
            rich_texts = [rt for rt in rich_texts if rt.get("plain_text")]

        child_blocks = self._parse_elements_to_blocks(block_container, zf, current_dir, db_csv_map=db_csv_map)
        return rich_texts, child_blocks

    def _extract_callout_content(
        self,
        el: Tag,
        zf: zipfile.ZipFile,
        current_dir: str,
        db_csv_map: Optional[Dict[str, str]] = None,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """コールアウト (<aside class="callout">) から、メインテキスト (rich_text) と
        内部にネストされた子ブロック (埋め込み画像 <figure class="image">、追加段落 <p>、リスト等) を分離抽出する。
        """
        import copy
        # NotionのHTMLエクスポートでは <aside><div style="font-size:1.5em">(icon)</div><div style="width:100%">(content)</div></aside>
        # の構造になっていることが多い。アイコン用div以外のコンテンツコンテナを特定する。
        direct_divs = [d for d in el.find_all("div", recursive=False)]
        content_root: Tag = el
        if len(direct_divs) >= 2:
            first_div = direct_divs[0]
            if first_div.find(class_="icon") or "1.5em" in (first_div.get("style") or ""):
                if len(direct_divs) == 2 and not any(
                    isinstance(c, Tag) and c not in direct_divs for c in el.children
                ):
                    content_root = direct_divs[1]

        inline_container = Tag(name="span")
        block_container = Tag(name="div")
        first_p_consumed = False

        def _process_nodes(nodes):
            nonlocal first_p_consumed
            for child in nodes:
                if isinstance(child, NavigableString):
                    if not first_p_consumed and not block_container.contents:
                        inline_container.append(copy.copy(child))
                    elif str(child).strip():
                        p_tag = Tag(name="p")
                        p_tag.append(copy.copy(child))
                        block_container.append(p_tag)
                elif isinstance(child, Tag):
                    c_name = child.name.lower()
                    c_classes = child.get("class") or []
                    if isinstance(c_classes, str):
                        c_classes = [c_classes]

                    # アイコン要素はスキップ
                    if "icon" in c_classes or (
                        c_name == "div"
                        and (child.find(class_="icon") or "1.5em" in (child.get("style") or ""))
                        and not child.get_text(strip=True)
                    ):
                        continue

                    if "indented" in c_classes:
                        for sub in child.children:
                            if isinstance(sub, Tag):
                                block_container.append(copy.copy(sub))
                    elif c_name == "p":
                        has_nested_block = any(self._is_block_tag(sub) for sub in child.children if isinstance(sub, Tag))
                        if not first_p_consumed and not inline_container.get_text(strip=True) and not block_container.contents and not has_nested_block:
                            first_p_consumed = True
                            for sub in child.children:
                                inline_container.append(copy.copy(sub))
                        elif has_nested_block:
                            _process_nodes(list(child.children))
                        else:
                            block_container.append(copy.copy(child))
                    elif self._is_block_tag(child):
                        block_container.append(copy.copy(child))
                    elif c_name == "div":
                        if self._detect_external_synced_block(child, child.get("id") or "callout_sync") is not None:
                            block_container.append(copy.copy(child))
                        else:
                            _process_nodes(list(child.children))
                    else:
                        if not first_p_consumed and not block_container.contents:
                            inline_container.append(copy.copy(child))
                        else:
                            block_container.append(copy.copy(child))

        _process_nodes(list(content_root.children))

        rich_texts = self._parse_inline_rich_text(inline_container, skip_classes=["icon"], ignore_block_color=True)
        if rich_texts:
            rich_texts[0]["plain_text"] = rich_texts[0]["plain_text"].lstrip("\n\r ")
            if "text" in rich_texts[0] and isinstance(rich_texts[0]["text"], dict):
                rich_texts[0]["text"]["content"] = rich_texts[0]["text"].get("content", "").lstrip("\n\r ")
            rich_texts[-1]["plain_text"] = rich_texts[-1]["plain_text"].rstrip("\n\r ")
            if "text" in rich_texts[-1] and isinstance(rich_texts[-1]["text"], dict):
                rich_texts[-1]["text"]["content"] = rich_texts[-1]["text"].get("content", "").rstrip("\n\r ")
            rich_texts = [rt for rt in rich_texts if rt.get("plain_text")]

        child_blocks = self._parse_elements_to_blocks(block_container, zf, current_dir, db_csv_map=db_csv_map)
        return rich_texts, child_blocks

    def _parse_inline_rich_text(
        self,
        node: Tag,
        skip_classes: Optional[List[str]] = None,
        ignore_block_color: bool = False,
    ) -> List[Dict[str, Any]]:
        """HTMLタグ配下のインラインテキスト（太字・斜体・コード・リンク・文字色・背景色等）をNotion rich_text形式にパースする。"""
        skip_classes = list(skip_classes or [])
        skip_classes.extend(["icon", "page-header-icon", "property-icon"])
        rich_texts = []

        def _extract_highlight_color(tag_el: Tag, is_root: bool = False) -> Optional[str]:
            hl = None if (is_root and ignore_block_color) else tag_el.get("data-notion-highlight")
            if not hl:
                t_cls = tag_el.get("class") or []
                if isinstance(t_cls, str):
                    t_cls = [t_cls]
                for cls_item in t_cls:
                    if cls_item.startswith("highlight-"):
                        hl = cls_item[len("highlight-"):]
                        break
                    elif not (is_root and ignore_block_color) and cls_item.startswith("block-color-"):
                        hl = cls_item[len("block-color-"):]
                        break
            if hl:
                # Notion HTMLエクスポートでは green が teal / teal_background として出力されるため正規化
                if hl == "teal":
                    return "green"
                elif hl == "teal_background":
                    return "green_background"
                return hl
            return None

        def walk(el: Any, marks: Dict[str, Any]):
            for child in el.children:
                if isinstance(child, NavigableString):
                    text = str(child)
                    if not text:
                        continue
                    if ATTACHMENT_REF_PATTERN.match(text.strip()):
                        text = normalize_attachment_display_name(text)
                    item_dict = {
                        "type": "text",
                        "text": {"content": text, "link": {"url": marks.get("link")} if marks.get("link") else None},
                        "plain_text": text,
                        "annotations": {
                            "bold": marks.get("bold", False),
                            "italic": marks.get("italic", False),
                            "strikethrough": marks.get("strikethrough", False),
                            "underline": marks.get("underline", False),
                            "code": marks.get("code", False),
                            "color": marks.get("color", "default"),
                        },
                    }
                    if marks.get("page_id"):
                        item_dict["page_id"] = marks["page_id"]
                    rich_texts.append(item_dict)
                elif isinstance(child, Tag):
                    child_classes = child.get("class", [])
                    if any(sc in child_classes for sc in skip_classes):
                        continue
                    if self._is_block_tag(child):
                        continue

                    new_marks = dict(marks)
                    c_tag = child.name.lower()
                    child_classes_list = [child_classes] if isinstance(child_classes, str) else list(child_classes)
                    if (
                        "user" in child_classes_list
                        or child.get("data-notion-user-id")
                        or child.get("data-user-id")
                    ):
                        # 本文中のユーザーメンション (<span class="user">@Name</span> 等)
                        b_tag = child.find("b")
                        if b_tag:
                            raw_uname = b_tag.get_text(strip=True)
                        else:
                            # <time> 等の補助子タグを除外したテキストを取得
                            raw_uname = "".join(
                                str(t) for t in child.strings
                                if not (t.parent and isinstance(t.parent, Tag) and t.parent.name.lower() == "time")
                            ).strip()
                        u_name = raw_uname.lstrip("@").strip()
                        u_id = child.get("data-notion-user-id") or child.get("data-user-id") or ""
                        u_email = child.get("data-email") or ""
                        if not u_email and isinstance(new_marks.get("link"), str) and new_marks["link"].startswith("mailto:"):
                            u_email = new_marks["link"][len("mailto:"):].strip()
                        user_payload: Dict[str, Any] = {"name": u_name}
                        if u_id:
                            user_payload["id"] = normalize_id(u_id)
                        if u_email:
                            user_payload["person"] = {"email": u_email}
                        rich_texts.append({
                            "type": "mention",
                            "plain_text": f"@{u_name}" if u_name else "@User",
                            "mention": {
                                "type": "user",
                                "user": user_payload,
                            },
                            "annotations": {
                                "bold": new_marks.get("bold", False),
                                "italic": new_marks.get("italic", False),
                                "strikethrough": new_marks.get("strikethrough", False),
                                "underline": new_marks.get("underline", False),
                                "code": new_marks.get("code", False),
                                "color": new_marks.get("color", "default"),
                            },
                        })
                        continue

                    if c_tag in ("b", "strong"):
                        new_marks["bold"] = True
                    elif c_tag in ("i", "em"):
                        new_marks["italic"] = True
                    elif c_tag in ("s", "del", "strike"):
                        new_marks["strikethrough"] = True
                    elif c_tag == "u":
                        new_marks["underline"] = True
                    elif c_tag == "code":
                        new_marks["code"] = True
                    elif c_tag == "a":
                        href_val = child.get("href") or ""
                        unquoted_a_href = urllib.parse.unquote(href_val).strip()
                        if ATTACHMENT_REF_PATTERN.match(unquoted_a_href):
                            new_marks["link"] = None
                        else:
                            new_marks["link"] = href_val or None
                        if child.get("data-notion-page-id"):
                            new_marks["page_id"] = normalize_id(child["data-notion-page-id"])
                        elif href_val and not ATTACHMENT_REF_PATTERN.match(unquoted_a_href):
                            if is_notion_page_link_target(unquoted_a_href):
                                href_base = href_val.split("#", 1)[0]
                                h_uids = extract_uuids(href_base) or extract_uuids(href_val)
                                if h_uids:
                                    new_marks["page_id"] = normalize_id(h_uids[-1])

                    hl_color = _extract_highlight_color(child)
                    if hl_color and (hl_color != "default" or "color" not in new_marks):
                        new_marks["color"] = hl_color
                    style_val = (child.get("style") or "").lower().replace(" ", "")
                    if "border-bottom:" in style_val or "text-decoration:underline" in style_val:
                        new_marks["underline"] = True

                    walk(child, new_marks)

        root_hl = _extract_highlight_color(node, is_root=True)
        initial_marks: Dict[str, Any] = {}
        if root_hl and root_hl != "default":
            initial_marks["color"] = root_hl
        walk(node, initial_marks)
        return rich_texts


class MultiZipExtractor:
    """複数のNotion HTML/CSVエクスポートZIPファイルを並行解析し、統合PageNodeツリーを構築するクラス。"""

    def __init__(
        self,
        zip_paths: List[str],
        root_title: str = "【統合移行】マルチブロック移行ルート",
        max_workers: Optional[int] = None,
    ):
        if not zip_paths:
            raise FileNotFoundError("有効なZIPファイルが1つも指定されていません。")
        if max_workers is not None and max_workers < 1:
            raise ValueError(f"max_workers must be >= 1, got {max_workers}")
        validated_paths: List[str] = []
        for p in zip_paths:
            if not os.path.exists(p):
                raise FileNotFoundError(f"指定されたZIPファイルが見つかりません: {p}")
            if not os.path.isfile(p):
                raise IsADirectoryError(f"指定されたZIPパスはファイルではありません: {p}")
            _get_cached_thread_zipfile(p)
            validated_paths.append(p)
        self.zip_paths = expand_bundle_zips(validated_paths)
        self.root_title = root_title
        self.max_workers = max_workers

    def extract_tree(self) -> PageNode:
        """全ZIPファイルを並行パースし、相互依存関係を内包する単一の統合PageNodeツリーを返す。"""
        if len(self.zip_paths) == 1:
            logger.info("単一ZIPファイルが指定されたため、通常のHtmlZipExtractorを実行します。")
            return HtmlZipExtractor(self.zip_paths[0], max_workers=self.max_workers).extract_tree()

        logger.info(f"🚀 複数エクスポートZIPの並行抽出開始: {len(self.zip_paths)} ファイル")

        # 1. 全ZIPを事前スキャンし、グローバルなDB CSVマップおよび添付ファイルインデックスを構築
        global_db_csv_map: Dict[str, str] = {}
        global_db_csv_zip_map: Dict[str, str] = {}
        g_name_map: Dict[str, Tuple[str, str]] = {}
        g_nfc_name_map: Dict[str, Tuple[str, str]] = {}
        g_basename_map: Dict[str, Tuple[str, str]] = {}
        g_nfc_basename_map: Dict[str, List[Tuple[str, str]]] = {}
        raw_html_tasks: List[Tuple[str, str]] = []
        has_any_uuid_html = False
        for z_path in self.zip_paths:
            abs_z_path = os.path.abspath(z_path)
            try:
                zf, _ = _get_cached_thread_zipfile(abs_z_path)
                if True:
                    for f in zf.namelist():
                        if not f.endswith("/"):
                            # ページ本体HTML (.html + 32桁UUID) は添付ファイル探索対象外としてインデックスメモリを節約
                            is_notion_page_html = is_notion_page_html_filename(f)
                            if not is_notion_page_html:
                                norm_f = f.replace("\\", "/")
                                nfc_norm_f = unicodedata.normalize("NFC", norm_f)
                                bname = os.path.basename(norm_f)
                                nfc_bname = unicodedata.normalize("NFC", bname)
                                g_name_map.setdefault(norm_f, (abs_z_path, f))
                                g_nfc_name_map.setdefault(nfc_norm_f, (abs_z_path, f))
                                g_basename_map.setdefault(bname, (abs_z_path, f))
                                g_nfc_basename_map.setdefault(nfc_bname, []).append((abs_z_path, f))
                            else:
                                has_any_uuid_html = True
                        if f.lower().endswith(".html"):
                            raw_html_tasks.append((abs_z_path, f))
                        if f.endswith(".csv"):
                            global_db_csv_zip_map.setdefault(f, abs_z_path)
                            db_id_match = UUID_PATTERN.findall(f)
                            if db_id_match:
                                db_id = normalize_id(db_id_match[-1])
                                if db_id not in global_db_csv_map or not f.endswith("_all.csv"):
                                    global_db_csv_map[db_id] = f
                            if os.path.splitext(f)[0] not in global_db_csv_map or not f.endswith("_all.csv"):
                                global_db_csv_map[os.path.splitext(f)[0]] = f
            except Exception as e:
                logger.error(f"ZIP事前スキャンエラー ({z_path}): {e}")
                raise

        all_html_tasks = (
            [(zp, hf) for zp, hf in raw_html_tasks if is_notion_page_html_filename(hf)]
            if has_any_uuid_html
            else raw_html_tasks
        )
        global_attachment_index = {
            "name_map": g_name_map,
            "nfc_name_map": g_nfc_name_map,
            "basename_map": g_basename_map,
            "nfc_basename_map": g_nfc_basename_map,
        }
        logger.info(
            f"事前スキャン完了: HTML {len(all_html_tasks)} 件 / グローバルDB定義 {len(global_db_csv_map)} 件 / "
            f"添付候補インデックス {len(g_name_map)} 件"
        )

        # 1.5. 全HTMLファイルをマルチコアで事前並列パース（一定規模以上）
        try:
            mp_min_files = int((os.environ.get("NOTION_MIG_ZIP_MP_MIN_FILES") or "80").strip())
        except ValueError:
            mp_min_files = 80
        preparsed_by_zip: Dict[str, Dict[str, Dict[str, Any]]] = {}
        if len(all_html_tasks) >= mp_min_files and _resolve_zip_parse_workers(len(all_html_tasks), self.max_workers) >= 2:
            preparsed_by_zip = _preparse_htmls_multiprocess(
                all_html_tasks,
                base_global_db_csv_map=global_db_csv_map,
                global_db_csv_zip_map=global_db_csv_zip_map,
                global_attachment_index=global_attachment_index,
                mark_unresolved=False,
                max_workers=self.max_workers,
            )

        # 2. 各ZIPを並行してアンパック＆PageNode構築
        total_zips = len(self.zip_paths)
        logger.info(f"🌳 ZIPツリー構築・DB行結合開始 ({total_zips} ZIP)...")
        submitted_preparsed = {
            zp: preparsed_by_zip.pop(os.path.abspath(zp), None)
            for zp in self.zip_paths
        }
        del preparsed_by_zip

        def _parse_single_zip(z_path: str) -> List[PageNode]:
            extractor = HtmlZipExtractor(
                z_path,
                global_db_csv_map=global_db_csv_map,
                mark_unresolved=False,
                global_db_csv_zip_map=global_db_csv_zip_map,
                global_attachment_index=global_attachment_index,
                _preparsed_html_map=submitted_preparsed.pop(z_path, {}),
                max_workers=self.max_workers,
                global_has_uuid_page_htmls=has_any_uuid_html,
            )
            setattr(extractor, "_skip_bundle_check", True)
            return extractor.extract_root_nodes(include_deeper_unparented=True)

        block_nodes: List[PageNode] = []
        with ThreadPoolExecutor(max_workers=min(4, total_zips)) as executor:
            future_to_zip = {
                executor.submit(_parse_single_zip, zp): zp
                for zp in self.zip_paths
            }
            done_cnt = 0
            for fut in as_completed(future_to_zip):
                zp = future_to_zip[fut]
                zip_roots = fut.result()
                block_nodes.extend(zip_roots)
                done_cnt += 1
                if len(zip_roots) <= 5:
                    titles_disp = ", ".join(f"[{rn.title}]" for rn in zip_roots)
                else:
                    head_disp = ", ".join(f"[{rn.title}]" for rn in zip_roots[:5])
                    titles_disp = f"{head_disp}, ... (計 {len(zip_roots)} 件)"
                logger.info(
                    f"  [{done_cnt}/{total_zips}] ZIP抽出完了: {os.path.basename(zp)} -> {titles_disp}"
                )

        logger.info(f"🔗 分割ZIPルート統合開始 (抽出ルート候補: {len(block_nodes)} 件)...")
        merge_t0 = time.monotonic()
        block_nodes = self._merge_split_zip_roots(block_nodes)
        logger.info(
            f"✅ 分割ZIPルート統合完了 (最終ルート数: {len(block_nodes)} 件, 所要={time.monotonic() - merge_t0:.1f}s)"
        )

        # ブロックノードをタイトル順にソート（Block A, Block B...）
        block_nodes.sort(key=lambda n: n.title)

        logger.info(f"全 {len(block_nodes)} ブロックの並行抽出が完了しました:")
        max_show_blocks = 10
        for idx, bn in enumerate(block_nodes[:max_show_blocks], 1):
            logger.info(f"  [{idx}] {bn.title} (ID: {bn.id}, 子要素数: {len(bn.children)})")
        if len(block_nodes) > max_show_blocks:
            logger.info(f"  ... 他 {len(block_nodes) - max_show_blocks} 件")

        if len(block_nodes) == 1:
            single_root = block_nodes[0]
            mark_unresolved_external_references(single_root)
            return single_root

        # 3. 仮想統合ルートPageNodeを構築
        summary_blocks = [
            {
                "id": "root_callout",
                "type": "callout",
                "callout": {
                    "icon": {"type": "emoji", "emoji": "🌐"},
                    "rich_text": [
                        {
                            "type": "text",
                            "text": {
                                "content": f"このページツリーは、分割エクスポートされた複数のZIPファイル（{len(self.zip_paths)}ブロック・計100ページ規模）から統合移行されたルートページです。"
                            },
                        }
                    ],
                },
            },
            {
                "id": "root_h2",
                "type": "heading_2",
                "heading_2": {
                    "rich_text": [{"type": "text", "text": {"content": "移行ブロック一覧"}}],
                    "is_toggleable": False,
                },
            },
        ]

        for bn in block_nodes:
            summary_blocks.append({
                "id": bn.id,
                "type": "child_page",
                "child_page": {"title": bn.title},
            })

        combined_root = PageNode(
            id="multi_block_root_page",
            title=self.root_title,
            node_type="page",
            icon="🌐",
            properties={},
            blocks=summary_blocks,
            children=block_nodes,
        )
        setattr(combined_root, "_is_virtual_container", True)
        mark_unresolved_external_references(combined_root)

        return combined_root

    @staticmethod
    def _merge_page_nodes(
        primary: PageNode,
        extra: PageNode,
        redirect_map: Optional[Dict[int, Tuple[PageNode, PageNode]]] = None,
        mutated_primaries: Optional[Set[int]] = None,
    ) -> None:
        """同一Notion IDを持つ2つのPageNode（分割ZIP間で重複した親ノード等）の子孫・本文を統合する。"""
        if primary is extra:
            return
        if redirect_map is not None:
            # extra をタプル内に保持することでパス中の GC による id() 再利用を防止する
            redirect_map[id(extra)] = (extra, primary)
        if mutated_primaries is not None:
            mutated_primaries.add(id(primary))
        if primary.node_type == "page" and extra.node_type == "database":
            primary.node_type = "database"
        if not primary.blocks and extra.blocks:
            primary.blocks = extra.blocks
        if not primary.properties and extra.properties:
            primary.properties = extra.properties
        elif isinstance(primary.properties, dict) and isinstance(extra.properties, dict):
            for pk, pv in extra.properties.items():
                primary.properties.setdefault(pk, pv)
        if not primary.icon and extra.icon:
            primary.icon = extra.icon
        if not primary.cover and extra.cover:
            primary.cover = extra.cover
        if not getattr(primary, "_cover_filename", None) and getattr(extra, "_cover_filename", None):
            primary._cover_filename = extra._cover_filename
        if not getattr(primary, "comments", None) and getattr(extra, "comments", None):
            primary.comments = list(extra.comments)
        if not getattr(primary, "created_time", None) and getattr(extra, "created_time", None):
            primary.created_time = extra.created_time
        if not getattr(primary, "created_by", None) and getattr(extra, "created_by", None):
            primary.created_by = extra.created_by
        if not getattr(primary, "last_edited_time", None) and getattr(extra, "last_edited_time", None):
            primary.last_edited_time = extra.last_edited_time
        if not getattr(primary, "last_edited_by", None) and getattr(extra, "last_edited_by", None):
            primary.last_edited_by = extra.last_edited_by
        if not getattr(primary, "external_synced_blocks", None) and getattr(extra, "external_synced_blocks", None):
            primary.external_synced_blocks = list(extra.external_synced_blocks)
        extra_refs = getattr(extra, "_child_dir_ref_ids", None)
        if extra_refs:
            primary_refs = getattr(primary, "_child_dir_ref_ids", None)
            if primary_refs is None:
                setattr(primary, "_child_dir_ref_ids", set(extra_refs))
            else:
                primary_refs.update(extra_refs)
        if not getattr(primary, "_source_html_path", None) and getattr(extra, "_source_html_path", None):
            setattr(primary, "_source_html_path", getattr(extra, "_source_html_path"))
        extra_cands = getattr(extra, "_child_dir_candidates", None)
        if extra_cands:
            primary_cands = list(getattr(primary, "_child_dir_candidates", None) or [])
            seen_cands = set(primary_cands)
            for cand in extra_cands:
                if cand not in seen_cands:
                    primary_cands.append(cand)
                    seen_cands.add(cand)
            setattr(primary, "_child_dir_candidates", primary_cands)

        existing_by_id: Dict[str, PageNode] = {}
        for ch in primary.children:
            nid = normalize_id(ch.id)
            if nid:
                existing_by_id[nid] = ch

        for ch in extra.children:
            nid = normalize_id(ch.id)
            if nid and nid in existing_by_id:
                MultiZipExtractor._merge_page_nodes(
                    existing_by_id[nid],
                    ch,
                    redirect_map=redirect_map,
                    mutated_primaries=mutated_primaries,
                )
            else:
                primary.children.append(ch)
                if nid:
                    existing_by_id[nid] = ch

    @staticmethod
    def _merge_split_zip_roots(roots: List[PageNode]) -> List[PageNode]:
        """分割エクスポートZIP間で分断された同一IDノードや親サブフォルダ配下の子ノードを統合する。"""
        if len(roots) <= 1:
            return roots

        def _is_descendant(ancestor: PageNode, target: PageNode) -> bool:
            t_id = normalize_id(target.id)
            stack = list(ancestor.children)
            while stack:
                c = stack.pop()
                if c is target or (t_id and normalize_id(c.id) == t_id):
                    return True
                if c.children:
                    stack.extend(c.children)
            return False

        def _resolve_live(
            node: Optional[PageNode],
            redirect_map: Dict[int, Tuple[PageNode, PageNode]],
        ) -> Optional[PageNode]:
            if node is None:
                return None
            cur = node
            seen_obj_ids: Set[int] = set()
            while id(cur) in redirect_map and id(cur) not in seen_obj_ids:
                seen_obj_ids.add(id(cur))
                cur = redirect_map[id(cur)][1]
            return cur

        # 1. 各ZIPツリー内の全ノード（特に非ルートの下位ノード）を収集し、同一IDのルートを統合する
        # 外部リンク由来の _zip_deeper_csv_root 側へ実ルートが吸い込まれて削除されないよう、通常ルートを先に処理・索引化する
        ordered_roots = sorted(roots, key=lambda x: 1 if getattr(x, "_zip_deeper_csv_root", False) else 0)
        nested_by_id: Dict[str, PageNode] = {}

        def _index_nested(n: PageNode, is_root: bool) -> None:
            nid = normalize_id(n.id)
            if not is_root and nid and nid not in nested_by_id:
                nested_by_id[nid] = n
            for c in n.children:
                _index_nested(c, is_root=False)

        for r in ordered_roots:
            if not getattr(r, "_zip_deeper_csv_root", False):
                _index_nested(r, is_root=True)

        deduped_roots: List[PageNode] = []
        root_by_id: Dict[str, PageNode] = {}
        step1_redirect: Dict[int, Tuple[PageNode, PageNode]] = {}
        merged_split_cnt = 0
        merged_dup_cnt = 0
        reattached_child_cnt = 0
        reattached_deeper_db_cnt = 0
        merge_pass = 0
        merge_last_log_ts = time.monotonic()
        for r in ordered_roots:
            nid = normalize_id(r.id)
            if nid and nid in nested_by_id:
                target = _resolve_live(nested_by_id[nid], step1_redirect)
                if target is not None and target is not r and not _is_descendant(r, target):
                    MultiZipExtractor._merge_page_nodes(target, r, redirect_map=step1_redirect)
                    merged_split_cnt += 1
                    logger.debug(f"[MultiZip] Merged split root [{r.title}] ({r.id}) into existing parent tree node.")
                    continue
            if nid and nid in root_by_id:
                target_r = _resolve_live(root_by_id[nid], step1_redirect)
                if target_r is not None and target_r is not r and not _is_descendant(r, target_r):
                    MultiZipExtractor._merge_page_nodes(target_r, r, redirect_map=step1_redirect)
                    merged_dup_cnt += 1
                    logger.debug(f"[MultiZip] Merged duplicate root [{r.title}] ({r.id}) across ZIPs.")
                    continue
            deduped_roots.append(r)
            if nid:
                root_by_id[nid] = r

        if len(deduped_roots) <= 1:
            if merged_split_cnt or merged_dup_cnt:
                logger.info(
                    f"  📊 ルート統合内訳: 親ツリー統合={merged_split_cnt}件, 重複統合={merged_dup_cnt}件"
                )
            return deduped_roots

        # 2. パス一致および親HTML内の相対サブディレクトリリンク一致で孤立ルートを本来の親へ差し込む
        def _norm_row_key(s: str) -> str:
            return re.sub(r"\s+", " ", unicodedata.normalize("NFC", (s or "").strip())).lower()

        _dir_seg_uuid_suffix_re = re.compile(r"\s+(?:[0-9a-fA-F]{4}-[0-9a-fA-F]{4}|[0-9a-fA-F]{32})$")
        _canon_cache: Dict[str, Tuple[str, Tuple[Tuple[str, str], ...]]] = {}

        def _canon_dir_and_segs(d_norm: str) -> Tuple[str, Tuple[Tuple[str, str], ...]]:
            cached = _canon_cache.get(d_norm)
            if cached is not None:
                return cached
            if not d_norm:
                res_empty: Tuple[str, Tuple[Tuple[str, str], ...]] = ("", ())
                _canon_cache[d_norm] = res_empty
                return res_empty
            parsed_segs: List[Tuple[str, str]] = []
            canon_segs: List[str] = []
            for seg in d_norm.split("/"):
                if not seg:
                    continue
                m_s = _dir_seg_uuid_suffix_re.search(seg)
                if m_s and seg[:m_s.start()].strip():
                    base = seg[:m_s.start()].strip()
                    suf = m_s.group(0).strip().lower()
                else:
                    trimmed = seg.strip()
                    base = trimmed if trimmed else seg
                    suf = ""
                parsed_segs.append((base, suf))
                canon_segs.append(base)
            res = ("/".join(canon_segs), tuple(parsed_segs))
            _canon_cache[d_norm] = res
            return res

        def _segs_compatible(
            child_segs: Tuple[Tuple[str, str], ...],
            cand_segs: Tuple[Tuple[str, str], ...],
            cand_anc_uids: FrozenSet[str] = frozenset(),
        ) -> Tuple[bool, int]:
            if len(child_segs) != len(cand_segs):
                return False, -1
            score = 0
            for (cb, cs), (pb, ps) in zip(child_segs, cand_segs):
                if cb != pb:
                    return False, -1
                if cs and ps:
                    if cs != ps:
                        return False, -1
                    score += 2
                elif cs:
                    # 子パス側のみ短縮UUIDがある場合、候補の実ツリー上の先祖UUID集合に含まれれば加点
                    if cs in cand_anc_uids:
                        score += 4
                elif ps:
                    score += 0
                else:
                    score += 1
            return True, score

        while True:
            merge_pass += 1
            now_mp = time.monotonic()
            if len(deduped_roots) >= 100 and (merge_pass == 1 or now_mp - merge_last_log_ts >= 3.0):
                logger.info(
                    f"  ⏳ ルート統合進捗: パス {merge_pass}, 残り候補 {len(deduped_roots)} 件 "
                    f"(再接続累計={reattached_child_cnt}件)"
                )
                merge_last_log_ts = now_mp
            dir_to_parent: Dict[str, Optional[PageNode]] = {}
            dir_ambiguous: Set[str] = set()
            canon_dir_to_parents: Dict[str, List[Tuple[PageNode, Tuple[Tuple[str, str], ...], FrozenSet[str]]]] = {}
            suffix_candidates: Dict[str, List[PageNode]] = {}
            child_ref_to_parent: Dict[str, PageNode] = {}
            short_uid_to_parents: Dict[str, List[PageNode]] = {}
            step2_redirect: Dict[int, Tuple[PageNode, PageNode]] = {}

            def _index_parents(
                n: PageNode,
                in_deeper_csv: bool = False,
                anc_uids: FrozenSet[str] = frozenset(),
            ) -> None:
                n_raw_uid = re.sub(r"[^0-9a-fA-F]", "", str(n.id or "")).lower()
                n_short = f"{n_raw_uid[:4]}-{n_raw_uid[-4:]}" if len(n_raw_uid) == 32 else ""
                if not in_deeper_csv and n_short:
                    short_uid_to_parents.setdefault(n_short, []).append(n)
                cur_anc_uids = (anc_uids | {n_short}) if n_short else anc_uids
                for d in getattr(n, "_child_dir_candidates", None) or []:
                    d_norm = unicodedata.normalize("NFC", d.replace("\\", "/").rstrip("/"))
                    if d_norm:
                        if d_norm in dir_ambiguous:
                            pass
                        elif d_norm not in dir_to_parent:
                            dir_to_parent[d_norm] = n
                        else:
                            existing_p = dir_to_parent[d_norm]
                            if (
                                existing_p is not None
                                and (normalize_id(existing_p.id) or id(existing_p))
                                != (normalize_id(n.id) or id(n))
                            ):
                                # 同一の無印ディレクトリ候補を別ノード（同名兄弟DB等）が共有している場合は
                                # 先着1件へ誤投入せず canon_dir_to_parents のID/タイトル照合へ委譲する
                                dir_to_parent[d_norm] = None
                                dir_ambiguous.add(d_norm)
                    if not in_deeper_csv and d_norm:
                        c_dir, c_segs = _canon_dir_and_segs(d_norm)
                        if c_dir:
                            canon_dir_to_parents.setdefault(c_dir, []).append((n, c_segs, cur_anc_uids))
                    if not in_deeper_csv and "/" in d_norm:
                        sub_suf = d_norm.split("/", 1)[1]
                        if sub_suf:
                            suffix_candidates.setdefault(sub_suf, []).append(n)
                if not in_deeper_csv:
                    for ref_uid in getattr(n, "_child_dir_ref_ids", None) or set():
                        if ref_uid and ref_uid not in child_ref_to_parent:
                            child_ref_to_parent[ref_uid] = n
                for c in n.children:
                    _index_parents(c, in_deeper_csv=in_deeper_csv, anc_uids=cur_anc_uids)

            for r in deduped_roots:
                _index_parents(r, in_deeper_csv=bool(getattr(r, "_zip_deeper_csv_root", False)))

            # 親ノードごとの子ID / DB未補完行タイトルのインデックスを遅延構築（O(N^2)スキャン回避）
            parent_child_by_id: Dict[int, Dict[str, PageNode]] = {}
            db_unhydrated_by_title: Dict[int, Dict[str, List[PageNode]]] = {}

            def _get_parent_id_map(p_node: PageNode) -> Dict[str, PageNode]:
                pid_key = id(p_node)
                m = parent_child_by_id.get(pid_key)
                if m is None:
                    m = {}
                    for ch in p_node.children:
                        cnid = normalize_id(ch.id)
                        if cnid and cnid not in m:
                            m[cnid] = ch
                    parent_child_by_id[pid_key] = m
                return m

            def _get_db_title_map(db_node: PageNode) -> Dict[str, List[PageNode]]:
                pid_key = id(db_node)
                m = db_unhydrated_by_title.get(pid_key)
                if m is None:
                    m = {}
                    for ch in db_node.children:
                        # 合成ID(_row_N)の未補完レコードのみ対象（実UUID済み行同士の誤統合を防止）
                        if getattr(ch, "node_type", "") == "database_row" and "_row_" in str(ch.id):
                            rk = _norm_row_key(ch.title)
                            if rk:
                                m.setdefault(rk, []).append(ch)
                    db_unhydrated_by_title[pid_key] = m
                return m

            attached_any = False
            next_roots: List[PageNode] = []
            for r in deduped_roots:
                src_path = getattr(r, "_source_html_path", "") or ""
                parent_dir = unicodedata.normalize("NFC", os.path.dirname(src_path.replace("\\", "/")).rstrip("/"))
                target_parent: Optional[PageNode] = None
                if parent_dir:
                    target_parent = _resolve_live(dir_to_parent.get(parent_dir), step2_redirect)
                    if target_parent is None:
                        c_parent_dir, c_parent_segs = _canon_dir_and_segs(parent_dir)
                        raw_canon_cands = canon_dir_to_parents.get(c_parent_dir)
                        if raw_canon_cands:
                            best_by_pid: Dict[int, Tuple[int, PageNode]] = {}
                            for cand_node, cand_segs, cand_anc_uids in raw_canon_cands:
                                ok, score = _segs_compatible(c_parent_segs, cand_segs, cand_anc_uids)
                                if not ok:
                                    continue
                                lc = _resolve_live(cand_node, step2_redirect)
                                if lc is None or lc is r or _is_descendant(r, lc):
                                    continue
                                prev = best_by_pid.get(id(lc))
                                if prev is None or score > prev[0]:
                                    best_by_pid[id(lc)] = (score, lc)
                            if best_by_pid:
                                max_score = max(v[0] for v in best_by_pid.values())
                                top_cands = [v[1] for v in best_by_pid.values() if v[0] == max_score]
                                if len(top_cands) == 1:
                                    target_parent = top_cands[0]
                                else:
                                    r_nid_tmp = normalize_id(r.id)
                                    r_key_tmp = _norm_row_key(r.title)
                                    id_matched = [
                                        c for c in top_cands
                                        if r_nid_tmp and r_nid_tmp in _get_parent_id_map(c)
                                    ]
                                    if len(id_matched) == 1:
                                        target_parent = id_matched[0]
                                    else:
                                        ref_matched = [
                                            c for c in top_cands
                                            if r_nid_tmp and r_nid_tmp in (getattr(c, "_child_dir_ref_ids", None) or set())
                                        ]
                                        if len(ref_matched) == 1:
                                            target_parent = ref_matched[0]
                                        else:
                                            db_matched = [
                                                c for c in top_cands
                                                if getattr(c, "node_type", "") == "database"
                                                and r_key_tmp
                                                and _get_db_title_map(c).get(r_key_tmp)
                                            ]
                                            if len(db_matched) == 1:
                                                target_parent = db_matched[0]
                                            elif len({normalize_id(c.id) for c in top_cands if c.id}) == 1:
                                                target_parent = top_cands[0]
                    if target_parent is None and "/" in parent_dir:
                        suf = parent_dir.split("/", 1)[1]
                        raw_cands = suffix_candidates.get(suf) or []
                        live_cands: List[PageNode] = []
                        seen_live_ids: Set[int] = set()
                        for cand in raw_cands:
                            lc = _resolve_live(cand, step2_redirect)
                            if lc is not None and id(lc) not in seen_live_ids:
                                seen_live_ids.add(id(lc))
                                live_cands.append(lc)
                        if len(live_cands) == 1:
                            target_parent = live_cands[0]
                if target_parent is None and parent_dir:
                    m_short = re.search(r"\s+([0-9a-fA-F]{4})-([0-9a-fA-F]{4})$", os.path.basename(parent_dir))
                    if m_short:
                        short_key = f"{m_short.group(1).lower()}-{m_short.group(2).lower()}"
                        u_cands: List[PageNode] = []
                        seen_u_ids: Set[int] = set()
                        for p in short_uid_to_parents.get(short_key, ()):
                            lp = _resolve_live(p, step2_redirect)
                            if lp is not None and id(lp) not in seen_u_ids and lp is not r and not _is_descendant(r, lp):
                                seen_u_ids.add(id(lp))
                                u_cands.append(lp)
                        if len(u_cands) == 1:
                            target_parent = u_cands[0]
                        elif len(u_cands) > 1:
                            grand_dir = os.path.dirname(parent_dir)
                            c_grand_dir, _ = _canon_dir_and_segs(grand_dir)
                            for p in u_cands:
                                p_src = unicodedata.normalize("NFC", os.path.dirname((getattr(p, "_source_html_path", "") or "").replace("\\", "/")).rstrip("/"))
                                if p_src == grand_dir or (c_grand_dir and _canon_dir_and_segs(p_src)[0] == c_grand_dir):
                                    target_parent = p
                                    break
                if target_parent is None:
                    r_nid = normalize_id(r.id)
                    if r_nid:
                        target_parent = _resolve_live(child_ref_to_parent.get(r_nid), step2_redirect)

                if target_parent is not None:
                    target_parent = _resolve_live(target_parent, step2_redirect)

                if target_parent is not None and target_parent is not r and not _is_descendant(r, target_parent):
                    r_nid = normalize_id(r.id)
                    p_id_map = _get_parent_id_map(target_parent)
                    existing_child = p_id_map.get(r_nid) if r_nid else None
                    if existing_child is None and getattr(target_parent, "node_type", "") == "database":
                        # DB配下へ差し込む際、CSV側から合成ID(_row_N)で作られた未補完レコードがあればタイトル一致で1件ずつ消費統合する
                        r_key = _norm_row_key(r.title)
                        db_t_map = _get_db_title_map(target_parent)
                        slot_list = db_t_map.get(r_key)
                        if slot_list:
                            existing_child = slot_list.pop(0)
                            if r.id:
                                existing_child.id = r.id
                            if r_nid:
                                p_id_map[r_nid] = existing_child
                    if existing_child is not None:
                        existing_child = _resolve_live(existing_child, step2_redirect)
                        mutated_primaries: Set[int] = set()
                        MultiZipExtractor._merge_page_nodes(
                            existing_child,
                            r,
                            redirect_map=step2_redirect,
                            mutated_primaries=mutated_primaries,
                        )
                        for mp_id in mutated_primaries:
                            parent_child_by_id.pop(mp_id, None)
                            db_unhydrated_by_title.pop(mp_id, None)
                    else:
                        if getattr(target_parent, "node_type", "") == "database" and r.node_type == "page":
                            r.node_type = "database_row"
                        target_parent.children.append(r)
                        if r_nid:
                            p_id_map[r_nid] = r
                    reattached_child_cnt += 1
                    logger.debug(
                        f"[MultiZip] Re-attached split-export child [{r.title}] ({r.id}) under parent [{target_parent.title}] ({target_parent.id})."
                    )
                    attached_any = True
                else:
                    next_roots.append(r)

            deduped_roots = next_roots
            if not attached_any or len(deduped_roots) <= 1:
                break

        # 3. 既存ルート配下に属する深い単独CSV DB（中間親HTML欠落等）は削除せず最近接祖先へ接続する
        surviving_dir_to_node: Dict[str, PageNode] = {}
        surviving_root_prefixes: Set[str] = set()

        def _collect_surviving_dirs(n: PageNode, is_top: bool = False) -> None:
            for d in getattr(n, "_child_dir_candidates", None) or []:
                d_norm = unicodedata.normalize("NFC", d.replace("\\", "/").rstrip("/"))
                if d_norm:
                    surviving_dir_to_node.setdefault(d_norm, n)
                    if is_top:
                        surviving_root_prefixes.add(d_norm + "/")
            for c in n.children:
                _collect_surviving_dirs(c, is_top=False)

        for r in deduped_roots:
            if not getattr(r, "_zip_deeper_csv_root", False):
                _collect_surviving_dirs(r, is_top=True)

        def _find_surviving_ancestor(node_obj: PageNode, src_path: str) -> Optional[PageNode]:
            cur_dir = os.path.dirname(src_path).rstrip("/")
            while cur_dir:
                cand_anc = surviving_dir_to_node.get(cur_dir)
                if cand_anc is not None and cand_anc is not node_obj and not _is_descendant(node_obj, cand_anc):
                    return cand_anc
                next_dir = os.path.dirname(cur_dir).rstrip("/")
                if next_dir == cur_dir:
                    break
                cur_dir = next_dir
            return None

        def _rescue_target_descendants(node_obj: PageNode) -> None:
            for ch in list(node_obj.children):
                ch_src = unicodedata.normalize("NFC", (getattr(ch, "_source_html_path", "") or "").replace("\\", "/"))
                if ch_src and any(ch_src.startswith(pref) for pref in surviving_root_prefixes):
                    anc = _find_surviving_ancestor(ch, ch_src)
                    if anc is not None:
                        anc.children.append(ch)
                    else:
                        final_roots.append(ch)
                else:
                    _rescue_target_descendants(ch)

        final_roots: List[PageNode] = []
        for r in deduped_roots:
            if not getattr(r, "_zip_deeper_csv_root", False):
                final_roots.append(r)
                continue
            src_p = unicodedata.normalize("NFC", (getattr(r, "_source_html_path", "") or "").replace("\\", "/"))
            # 既存HTMLルートの配下に属している場合は最近接祖先へ接続して保持
            ancestor_target: Optional[PageNode] = None
            if src_p and any(src_p.startswith(pref) for pref in surviving_root_prefixes):
                ancestor_target = _find_surviving_ancestor(r, src_p)
            if ancestor_target is not None:
                ancestor_target.children.append(r)
                reattached_deeper_db_cnt += 1
                logger.debug(
                    f"[MultiZip] Re-attached deeper CSV DB [{r.title}] ({r.id}) to nearest ancestor [{ancestor_target.title}] ({ancestor_target.id})."
                )
            else:
                # 外部リンクDBを除外する際も、配下に誤って接続された通常ルート配下ノードがあれば救済する
                _rescue_target_descendants(r)
        if merged_split_cnt or merged_dup_cnt or reattached_child_cnt or reattached_deeper_db_cnt:
            logger.info(
                f"  📊 ルート統合内訳: 親ツリー統合={merged_split_cnt}件, 重複統合={merged_dup_cnt}件, "
                f"子ノード再接続={reattached_child_cnt}件, 深層CSV DB再接続={reattached_deeper_db_cnt}件, "
                f"パス数={merge_pass}"
            )
        return final_roots
