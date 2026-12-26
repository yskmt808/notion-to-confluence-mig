"""
Notion からページ、ブロック階層、データベースおよびレコードを再帰的に抽出するモジュール。
"""

import logging
import math
import posixpath
import re
import threading
import time
import unicodedata
import urllib.parse
import requests
from typing import Any, Dict, List, Optional, Set, Tuple
from dataclasses import dataclass, field
from notion_client import Client

from src.network_retry import execute_with_dns_recovery

logger = logging.getLogger(__name__)

AGGREGATED_DETAIL_MAX_ROWS_PER_PAGE = 15


def normalize_notion_id(raw_id: Optional[str]) -> str:
    """Notion ID（UUID）からハイフンを除去し小文字正規化する。"""
    if not raw_id:
        return ""
    return str(raw_id).replace("-", "").strip().lower()


def normalize_db_title(title: Optional[str]) -> str:
    """データベースタイトルやコレクション名の記号・OS禁止文字・空白差分を正規化して比較可能にする。"""
    if not title:
        return ""
    t = unicodedata.normalize("NFC", str(title).strip())
    # ファイル名禁止文字 (: / \ ? * " < > | 等) やピリオド (. ．) を空白に置換
    t = re.sub(r"[:：/\\?*\"<>|.．]+", " ", t)
    # 連続空白を単一スペースにして前後の空白を除去し、小文字化
    return re.sub(r"\s+", " ", t).strip().lower()


DEFAULT_DB_CHILD_RATE_THRESHOLD: float = 20.0


def database_row_has_substantive_body(row_node: Any) -> bool:
    """データベース行が実質的な本文コンテンツまたは配下の子ページを持つか判定する。"""
    if getattr(row_node, "children", None):
        return True
    for b in (getattr(row_node, "blocks", None) or []):
        if not isinstance(b, dict):
            continue
        b_type = b.get("type")
        if b_type != "paragraph":
            return True
        if b.get("children_blocks"):
            return True
        for rt in (b.get("paragraph") or {}).get("rich_text", []):
            if not isinstance(rt, dict):
                continue
            if (rt.get("plain_text") or "").strip():
                return True
            if rt.get("href") or rt.get("type") == "mention":
                return True
            link_obj = (rt.get("text") or {}).get("link") or {}
            if isinstance(link_obj, dict) and link_obj.get("url"):
                return True
    return False


def is_empty_database_row(row_node: Any) -> bool:
    """データベース行が完全に空レコード（タイトル無題、本文なし、プロパティ値なし）であるかを判定する。"""
    if getattr(row_node, "node_type", "") != "database_row":
        return False
    title_clean = (getattr(row_node, "title", None) or "").strip()
    is_untitled = not title_clean or title_clean in ("Untitled Page", "無題", "Untitled")
    if not is_untitled or database_row_has_substantive_body(row_node):
        return False
    for k, v in (getattr(row_node, "properties", None) or {}).items():
        if k in ("schema", "title"):
            continue
        if v not in (None, "", [], {}):
            return False
    return True


def analyze_database_child_page_stats(db_node: Any) -> Dict[str, Any]:
    """データベース配下の行レコードについて、本文/子ページ存在数・存在率・子ページスキップ可否を集計する。"""
    children = getattr(db_node, "children", None) or []
    active_rows = [c for c in children if not is_empty_database_row(c)]
    total_rows = len(active_rows)
    body_rows = sum(1 for c in active_rows if database_row_has_substantive_body(c))
    body_ratio_pct = (body_rows / total_rows * 100.0) if total_rows > 0 else 0.0
    return {
        "database_id": str(getattr(db_node, "id", "") or ""),
        "database_title": str(getattr(db_node, "title", "") or ""),
        "total_rows": total_rows,
        "body_rows": body_rows,
        "body_ratio_pct": body_ratio_pct,
        "skip_child_pages": body_rows == 0,
    }


def format_low_child_rate_warning(stat: Dict[str, Any]) -> str:
    """低子ページ存在率データベース向けの統一WARNINGメッセージを生成する。"""
    return (
        f"子ページ存在率が低いデータベースを検出しました "
        f"[{stat['database_title']}] ({stat['body_rows']}/{stat['total_rows']}件, "
        f"{stat['body_ratio_pct']:.1f}% < {stat['threshold_pct']:.1f}%)。"
        f"不要な行本文/子ページがある場合は移行前にNotion側で削除してください。"
    )


def collect_low_child_rate_databases(
    root_node: Any,
    threshold_pct: float = DEFAULT_DB_CHILD_RATE_THRESHOLD,
) -> List[Dict[str, Any]]:
    """ツリー内のデータベースのうち、0%超かつ閾値(%)未満の子ページ存在率のものを収集する。"""
    if not root_node or threshold_pct is None or threshold_pct <= 0:
        return []
    found: List[Dict[str, Any]] = []

    def _walk(node: Any) -> None:
        if getattr(node, "node_type", "") == "database":
            stats = analyze_database_child_page_stats(node)
            if stats["body_rows"] > 0 and stats["body_ratio_pct"] < threshold_pct:
                stats["threshold_pct"] = float(threshold_pct)
                stats["message"] = format_low_child_rate_warning(stats)
                found.append(stats)
        for c in (getattr(node, "children", None) or []):
            _walk(c)

    _walk(root_node)
    return found

# 認証必須・直接ダウンロード不可の外部アプリ連携ドメイン定義
# (ドメイン群, サービス表示名, 正規化後のブロック種別)
EXTERNAL_APP_SERVICE_RULES: Tuple[Tuple[Tuple[str, ...], str, str], ...] = (
    (("drive.google.com",), "Google Drive", "google_drive"),
    (("docs.google.com",), "Google Docs", "google_drive"),
    (("onedrive.live.com", "1drv.ms"), "OneDrive", "embed"),
    (("sharepoint.com",), "SharePoint", "embed"),
    (("dropbox.com", "dropboxusercontent.com"), "Dropbox", "embed"),
    (("box.com", "app.box.com"), "Box", "embed"),
    (("miro.com",), "Miro", "miro"),
    (("trello.com",), "Trello", "trello"),
    (("github.com", "gist.github.com"), "GitHub", "embed"),
    (("slack.com",), "Slack", "embed"),
)

KNOWN_UNSUPPORTED_SERVICE_NAMES = frozenset(rule[1] for rule in EXTERNAL_APP_SERVICE_RULES)
UNSUPPORTED_PAGE_ELEMENT_TYPES = frozenset({"breadcrumb", "unsupported", "button", "template"})


def format_notion_external_ref(label: Optional[str], raw_id: Optional[str] = None) -> str:
    """未解決の外部Notionページ/DB参照を、タイトル＋クリック可能なNotion URL形式へ整形する。"""
    clean_label = str(label or "").strip()
    clean_id = str(raw_id or "").strip()
    norm_id = clean_id.replace("-", "").lower()
    notion_url = f"https://www.notion.so/{norm_id}" if re.fullmatch(r"[0-9a-f]{32}", norm_id) else ""
    if not notion_url and clean_label:
        m = _INLINE_UUID_RE.search(clean_label)
        if m:
            norm_from_lbl = m.group(0).replace("-", "").lower()
            notion_url = f"https://www.notion.so/{norm_from_lbl}"
    if clean_label and (clean_label == clean_id or (norm_id and clean_label.replace("-", "").lower() == norm_id)):
        clean_label = ""
    if clean_label and notion_url and notion_url not in clean_label:
        return f"'{clean_label}' ({notion_url})"
    if clean_label:
        return f"'{clean_label}'"
    if notion_url:
        return notion_url
    return clean_id or "不明"


def is_broken_or_placeholder_url(url: Optional[str], allow_notion_page_url: bool = False) -> bool:
    """破損URL・プレースホルダーURL（空・#・app.notion.comundefined・undefined終端ホスト・不正app.notion.comパス等）を判定する。"""
    if not url or not isinstance(url, str):
        return True
    s = url.strip()
    if not s or (s.startswith("#") and "/" not in s):
        return True
    lower_s = s.lower()
    if lower_s in ("undefined", "null", "none", "about:blank"):
        return True
    if lower_s.startswith(("javascript:", "vbscript:", "about:")):
        return True

    try:
        parsed = urllib.parse.urlparse(s)
        scheme = (parsed.scheme or "").lower()
        if scheme in ("http", "https"):
            host = (parsed.hostname or "").lower().rstrip(".")
        else:
            host = ""
    except Exception:
        return True

    if scheme in ("http", "https"):
        if not host:
            return True
        if host in ("undefined", "null", "none"):
            return True
        if host.endswith("undefined") or host.endswith("null"):
            return True
        if host == "app.notion.com" or host.endswith(".app.notion.com"):
            path = (parsed.path or "").strip()
            lower_path = path.lower()
            lower_query = (parsed.query or "").lower()
            if not path or path == "/":
                return True
            if "undefined" in lower_path or "null" in lower_path or "undefined" in lower_query:
                return True
            if not allow_notion_page_url:
                if not path.startswith("/p/") and not path.startswith("/icons/"):
                    return True
    return False


def classify_external_app_url(url: Optional[str]) -> Optional[Tuple[str, str]]:
    """認証必須・外部アプリ連携ドメインのURLを判定し、(service_name, block_type) を返す。該当しない場合は None。"""
    if not url or not isinstance(url, str):
        return None
    s = url.strip()
    if not s.lower().startswith(("http://", "https://")):
        return None
    try:
        hostname = (urllib.parse.urlparse(s).hostname or "").lower().rstrip(".")
    except Exception:
        return None
    if not hostname:
        return None
    for domains, service_name, block_type in EXTERNAL_APP_SERVICE_RULES:
        for domain in domains:
            if hostname == domain or hostname.endswith("." + domain):
                return service_name, block_type
    return None


_DOWNLOADABLE_EXTERNAL_FILE_EXTENSIONS = frozenset({
    ".zip", ".tar", ".gz", ".tgz", ".7z", ".rar", ".bz2", ".xz",
    ".csv", ".tsv", ".json", ".xml", ".yaml", ".yml", ".txt", ".md", ".log",
    ".doc", ".docx", ".xls", ".xlsx", ".xlsm", ".ppt", ".pptx", ".odt", ".ods", ".odp", ".rtf",
    ".exe", ".msi", ".dmg", ".pkg", ".deb", ".rpm", ".apk", ".iso", ".bin",
    ".sql", ".db", ".sqlite", ".parquet",
    ".pdf",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".ico", ".tiff",
    ".mp3", ".wav", ".m4a", ".aac",
    ".mp4", ".mov", ".webm",
})


def is_external_embed_webpage_url(url: Optional[str]) -> bool:
    """外部URLがダウンロード用バイナリ/文書ファイルではなく、ブラウザ側でiframe埋め込み可能なWeb/Embedページかを判定する。"""
    if not url or not isinstance(url, str):
        return False
    s = url.strip()
    if not s.lower().startswith(("http://", "https://")):
        return False
    if is_broken_or_placeholder_url(s):
        return False
    if classify_external_app_url(s) is not None:
        return False
    try:
        path = urllib.parse.unquote(urllib.parse.urlparse(s).path or "").lower()
    except Exception:
        return False
    if "/embed/" in path or path.endswith("/embed"):
        return True
    _, ext = posixpath.splitext(path.rstrip("/"))
    if ext in _DOWNLOADABLE_EXTERNAL_FILE_EXTENSIONS:
        return False
    return True


def extract_block_url(block: Dict[str, Any]) -> str:
    """ブロック辞書から代表URLを安全に取り出す（存在しない場合は空文字列）。"""
    if not isinstance(block, dict):
        return ""
    b_type = block.get("type", "")
    data = block.get(b_type)
    if not isinstance(data, dict):
        return ""
    if isinstance(data.get("url"), str):
        return data["url"].strip()
    f_obj = data.get("file") or {}
    if isinstance(f_obj, dict) and isinstance(f_obj.get("url"), str) and f_obj["url"].strip():
        return f_obj["url"].strip()
    e_obj = data.get("external") or {}
    if isinstance(e_obj, dict) and isinstance(e_obj.get("url"), str) and e_obj["url"].strip():
        return e_obj["url"].strip()
    return ""


def build_unsupported_external_embed_block(
    block_id: str,
    block_type: str = "unsupported",
    service_name: str = "外部埋め込み / 未対応リンク",
    url: str = "",
    raw_label: str = "",
    reason: str = "unsupported_external_embed",
    caption: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """未対応外部アプリ埋め込み・破損プレースホルダーURL用の安全なブロック辞書を生成する。"""
    safe_url = "" if is_broken_or_placeholder_url(url) else str(url).strip()
    payload: Dict[str, Any] = {
        "url": safe_url,
        "caption": caption or [],
    }
    if block_type in ("file", "pdf"):
        payload = {
            "type": "external",
            "caption": caption or [],
            "external": {"url": safe_url} if safe_url else None,
            "file": None,
        }
    return {
        "id": block_id,
        "type": block_type,
        block_type: payload,
        "_is_unsupported_external_embed": True,
        "_attachment_uploaded": False,
        "service_name": service_name,
        "raw_label": raw_label or "",
        "_unsupported_reason": reason,
    }


def is_unsupported_page_element_block(block: Dict[str, Any]) -> bool:
    """Confluence側でネイティブ変換不可・フォールバック注記対象となる未対応ページ要素かを判定する。"""
    if not isinstance(block, dict):
        return False
    b_type = block.get("type", "")
    if b_type in UNSUPPORTED_PAGE_ELEMENT_TYPES or b_type == "google_drive":
        return True
    if block.get("_is_unsupported_external_embed"):
        return True
    url = extract_block_url(block)
    if b_type in ("embed", "link_preview", "miro", "trello"):
        if is_broken_or_placeholder_url(url) or classify_external_app_url(url) is not None:
            return True
    if b_type in ("file", "pdf"):
        has_local_bytes = bool(("_attachment_bytes" in block) or block.get("_attachment_zip_entry"))
        if not has_local_bytes and not block.get("_attachment_uploaded", True):
            if is_broken_or_placeholder_url(url) or classify_external_app_url(url) is not None:
                return True
    return False


def _rich_text_has_content(rt_list: Any) -> bool:
    """rich_text / caption 配列に空白以外の有効なテキストが含まれるか判定する。"""
    if not isinstance(rt_list, list):
        return False
    for rt in rt_list:
        if isinstance(rt, dict):
            plain = rt.get("plain_text")
            if isinstance(plain, str) and plain.strip():
                return True
            text_obj = rt.get("text")
            if isinstance(text_obj, dict) and str(text_obj.get("content") or "").strip():
                return True
        elif isinstance(rt, str) and rt.strip():
            return True
    return False


def is_substanceless_unsupported_block(block: Dict[str, Any]) -> bool:
    """
    未対応ページ要素のうち、保持すべき実質的情報（有効URL・添付実体・ラベル・キャプション・子要素）が
    一切無い「実質的に無意味」な要素かを判定する。
    """
    if not is_unsupported_page_element_block(block):
        return False

    # 1. ローカル添付実体や子ブロックがある場合は意味ありとして保持
    if ("_attachment_bytes" in block) or block.get("_attachment_zip_entry"):
        return False
    if block.get("children_blocks"):
        return False

    b_type = str(block.get("type") or "")
    data = block.get(b_type) if isinstance(block.get(b_type), dict) else {}

    # 2. 有効な外部URLがある場合はリンク保持のため意味あり
    raw_url = extract_block_url(block)
    allow_notion = b_type == "bookmark"
    if (
        raw_url
        and raw_url.lower().startswith(("http://", "https://"))
        and not is_broken_or_placeholder_url(raw_url, allow_notion_page_url=allow_notion)
    ):
        return False

    # 3. ユーザー入力ラベル・キャプション・リッチテキストがある場合は情報保持のため意味あり
    raw_label = str(block.get("raw_label") or block.get("_display_name") or "").strip()
    if raw_label and not is_broken_or_placeholder_url(raw_label, allow_notion_page_url=allow_notion):
        return False
    if _rich_text_has_content(data.get("caption")) or _rich_text_has_content(data.get("rich_text")):
        return False
    for title_key in ("title", "name", "text"):
        val = data.get(title_key)
        if isinstance(val, str) and val.strip() and not is_broken_or_placeholder_url(val):
            return False

    # 4. 上記すべてが空であれば、空ウィジェット残骸 / 空breadcrumb / 空button等として実質無意味と判定
    return True


def normalize_notion_block(block: Dict[str, Any]) -> Dict[str, Any]:
    """Notion APIから取得したブロックのうち、未対応外部アプリ・破損/空URLブロックを安全に正規化する。"""
    if not isinstance(block, dict):
        return block
    b_type = block.get("type", "")

    if b_type == "google_drive":
        gd = block.get("google_drive") if isinstance(block.get("google_drive"), dict) else {}
        raw_url = gd.get("url") or (gd.get("external") or {}).get("url") or ""
        safe_url = "" if is_broken_or_placeholder_url(raw_url) else raw_url.strip()
        block["google_drive"] = {**gd, "url": safe_url}
        block["_is_unsupported_external_embed"] = True
        block["_attachment_uploaded"] = False
        block["service_name"] = block.get("service_name") or "Google Drive"
        block["raw_label"] = block.get("raw_label") or gd.get("title") or gd.get("name") or ""
        block["_unsupported_reason"] = "external_app_auth_required" if safe_url else "broken_or_placeholder_url"
        return block

    if b_type == "unsupported":
        u_data = block.get("unsupported") if isinstance(block.get("unsupported"), dict) else {}
        raw_url = u_data.get("url") or ""
        safe_url = "" if is_broken_or_placeholder_url(raw_url) else raw_url.strip()
        block["unsupported"] = {**u_data, "url": safe_url}
        block["_is_unsupported_external_embed"] = True
        block["_attachment_uploaded"] = False
        block["service_name"] = block.get("service_name") or "未対応独自機能 (Unsupported)"
        block["_unsupported_reason"] = block.get("_unsupported_reason") or "notion_unsupported_block"
        return block

    if b_type in ("embed", "link_preview", "miro", "trello"):
        data = block.get(b_type) if isinstance(block.get(b_type), dict) else {}
        raw_url = data.get("url") or ""
        if is_broken_or_placeholder_url(raw_url):
            block[b_type] = {**data, "url": ""}
            block["_is_unsupported_external_embed"] = True
            block["_attachment_uploaded"] = False
            block["service_name"] = block.get("service_name") or (
                "Link Preview" if b_type == "link_preview" else "外部埋め込み (Embed)"
            )
            block["_unsupported_reason"] = "broken_or_placeholder_url"
        else:
            app_info = classify_external_app_url(raw_url)
            if app_info:
                svc_name, _ = app_info
                block["_is_unsupported_external_embed"] = True
                block["_attachment_uploaded"] = False
                block["service_name"] = block.get("service_name") or svc_name
                block["_unsupported_reason"] = "external_app_auth_required"
        return block

    if b_type in ("pdf", "file"):
        if ("_attachment_bytes" in block) or block.get("_attachment_zip_entry"):
            return block
        data = block.get(b_type) if isinstance(block.get(b_type), dict) else {}
        f_obj = data.get("file") if isinstance(data.get("file"), dict) else {}
        e_obj = data.get("external") if isinstance(data.get("external"), dict) else {}
        target_url = (f_obj.get("url") or e_obj.get("url") or "").strip()
        if is_broken_or_placeholder_url(target_url):
            cleaned_data = dict(data)
            if e_obj:
                cleaned_data["external"] = {**e_obj, "url": ""}
            if f_obj and is_broken_or_placeholder_url(f_obj.get("url")):
                cleaned_data["file"] = {**f_obj, "url": ""}
            block[b_type] = cleaned_data
            block["_is_unsupported_external_embed"] = True
            block["_attachment_uploaded"] = False
            block["service_name"] = block.get("service_name") or (
                "PDF埋め込み" if b_type == "pdf" else "ファイル埋め込み"
            )
            block["_unsupported_reason"] = "broken_or_placeholder_url"
        else:
            app_info = classify_external_app_url(target_url)
            if app_info:
                svc_name, _ = app_info
                block["_is_unsupported_external_embed"] = True
                block["_attachment_uploaded"] = False
                block["service_name"] = block.get("service_name") or svc_name
                block["_unsupported_reason"] = "external_app_auth_required"
        return block

    return block


_NON_RETRYABLE_NOTION_ERROR_CODES = frozenset({
    "validation_error",
    "invalid_request",
    "invalid_request_url",
    "invalid_json",
    "object_not_found",
    "unauthorized",
    "restricted_resource",
})


def _is_non_retryable_notion_error(exc: Exception) -> bool:
    """ValidationError や 400/401/403/404 などリトライしても回復しない Notion API エラーか判定する。"""
    err_str = str(exc).lower()
    if "linked database" in err_str:
        return True
    code = getattr(exc, "code", None)
    code_val = str(getattr(code, "value", code) or "").strip().lower()
    if code_val in _NON_RETRYABLE_NOTION_ERROR_CODES:
        return True
    status = getattr(exc, "status", None)
    if isinstance(status, int) and status in (400, 401, 403, 404):
        return True
    return False


class NotionRateLimiter:
    """Notion API 向けスレッド間共有レートリミッタ（リクエスト間隔制御 + HTTP 429 共有クールダウン）。"""

    def __init__(self, min_interval: float = 0.34):
        self._lock = threading.Lock()
        self.min_interval = max(0.0, float(min_interval))
        self._next_allowed_ts = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            wait_s = self._next_allowed_ts - now
            if wait_s > 0:
                self._next_allowed_ts += self.min_interval
            else:
                self._next_allowed_ts = now + self.min_interval
        if wait_s > 0:
            time.sleep(wait_s)

    def record_rate_limit(self, wait_sec: float) -> None:
        delay = max(0.0, float(wait_sec))
        if delay <= 0:
            return
        target = time.monotonic() + delay
        with self._lock:
            if target > self._next_allowed_ts:
                self._next_allowed_ts = target


def _extract_retry_after_seconds(exc_or_resp: Any, default_wait: float, max_wait: float = 30.0) -> float:
    wait_sec = float(default_wait)
    headers = getattr(exc_or_resp, "headers", None)
    if headers is None:
        resp = getattr(exc_or_resp, "response", None)
        headers = getattr(resp, "headers", None) if resp is not None else None
    raw_ra = headers.get("Retry-After") if hasattr(headers, "get") else None
    if isinstance(raw_ra, (int, float, str)):
        try:
            wait_sec = max(wait_sec, float(str(raw_ra).strip()))
        except (TypeError, ValueError):
            pass
    return min(float(max_wait), max(0.0, wait_sec))


def _retry_notion_call(
    fn,
    max_retries: int = 4,
    base_delay: float = 1.0,
    rate_limiter: Optional[NotionRateLimiter] = None,
):
    """Notion API呼び出しの一時的接続断やレートリミットを指数バックオフ（DNSエラー時は回復待ち継続）で再試行する。"""
    for attempt in range(max_retries):
        if rate_limiter is not None:
            rate_limiter.wait()
        try:
            return execute_with_dns_recovery(
                fn,
                action_desc="Notion SDK API",
                sleep_fn=time.sleep,
                monotonic_fn=time.monotonic,
                logger_obj=logger,
            )
        except Exception as e:
            if _is_non_retryable_notion_error(e):
                raise
            if attempt == max_retries - 1:
                raise
            default_delay = base_delay * (2 ** attempt)
            status = getattr(e, "status", None)
            is_429 = status == 429 or "429" in str(e) or "rate_limited" in str(e).lower()
            delay = _extract_retry_after_seconds(e, default_delay) if is_429 else default_delay
            if is_429 and rate_limiter is not None:
                rate_limiter.record_rate_limit(delay)
            logger.warning(f"Notion API error ({e}), retrying in {delay:.1f}s (attempt {attempt + 1}/{max_retries})...")
            time.sleep(delay)


@dataclass
class PageNode:
    id: str
    title: str
    node_type: str  # "page" | "database" | "database_row"
    icon: Optional[str] = None  # 絵文字アイコン (例: "🚀", "📝")
    cover: Optional[Dict[str, Any]] = None  # カバー画像
    url: Optional[str] = None
    properties: Dict[str, Any] = field(default_factory=dict)
    blocks: List[Dict[str, Any]] = field(default_factory=list)
    children: List["PageNode"] = field(default_factory=list)
    comments: List[Dict[str, Any]] = field(default_factory=list)
    created_time: Optional[str] = None
    created_by: Optional[Dict[str, Any]] = None
    last_edited_time: Optional[str] = None
    last_edited_by: Optional[Dict[str, Any]] = None
    _cover_filename: Optional[str] = None
    external_synced_blocks: List[Dict[str, Any]] = field(default_factory=list)
    unresolved_external_dbs: List[Dict[str, Any]] = field(default_factory=list)
    unresolved_external_pages: List[Dict[str, Any]] = field(default_factory=list)
    missing_zip_attachments: List[Dict[str, Any]] = field(default_factory=list)


def collect_external_synced_blocks_from_blocks(blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """ブロックツリーから本文未展開の外部同期ブロック情報を再帰的に収集する。"""
    found: List[Dict[str, Any]] = []
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        b_type = b.get("type")
        children = b.get("children_blocks") or []
        if b_type == "synced_block":
            synced_from = (b.get("synced_block") or {}).get("synced_from")
            sync_ref = synced_from.get("block_id") if isinstance(synced_from, dict) else None
            is_ext = bool(b.get("_is_external_synced_block"))
            if (is_ext and not children) or (not children and sync_ref):
                found.append({
                    "block_id": b.get("id", ""),
                    "synced_from": sync_ref,
                    "message": b.get(
                        "_external_synced_warning",
                        "外部同期ブロックの本文が未展開です"
                        + (f" (同期元: {sync_ref})" if sync_ref else ""),
                    ),
                })
        if children:
            found.extend(collect_external_synced_blocks_from_blocks(children))
    return found


def get_node_external_synced_blocks(node: Any) -> List[Dict[str, Any]]:
    """PageNodeに記録された未展開の外部同期ブロック一覧を取得する。"""
    recorded = getattr(node, "external_synced_blocks", None)
    if recorded:
        return list(recorded)
    return collect_external_synced_blocks_from_blocks(getattr(node, "blocks", None) or [])


def collect_unsupported_page_elements_from_blocks(blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """ブロックツリーから実質情報を含む未対応要素・外部アプリ埋め込みを収集する。"""
    found: List[Dict[str, Any]] = []
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        if is_unsupported_page_element_block(b) and not is_substanceless_unsupported_block(b):
            b_type = str(b.get("type") or "unsupported")
            svc = str(b.get("service_name") or b.get("_unsupported_service_name") or "").strip()
            raw_label = str(b.get("raw_label") or b.get("_display_name") or "").strip()
            via_sync = bool(b.get("_via_synced_block"))
            via_suffix = " [同期ブロック経由]" if via_sync else ""
            label_parts = [p for p in (svc, raw_label) if p]
            target_label = " / ".join(label_parts) if label_parts else b_type
            found.append({
                "block_id": str(b.get("id", "")),
                "type": b_type,
                "service_name": svc,
                "via_synced_block": via_sync,
                "message": f"未対応要素・外部埋め込み '{target_label}' ({b_type}) をフォールバック注記に変換します{via_suffix}",
            })
        children = b.get("children_blocks") or []
        if children:
            found.extend(collect_unsupported_page_elements_from_blocks(children))
    return found


def get_node_unsupported_page_elements(node: Any) -> List[Dict[str, Any]]:
    """PageNode内の実質情報を含む未対応要素一覧を取得する。"""
    return collect_unsupported_page_elements_from_blocks(getattr(node, "blocks", None) or [])


def collect_missing_zip_attachments_from_blocks(blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """ブロックツリーからZIP内に実体ファイルが見つからなかったローカル添付/メディアを収集する。"""
    found: List[Dict[str, Any]] = []
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        if b.get("_attachment_missing_in_zip"):
            b_type = str(b.get("type") or "file")
            filename = str(
                b.get("_display_name")
                or b.get("_attachment_filename")
                or b.get("_missing_attachment_src")
                or "不明ファイル"
            ).strip()
            via_sync = bool(b.get("_via_synced_block"))
            via_suffix = " [同期ブロック経由]" if via_sync else ""
            default_msg = (
                f"ZIP未収録の添付ファイル・メディア '{filename}' ({b_type}) を検出しました{via_suffix}"
            )
            found.append({
                "block_id": str(b.get("id", "")),
                "type": b_type,
                "filename": filename,
                "src": str(b.get("_missing_attachment_src") or ""),
                "via_synced_block": via_sync,
                "message": b.get("_missing_attachment_warning") or default_msg,
            })
        children = b.get("children_blocks") or []
        if children:
            found.extend(collect_missing_zip_attachments_from_blocks(children))
    return found


def get_node_missing_zip_attachments(node: Any) -> List[Dict[str, Any]]:
    """PageNodeに記録されたZIP未収録添付ファイル・メディア一覧を取得する。"""
    blocks = getattr(node, "blocks", None)
    if blocks:
        return collect_missing_zip_attachments_from_blocks(blocks)
    recorded = getattr(node, "missing_zip_attachments", None)
    if recorded:
        return list(recorded)
    return []


_ATTACHMENT_LINK_EXTENSIONS = (
    ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".ico",
    ".mp4", ".mov", ".webm", ".mp3", ".wav", ".m4a", ".aac",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".csv", ".txt",
)
_INLINE_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}"
)


def is_notion_page_link_target(href: Optional[str], page_id: Optional[str] = None) -> bool:
    """リンク先がNotionの内部ページ参照（ローカル .html または notion.so/site ページURL）かを判定する。"""
    clean_href = (href or "").strip()
    if clean_href.startswith("#"):
        return False
    if clean_href.lower().startswith(("mailto:", "tel:", "javascript:", "attachment:")):
        return False
    if not clean_href:
        return bool(page_id)
    try:
        parsed = urllib.parse.urlparse(clean_href)
        path_lower = urllib.parse.unquote(parsed.path or "").strip().lower()
        is_http = parsed.scheme.lower() in ("http", "https")
        host = (parsed.hostname or "").lower() if is_http else ""
    except ValueError:
        return False
    if path_lower.endswith(_ATTACHMENT_LINK_EXTENSIONS):
        return False
    if is_http:
        if any(h in host for h in ("notion.so", "notion.site", "notion.com")):
            return bool(page_id) or bool(_INLINE_UUID_RE.search(clean_href))
        return False
    if page_id:
        return True
    return path_lower.endswith(".html") or bool(_INLINE_UUID_RE.search(clean_href))


def _extract_rich_text_page_ref(rt: Dict[str, Any]) -> Tuple[str, Optional[str], str, str]:
    """rich_text要素から (href, page_id, plain_text, kind) を抽出する。mention(page) も対象とする。"""
    link_obj = (rt.get("text") or {}).get("link") if isinstance(rt.get("text"), dict) else None
    href = (link_obj.get("url") if isinstance(link_obj, dict) else None) or rt.get("href") or ""
    item_page_id = rt.get("page_id")
    kind = "inline_link"
    mention_obj = rt.get("mention") if rt.get("type") == "mention" and isinstance(rt.get("mention"), dict) else None
    if mention_obj and mention_obj.get("type") == "page":
        page_m = mention_obj.get("page") or {}
        if isinstance(page_m, dict) and page_m.get("id"):
            item_page_id = item_page_id or page_m.get("id")
        kind = "page_mention"
    plain = str(rt.get("plain_text") or (rt.get("text") or {}).get("content", "") or "").strip()
    return href, item_page_id, plain, kind


def _iter_block_rich_text_lists(block: Dict[str, Any]) -> List[List[Dict[str, Any]]]:
    """ブロック内の rich_text 配列群（table_row の cells 含む）を取得する。
    code ブロック本体はソースコードリテラルであるため外部ページリンク走査対象から除外する。"""
    lists: List[List[Dict[str, Any]]] = []
    b_type = block.get("type")
    if b_type == "code":
        return lists
    if isinstance(b_type, str) and isinstance(block.get(b_type), dict):
        rt = block[b_type].get("rich_text")
        if isinstance(rt, list):
            lists.append(rt)
        if b_type == "table_row":
            cells = block[b_type].get("cells")
            if isinstance(cells, list):
                for cell in cells:
                    if isinstance(cell, list):
                        lists.append(cell)
    return lists


def _match_node_ref(
    candidate_ids: List[str],
    title: str,
    known_node_ids: set,
    known_node_titles: set,
    allow_substring_title: bool = True,
    joined_node_titles: Optional[str] = None,
    title_match_cache: Optional[Dict[str, bool]] = None,
) -> bool:
    if any(cid in known_node_ids for cid in candidate_ids):
        return True
    clean_t = (title or "").strip()
    if not clean_t or clean_t in ("Untitled Page", "Subpage"):
        return False
    if clean_t in known_node_titles:
        return True
    if not allow_substring_title:
        return False
    if title_match_cache is not None and clean_t in title_match_cache:
        return title_match_cache[clean_t]
    matched = False
    if joined_node_titles is not None and "\x00" not in clean_t:
        matched = (f"\x00{clean_t}" in joined_node_titles) or (f"{clean_t}\x00" in joined_node_titles)
    else:
        for kt in known_node_titles:
            if kt.endswith(clean_t) or kt.startswith(clean_t):
                matched = True
                break
    if title_match_cache is not None:
        title_match_cache[clean_t] = matched
    return matched


def collect_unresolved_external_pages_from_blocks(
    blocks: List[Dict[str, Any]],
    known_node_ids: Optional[set] = None,
    known_node_titles: Optional[set] = None,
) -> List[Dict[str, Any]]:
    """ブロックツリーから移行対象外（ZIP/ツリー未収録）の外部ページ参照を再帰的に収集する。"""
    found: List[Dict[str, Any]] = []
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        b_type = b.get("type")
        children = b.get("children_blocks") or []
        via_sync = bool(b.get("_via_synced_block"))
        via_suffix = " [同期ブロック経由]" if via_sync else ""

        if b_type == "child_page":
            title = str((b.get("child_page") or {}).get("title") or "").strip()
            raw_id = str(b.get("id") or "")
            c_ids = [raw_id.replace("-", "").lower()] if _INLINE_UUID_RE.search(raw_id) else []
            if known_node_ids is not None or known_node_titles is not None:
                is_unresolved = not _match_node_ref(
                    c_ids, title, known_node_ids or set(), known_node_titles or set()
                )
            else:
                is_unresolved = bool(b.get("_is_unresolved_external_page"))
            if is_unresolved:
                label = title or raw_id or "外部ページ"
                found.append({
                    "block_id": raw_id,
                    "target_id": raw_id,
                    "target_title": label,
                    "kind": "child_page",
                    "via_synced_block": via_sync,
                    "message": b.get("_external_page_warning")
                    or f"移行対象外（ZIP未収録）の外部ページ '{label}' を参照しています{via_suffix}",
                })

        elif b_type == "link_to_page":
            link_data = b.get("link_to_page") or {}
            page_id = str(link_data.get("page_id") or "")
            if page_id:
                c_ids = [page_id.replace("-", "").lower()]
                if known_node_ids is not None or known_node_titles is not None:
                    is_unresolved = not _match_node_ref(
                        c_ids, "", known_node_ids or set(), known_node_titles or set(), allow_substring_title=False
                    )
                else:
                    is_unresolved = bool(b.get("_is_unresolved_external_page"))
                if is_unresolved:
                    found.append({
                        "block_id": str(b.get("id", "")),
                        "target_id": page_id,
                        "target_title": page_id,
                        "kind": "link_to_page",
                        "via_synced_block": via_sync,
                        "message": b.get("_external_page_warning")
                        or f"移行対象外（ZIP未収録）の外部ページリンク (ID: {page_id}) を参照しています{via_suffix}",
                    })

        # インラインリンク・ページメンション (rich_text) の未収録ページ参照
        for rt_list in _iter_block_rich_text_lists(b):
            for rt in rt_list:
                if not isinstance(rt, dict):
                    continue
                href, item_page_id, plain, ref_kind = _extract_rich_text_page_ref(rt)

                if known_node_ids is not None or known_node_titles is not None:
                    if not is_notion_page_link_target(href, item_page_id):
                        continue
                    c_ids = []
                    if item_page_id:
                        c_ids.append(str(item_page_id).replace("-", "").lower())
                    if href:
                        for m in _INLINE_UUID_RE.findall(href):
                            c_ids.append(m.replace("-", "").lower())
                    is_unresolved = not _match_node_ref(
                        c_ids,
                        plain if not c_ids else "",
                        known_node_ids or set(),
                        known_node_titles or set(),
                        allow_substring_title=False,
                    )
                else:
                    is_unresolved = bool(rt.get("_is_unresolved_external_page"))

                if is_unresolved:
                    rt_via_sync = bool(rt.get("_via_synced_block") or via_sync)
                    rt_via_suffix = " [同期ブロック経由]" if rt_via_sync else ""
                    label = plain or href or str(item_page_id or "外部ページ")
                    found.append({
                        "block_id": str(b.get("id", "")),
                        "target_id": str(item_page_id or ""),
                        "target_title": label,
                        "href": href,
                        "kind": ref_kind,
                        "via_synced_block": rt_via_sync,
                        "message": rt.get("_external_page_warning")
                        or f"移行対象外（ZIP未収録）の外部ページ '{label}' への文中リンクを含んでいます{rt_via_suffix}",
                    })

        if children:
            found.extend(
                collect_unresolved_external_pages_from_blocks(
                    children, known_node_ids=known_node_ids, known_node_titles=known_node_titles
                )
            )
    return found


def get_node_unresolved_external_pages(node: Any) -> List[Dict[str, Any]]:
    """PageNodeに記録された未解決の外部ページ参照一覧を取得する。"""
    recorded = getattr(node, "unresolved_external_pages", None)
    if recorded:
        return list(recorded)
    return collect_unresolved_external_pages_from_blocks(getattr(node, "blocks", None) or [])


def collect_unresolved_external_dbs_from_blocks(
    blocks: List[Dict[str, Any]],
    known_db_ids: Optional[set] = None,
    known_db_titles: Optional[set] = None,
    _norm_known_titles: Optional[set] = None,
) -> List[Dict[str, Any]]:
    """ブロックツリーから移行対象外（ZIP/ツリー未収録）の外部データベース参照を再帰的に収集する。"""
    found: List[Dict[str, Any]] = []
    if _norm_known_titles is not None:
        norm_known_titles = _norm_known_titles
    elif known_db_titles:
        norm_known_titles = {normalize_db_title(t) for t in known_db_titles if t}
    else:
        norm_known_titles = set()
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        b_type = b.get("type")
        children = b.get("children_blocks") or []
        if b_type == "child_database" and b.get("is_linked_database"):
            data_sources = b.get("data_sources") or []
            source_name = ""
            if data_sources and isinstance(data_sources[0], dict):
                source_name = str(data_sources[0].get("name") or "").strip()
            candidate_ids = []
            for cid in (
                b.get("database_id"),
                b.get("id"),
                data_sources[0].get("id") if data_sources and isinstance(data_sources[0], dict) else None,
            ):
                if cid:
                    candidate_ids.append(str(cid).replace("-", "").lower())

            is_unresolved = False
            if known_db_ids is not None or known_db_titles is not None:
                id_matched = any(cid in (known_db_ids or set()) for cid in candidate_ids)
                if b.get("_source_db_confirmed_by_api"):
                    title_matched = False
                else:
                    norm_source = normalize_db_title(source_name)
                    title_matched = bool(
                        norm_source
                        and any(
                            kt == norm_source or kt.endswith(norm_source) or norm_source.endswith(kt)
                            for kt in norm_known_titles
                        )
                    )
                is_unresolved = not (id_matched or title_matched)
            else:
                is_unresolved = bool(b.get("_is_unresolved_external_db"))

            if is_unresolved:
                db_id = str(b.get("database_id") or b.get("id") or "")
                db_label = source_name or db_id or "Unknown DB"
                via_sync = bool(b.get("_via_synced_block"))
                via_suffix = " [同期ブロック経由]" if via_sync else ""
                default_msg = (
                    f"移行対象外（ZIP未収録）の外部データベース '{db_label}' を参照しています"
                    f"{via_suffix}"
                    + (f" (ID: {db_id})" if db_id else "")
                )
                found.append({
                    "block_id": str(b.get("id", "")),
                    "database_id": db_id,
                    "database_name": db_label,
                    "via_synced_block": via_sync,
                    "message": b.get("_external_db_warning") or default_msg,
                })
        elif b_type == "link_to_page" and (b.get("link_to_page") or {}).get("database_id"):
            db_id = str((b.get("link_to_page") or {}).get("database_id") or "")
            norm_db_id = db_id.replace("-", "").lower()
            if known_db_ids is not None:
                is_unresolved = norm_db_id not in known_db_ids
            else:
                is_unresolved = bool(b.get("_is_unresolved_external_db"))
            if is_unresolved:
                via_sync = bool(b.get("_via_synced_block"))
                via_suffix = " [同期ブロック経由]" if via_sync else ""
                found.append({
                    "block_id": str(b.get("id", "")),
                    "database_id": db_id,
                    "database_name": db_id,
                    "via_synced_block": via_sync,
                    "message": b.get("_external_db_warning")
                    or f"移行対象外（ZIP未収録）の外部データベース (ID: {db_id}) を参照しています{via_suffix}",
                })
        if children:
            found.extend(
                collect_unresolved_external_dbs_from_blocks(
                    children,
                    known_db_ids=known_db_ids,
                    known_db_titles=known_db_titles,
                    _norm_known_titles=norm_known_titles,
                )
            )
    return found


def mark_unresolved_external_references(
    root_node: Any,
    extra_known_node_ids: Optional[Set[str]] = None,
    extra_known_node_titles: Optional[Set[str]] = None,
    extra_known_db_ids: Optional[Set[str]] = None,
    extra_known_db_titles: Optional[Set[str]] = None,
) -> int:
    """PageNodeツリー全体を走査し、未解決の外部DB・外部ページ・ZIP未収録添付を統一マーキングする。"""
    if not root_node:
        return 0

    known_db_ids = {str(x).replace("-", "").lower() for x in (extra_known_db_ids or set()) if x}
    known_db_titles = {str(x).strip() for x in (extra_known_db_titles or set()) if x}
    db_title_to_id: Dict[str, str] = {}
    known_node_ids = {str(x).replace("-", "").lower() for x in (extra_known_node_ids or set()) if x}
    known_node_titles = {str(x).strip() for x in (extra_known_node_titles or set()) if x}

    total_nodes = 0

    def _collect_nodes(node: Any) -> None:
        nonlocal total_nodes
        total_nodes += 1
        nid = getattr(node, "id", None)
        ntitle = getattr(node, "title", None)
        ntype = getattr(node, "node_type", None)
        if nid:
            known_node_ids.add(str(nid).replace("-", "").lower())
        if ntitle:
            known_node_titles.add(str(ntitle).strip())
        if ntype == "database":
            if nid:
                known_db_ids.add(str(nid).replace("-", "").lower())
            if ntitle:
                s_title = str(ntitle).strip()
                known_db_titles.add(s_title)
                norm_t = normalize_db_title(s_title)
                if norm_t and nid and norm_t not in db_title_to_id:
                    db_title_to_id[norm_t] = str(nid)
        for c in getattr(node, "children", None) or []:
            _collect_nodes(c)

    _collect_nodes(root_node)

    joined_node_titles = "\x00" + "\x00".join(t for t in known_node_titles if t and "\x00" not in t) + "\x00"
    title_match_cache: Dict[str, bool] = {}
    db_title_match_cache: Dict[str, Optional[str]] = {}
    start_ts = time.monotonic()
    last_log_ts = start_ts
    processed_nodes = 0
    if total_nodes >= 100:
        logger.info(
            f"外部参照・未収録リンク解析を開始します "
            f"(全 {total_nodes:,} ノード, 既知ノード: {len(known_node_ids):,} 件, 既知DB: {len(known_db_ids):,} 件)"
        )

    total_unresolved = 0

    def _mark_node(node: Any) -> None:
        nonlocal total_unresolved, processed_nodes, last_log_ts
        blocks = getattr(node, "blocks", None) or []

        def _update_flags(blks: List[Dict[str, Any]]) -> None:
            for b in blks:
                if not isinstance(b, dict):
                    continue
                b_type = b.get("type")
                via_sync = bool(b.get("_via_synced_block"))
                via_suffix = " [同期ブロック経由]" if via_sync else ""

                # 1. 外部DB参照フラグの更新
                if b_type == "child_database" and b.get("is_linked_database"):
                    data_sources = b.get("data_sources") or []
                    source_name = ""
                    if data_sources and isinstance(data_sources[0], dict):
                        source_name = str(data_sources[0].get("name") or "").strip()
                    candidate_ids = []
                    for cid in (
                        b.get("database_id"),
                        b.get("id"),
                        data_sources[0].get("id") if data_sources and isinstance(data_sources[0], dict) else None,
                    ):
                        if cid:
                            candidate_ids.append(str(cid).replace("-", "").lower())
                    id_matched = any(cid in known_db_ids for cid in candidate_ids)
                    if b.get("_source_db_confirmed_by_api"):
                        # Notion API で確定済みのソース DB ID はタイトル一致で上書きしない
                        matched_db_id = None
                        title_matched = False
                    else:
                        norm_src = normalize_db_title(source_name)
                        if norm_src in db_title_to_id:
                            matched_db_id = db_title_to_id[norm_src]
                        elif norm_src in db_title_match_cache:
                            matched_db_id = db_title_match_cache[norm_src]
                        else:
                            matched_db_id = None
                            if norm_src:
                                for kt, k_id in db_title_to_id.items():
                                    if kt.endswith(norm_src) or norm_src.endswith(kt):
                                        matched_db_id = k_id
                                        break
                            db_title_match_cache[norm_src] = matched_db_id
                        title_matched = matched_db_id is not None
                    if id_matched or title_matched:
                        b.pop("_is_unresolved_external_db", None)
                        b.pop("_external_db_warning", None)
                        # ID一致していない場合のみ、タイトル一致で特定した実DB IDを補完する
                        if not id_matched and matched_db_id:
                            norm_cur_db_id = str(b.get("database_id") or "").replace("-", "").lower()
                            if not norm_cur_db_id or norm_cur_db_id not in known_db_ids:
                                b["database_id"] = matched_db_id
                            if data_sources and isinstance(data_sources[0], dict):
                                norm_ds_id = str(data_sources[0].get("id") or "").replace("-", "").lower()
                                if not norm_ds_id or norm_ds_id not in known_db_ids:
                                    data_sources[0]["id"] = matched_db_id
                    else:
                        db_id = str(b.get("database_id") or b.get("id") or "")
                        ref_disp = format_notion_external_ref(source_name, db_id)
                        b["_is_unresolved_external_db"] = True
                        b["_external_db_warning"] = (
                            f"移行対象外（ZIP未収録）の外部データベース {ref_disp} を参照しています{via_suffix}"
                        )
                elif b_type == "link_to_page" and (b.get("link_to_page") or {}).get("database_id"):
                    db_id = str((b.get("link_to_page") or {}).get("database_id") or "")
                    if db_id.replace("-", "").lower() in known_db_ids:
                        b.pop("_is_unresolved_external_db", None)
                        b.pop("_external_db_warning", None)
                    else:
                        ref_disp = format_notion_external_ref("", db_id)
                        b["_is_unresolved_external_db"] = True
                        b["_external_db_warning"] = (
                            f"移行対象外（ZIP未収録）の外部データベース {ref_disp} を参照しています{via_suffix}"
                        )

                # 2. 外部ページ参照フラグの更新 (ブロック型: child_page / link_to_page)
                if b_type == "child_page":
                    title = str((b.get("child_page") or {}).get("title") or "").strip()
                    raw_id = str(b.get("id") or "")
                    c_ids = [raw_id.replace("-", "").lower()] if _INLINE_UUID_RE.search(raw_id) else []
                    if _match_node_ref(
                        c_ids,
                        title,
                        known_node_ids,
                        known_node_titles,
                        joined_node_titles=joined_node_titles,
                        title_match_cache=title_match_cache,
                    ):
                        b.pop("_is_unresolved_external_page", None)
                        b.pop("_external_page_warning", None)
                    else:
                        ref_disp = format_notion_external_ref(title or "外部ページ", raw_id)
                        b["_is_unresolved_external_page"] = True
                        b["_external_page_warning"] = (
                            f"移行対象外（ZIP未収録）の外部ページ {ref_disp} を参照しています{via_suffix}"
                        )
                elif b_type == "link_to_page" and (b.get("link_to_page") or {}).get("page_id"):
                    page_id = str((b.get("link_to_page") or {}).get("page_id") or "")
                    if page_id.replace("-", "").lower() in known_node_ids:
                        b.pop("_is_unresolved_external_page", None)
                        b.pop("_external_page_warning", None)
                    else:
                        ref_disp = format_notion_external_ref("", page_id)
                        b["_is_unresolved_external_page"] = True
                        b["_external_page_warning"] = (
                            f"移行対象外（ZIP未収録）の外部ページリンク {ref_disp} を参照しています{via_suffix}"
                        )

                # 3. 外部ページ参照フラグの更新 (文中インラインリンク・ページメンション)
                for rt_list in _iter_block_rich_text_lists(b):
                    for rt in rt_list:
                        if not isinstance(rt, dict):
                            continue
                        href, item_page_id, plain, _ = _extract_rich_text_page_ref(rt)
                        if not is_notion_page_link_target(href, item_page_id):
                            rt.pop("_is_unresolved_external_page", None)
                            rt.pop("_external_page_warning", None)
                            continue
                        c_ids = []
                        if item_page_id:
                            c_ids.append(str(item_page_id).replace("-", "").lower())
                        if href:
                            for m in _INLINE_UUID_RE.findall(href):
                                c_ids.append(m.replace("-", "").lower())
                        if _match_node_ref(
                            c_ids,
                            plain if not c_ids else "",
                            known_node_ids,
                            known_node_titles,
                            allow_substring_title=False,
                        ):
                            rt.pop("_is_unresolved_external_page", None)
                            rt.pop("_external_page_warning", None)
                        else:
                            rt_via_sync = bool(rt.get("_via_synced_block") or via_sync)
                            rt_via_suffix = " [同期ブロック経由]" if rt_via_sync else ""
                            label = plain or href or str(item_page_id or "外部ページ")
                            rt["_is_unresolved_external_page"] = True
                            if rt_via_sync:
                                rt["_via_synced_block"] = True
                            rt["_external_page_warning"] = (
                                f"移行対象外（ZIP未収録）の外部ページ '{label}' への文中リンクを含んでいます{rt_via_suffix}"
                            )

                if b.get("children_blocks"):
                    _update_flags(b["children_blocks"])

        _update_flags(blocks)
        ext_dbs = collect_unresolved_external_dbs_from_blocks(blocks)
        ext_pages = collect_unresolved_external_pages_from_blocks(blocks)
        missing_atts = collect_missing_zip_attachments_from_blocks(blocks)
        node.unresolved_external_dbs = ext_dbs
        node.unresolved_external_pages = ext_pages
        node.missing_zip_attachments = missing_atts
        processed_nodes += 1
        if total_nodes >= 100 and (processed_nodes % 5000 == 0 or time.monotonic() - last_log_ts >= 10.0):
            now = time.monotonic()
            last_log_ts = now
            pct = (processed_nodes / total_nodes) * 100.0 if total_nodes else 100.0
            logger.info(
                f"  [外部参照解析] {processed_nodes:,}/{total_nodes:,} ({pct:.1f}%) "
                f"(経過: {now - start_ts:.1f}s)"
            )
        node_total = len(ext_dbs) + len(ext_pages) + len(missing_atts)
        if node_total > 0:
            total_unresolved += node_total
            if ext_dbs:
                logger.debug(
                    f"Unresolved external database reference detected in [{getattr(node, 'title', '')}] "
                    f"({getattr(node, 'id', '')}): {len(ext_dbs)} item(s)"
                )
            if ext_pages:
                logger.debug(
                    f"Unresolved external page reference detected in [{getattr(node, 'title', '')}] "
                    f"({getattr(node, 'id', '')}): {len(ext_pages)} item(s)"
                )
            if missing_atts:
                logger.debug(
                    f"Missing ZIP attachment detected in [{getattr(node, 'title', '')}] "
                    f"({getattr(node, 'id', '')}): {len(missing_atts)} item(s)"
                )
        for c in getattr(node, "children", None) or []:
            _mark_node(c)

    _mark_node(root_node)
    if total_nodes >= 100:
        logger.info(
            f"外部参照・未収録リンク解析完了: {processed_nodes:,}/{total_nodes:,} ノード "
            f"(未解決参照: {total_unresolved:,} 件, 経過: {time.monotonic() - start_ts:.1f}s)"
        )
    return total_unresolved


def mark_unresolved_external_dbs(root_node: Any) -> int:
    """後方互換エイリアス: PageNodeツリー全体の未解決参照（外部DB/外部ページ/ZIP欠落添付）を走査・マーキングする。"""
    return mark_unresolved_external_references(root_node)


def get_node_unresolved_external_dbs(node: Any) -> List[Dict[str, Any]]:
    """PageNodeに記録された未解決の外部データベース参照一覧を取得する。"""
    recorded = getattr(node, "unresolved_external_dbs", None)
    if recorded:
        return list(recorded)
    return collect_unresolved_external_dbs_from_blocks(getattr(node, "blocks", None) or [])


class NotionExtractor:
    def __init__(self, token: str, rate_limiter: Optional[NotionRateLimiter] = None):
        self.token = token
        self.rate_limiter = rate_limiter
        self._views_session: Optional[requests.Session] = None
        self.notion = Client(auth=token, notion_version="2022-06-28")

    def close(self) -> None:
        """内部 HTTP クライアント（httpx / requests.Session）を安全にクローズする。"""
        notion_cli = getattr(self, "notion", None)
        if notion_cli is not None:
            for attr in ("close",):
                fn = getattr(notion_cli, attr, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass
            inner = getattr(notion_cli, "client", None)
            if inner is not None and callable(getattr(inner, "close", None)):
                try:
                    inner.close()
                except Exception:
                    pass
        if self._views_session is not None:
            try:
                self._views_session.close()
            except Exception:
                pass
            self._views_session = None

    def _call(self, fn, max_retries: int = 4, base_delay: float = 1.0):
        return _retry_notion_call(
            fn,
            max_retries=max_retries,
            base_delay=base_delay,
            rate_limiter=getattr(self, "rate_limiter", None),
        )

    def _views_get(self, url: str, headers: Dict[str, str], timeout: int = 15, action_desc: str = "", max_retries: int = 4):
        """Views API 向け GET（共有レートリミット・429 Retry-After・5xx/一時例外リトライ・Session 再利用）。"""
        use_session = (
            isinstance(getattr(requests, "Session", None), type)
            and not hasattr(requests.get, "assert_called")
        )
        transient_errs = (
            requests.exceptions.SSLError,
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
        )
        rl = getattr(self, "rate_limiter", None)
        for attempt in range(max_retries):
            if rl is not None:
                rl.wait()
            try:
                def _do_get():
                    if use_session:
                        if self._views_session is None:
                            self._views_session = requests.Session()
                        return self._views_session.get(url, headers=headers, timeout=timeout)
                    return requests.get(url, headers=headers, timeout=timeout)

                resp = execute_with_dns_recovery(
                    _do_get,
                    action_desc=action_desc or f"Notion views GET {url}",
                    sleep_fn=time.sleep,
                    monotonic_fn=time.monotonic,
                    logger_obj=logger,
                )
            except transient_errs as e:
                if isinstance(e, requests.exceptions.SSLError) and self._views_session is not None:
                    try:
                        self._views_session.close()
                    except Exception:
                        pass
                    self._views_session = None
                if attempt < max_retries - 1:
                    wait_s = min(15.0, float(2 ** attempt) + 0.5)
                    logger.warning(
                        f"[{type(e).__name__}] Retrying {action_desc or url} (attempt {attempt + 1}/{max_retries}) "
                        f"after {wait_s:.1f}s: {e}"
                    )
                    time.sleep(wait_s)
                    continue
                raise

            status = getattr(resp, "status_code", 0)
            if status in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                default_wait = min(15.0, float(2 ** attempt) + 0.5)
                is_429 = status == 429
                wait_s = _extract_retry_after_seconds(resp, default_wait) if is_429 else default_wait
                if is_429 and rl is not None:
                    rl.record_rate_limit(wait_s)
                logger.warning(
                    f"[HTTP {status}] Retrying {action_desc or url} (attempt {attempt + 1}/{max_retries}) "
                    f"after {wait_s:.1f}s"
                )
                time.sleep(wait_s)
                continue
            return resp

    def extract_tree(self, root_page_id: str, recursive_children: bool = True) -> PageNode:
        """指定されたルートページから配下の全ページ・ブロック・DBを再帰的に抽出する。"""
        logger.info(f"Extracting Notion page: {root_page_id}")
        page_info = self._call(lambda: self.notion.pages.retrieve(page_id=root_page_id))
        title = self._get_page_title(page_info)
        url = page_info.get("url")

        from src.icon_mapper import resolve_notion_icon_to_emoji

        icon_obj = page_info.get("icon") or {}
        icon_emoji = resolve_notion_icon_to_emoji(icon_obj)
        cover_obj = page_info.get("cover")

        root_node = PageNode(
            id=root_page_id,
            title=title,
            node_type="page",
            icon=icon_emoji,
            cover=cover_obj,
            url=url,
            created_time=page_info.get("created_time"),
            created_by=page_info.get("created_by"),
            last_edited_time=page_info.get("last_edited_time"),
            last_edited_by=page_info.get("last_edited_by"),
        )
        if cover_obj:
            root_node._cover_filename = f"cover_{root_page_id.replace('-', '')[:8]}.jpg"

        # ページ最上位コメントの抽出
        try:
            c_res = self._call(lambda: self.notion.comments.list(block_id=root_page_id))
            root_node.comments = c_res.get("results", [])
            if root_node.comments:
                logger.info(f"  Extracted {len(root_node.comments)} top-level comments for page [{title}]")
        except Exception as e:
            logger.debug(f"  Could not extract comments for page {root_page_id}: {e}")

        # ブロックツリーと子ページの抽出
        root_node.blocks, root_node.children = self._extract_blocks_and_children(
            root_page_id,
            recursive_children=recursive_children,
        )
        return root_node

    def extract_single_page(self, page_id: str) -> PageNode:
        """単一ページ（子ページ/子DBへの再帰なし）を API から抽出する（差分移行用）。"""
        return self.extract_tree(page_id, recursive_children=False)

    def _get_page_title(self, page_info: Dict[str, Any]) -> str:
        props = page_info.get("properties", {})
        for _, prop in props.items():
            if prop.get("type") == "title":
                title_list = prop.get("title", [])
                if title_list:
                    return "".join(t.get("plain_text", "") for t in title_list)
        return "Untitled Page"

    def _get_db_title(self, db_info: Dict[str, Any]) -> str:
        title_list = db_info.get("title", [])
        if title_list:
            return "".join(t.get("plain_text", "") for t in title_list)
        return "Untitled Database"

    def _populate_linked_database_block(self, b: Dict[str, Any], db_id: str) -> bool:
        """2025-09-03 Views API でリンクドDBのリンク先・ビュー定義を取得し、ブロックに付与する。"""
        try:
            headers_v2 = {
                "Authorization": f"Bearer {self.token}",
                "Notion-Version": "2025-09-03",
                "Content-Type": "application/json",
            }
            db_meta_res = self._views_get(
                f"https://api.notion.com/v1/databases/{db_id}",
                headers=headers_v2,
                timeout=15,
                action_desc=f"Notion database meta({db_id})",
            )
            if db_meta_res.ok:
                db_meta = db_meta_res.json()
                data_sources = db_meta.get("data_sources", [])
                views_info = []
                v_res = self._views_get(
                    f"https://api.notion.com/v1/views?database_id={db_id}",
                    headers=headers_v2,
                    timeout=15,
                    action_desc=f"Notion views list({db_id})",
                )
                if v_res.ok:
                    for v in v_res.json().get("results", []):
                        vid = v["id"]
                        v_detail = self._views_get(
                            f"https://api.notion.com/v1/views/{vid}",
                            headers=headers_v2,
                            timeout=15,
                            action_desc=f"Notion view detail({vid})",
                        )
                        if v_detail.ok:
                            vd = v_detail.json()
                            views_info.append({
                                "name": vd.get("name"),
                                "type": vd.get("type"),
                                "filter": vd.get("filter"),
                                "configuration": vd.get("configuration", {}),
                            })
                b["is_linked_database"] = True
                b["data_sources"] = data_sources
                b["views"] = views_info
                src_name = data_sources[0].get("name") if data_sources else "Unknown"
                logger.info(f"  Extracted linked view pointing to: [{src_name}] (Views: {[v['name'] for v in views_info]})")
                return True
        except Exception as le:
            logger.warning(f"Error inspecting linked view {db_id}: {le}")
        return False

    def _extract_blocks_and_children(
        self,
        block_id: str,
        visited_synced: Optional[Set[str]] = None,
        recursive_children: bool = True,
    ):
        """ブロック直下の子ブロック群をページネーション対応で全件取得し、
        child_page / child_database を子ノードとして再帰抽出する。"""
        if visited_synced is None:
            visited_synced = set()
        blocks = []
        child_nodes: List[PageNode] = []

        cursor = None
        while True:
            res = self._call(lambda: self.notion.blocks.children.list(block_id=block_id, start_cursor=cursor, page_size=100))
            results = res.get("results", [])

            for b in results:
                b_type = b.get("type")

                if b_type == "child_page":
                    # 子ページを発見
                    child_id = b["id"]
                    child_title = b.get("child_page", {}).get("title", "Untitled Page")
                    if recursive_children:
                        logger.info(f"  Found child page: [{child_title}] ({child_id})")
                        child_node = self.extract_tree(child_id, recursive_children=True)
                        child_nodes.append(child_node)
                    # 本文内のリンクブロックとしても保持する
                    blocks.append(b)

                elif b_type == "child_database":
                    db_id = b["id"]
                    if not recursive_children:
                        # extract_single_page 等の単一ページ抽出でも、通常DBのタイトル補完および
                        # リンクドDBの Views API 情報取得は行う（行レコードの再帰抽出のみスキップ）
                        try:
                            db_info = self._call(lambda: self.notion.databases.retrieve(database_id=db_id))
                            b["database_title"] = self._get_db_title(db_info)
                        except Exception as e:
                            err_l = str(e).lower()
                            code_val = str(getattr(getattr(e, "code", None), "value", getattr(e, "code", "")) or "").strip().lower()
                            if "linked database" in err_l:
                                logger.info(f"  Detected linked database view (single-page): ({db_id})")
                                self._populate_linked_database_block(b, db_id)
                            elif code_val == "validation_error" or "validation_error" in err_l or "chart" in err_l:
                                logger.info(f"  Skipping non-retrievable child_database/view block (single-page): ({db_id}) - {e}")
                                self._populate_linked_database_block(b, db_id)
                            else:
                                logger.warning(f"Error retrieving database metadata {db_id}: {e}")
                        blocks.append(b)
                        continue
                    try:
                        # 1. 通常のデータベース取得を試行 (2022-06-28)
                        db_node = self._extract_database(db_id)
                        child_nodes.append(db_node)
                        b["database_title"] = db_node.title
                        blocks.append(b)
                        logger.info(f"  Found and extracted regular database: [{db_node.title}] ({db_id})")
                    except Exception as e:
                        # 2. "linked database" の場合、2025-09-03 Views APIでリンク先とビュー定義を抽出
                        err_str = str(e)
                        if "linked database" in err_str.lower():
                            logger.info(f"  Detected linked database view: ({db_id})")
                            if self._populate_linked_database_block(b, db_id):
                                blocks.append(b)
                        elif _is_non_retryable_notion_error(e) and ("validation" in err_str.lower() or "chart" in err_str.lower() or str(getattr(getattr(e, "code", None), "value", getattr(e, "code", "")) or "").strip().lower() == "validation_error"):
                            logger.info(f"  Detected non-retrievable child_database/view block: ({db_id}) - {e}")
                            if self._populate_linked_database_block(b, db_id):
                                blocks.append(b)
                        else:
                            logger.warning(f"Error extracting database {db_id}: {e}")

                elif b_type == "synced_block":
                    # 同期ブロック: 元ブロックの参照(synced_from)がある場合は同期元ブロックから子要素を取得
                    synced_data = b.get("synced_block") or {}
                    synced_from = synced_data.get("synced_from")
                    target_id = synced_from.get("block_id") if synced_from else b["id"]

                    if target_id not in visited_synced:
                        new_visited = set(visited_synced)
                        new_visited.add(target_id)
                        nested_blocks, nested_children = self._extract_blocks_and_children(
                            target_id, new_visited, recursive_children=recursive_children
                        )
                        b["children_blocks"] = nested_blocks
                        child_nodes.extend(nested_children)
                    else:
                        logger.warning(f"Circular synced_block reference detected for {target_id}")
                        b["children_blocks"] = []
                    blocks.append(b)

                else:
                    # 通常のブロック
                    # ネストされたブロック（toggle, bulleted_list等）があれば再帰的に取得
                    if b.get("has_children"):
                        nested_blocks, nested_children = self._extract_blocks_and_children(
                            b["id"], visited_synced, recursive_children=recursive_children
                        )
                        b["children_blocks"] = nested_blocks
                        child_nodes.extend(nested_children)
                    normalize_notion_block(b)
                    blocks.append(b)

            if not res.get("has_more"):
                break
            cursor = res.get("next_cursor")

        return blocks, child_nodes

    def _extract_database(self, db_id: str) -> PageNode:
        """データベースのメタデータと全レコード（各レコードのプロパティおよび本文）を抽出する。"""
        db_info = self._call(lambda: self.notion.databases.retrieve(database_id=db_id))
        title = self._get_db_title(db_info)
        schema = db_info.get("properties", {})

        from src.icon_mapper import resolve_notion_icon_to_emoji

        db_icon_obj = db_info.get("icon") or {}
        db_icon = resolve_notion_icon_to_emoji(db_icon_obj)

        db_node = PageNode(
            id=db_id,
            title=title,
            node_type="database",
            icon=db_icon,
            url=db_info.get("url"),
            properties={"schema": schema},
            created_time=db_info.get("created_time"),
            created_by=db_info.get("created_by"),
            last_edited_time=db_info.get("last_edited_time"),
            last_edited_by=db_info.get("last_edited_by"),
        )

        # 全レコードを取得 (クエリ)
        cursor = None
        while True:
            query_kwargs = {"page_size": 100}
            if cursor:
                query_kwargs["start_cursor"] = cursor
            res = self._call(lambda: self.notion.request(path=f"databases/{db_id}/query", method="POST", body=query_kwargs))
            results = res.get("results", [])

            for row in results:
                row_id = row["id"]
                row_title = self._get_page_title(row)
                row_props = self._parse_row_properties(row.get("properties", {}))

                # レコード内のブロックを取得
                row_blocks, row_children = self._extract_blocks_and_children(row_id)

                row_icon_obj = row.get("icon") or {}
                row_icon = resolve_notion_icon_to_emoji(row_icon_obj)

                row_node = PageNode(
                    id=row_id,
                    title=row_title,
                    node_type="database_row",
                    icon=row_icon,
                    url=row.get("url"),
                    properties=row_props,
                    blocks=row_blocks,
                    children=row_children,
                    created_time=row.get("created_time"),
                    created_by=row.get("created_by"),
                    last_edited_time=row.get("last_edited_time"),
                    last_edited_by=row.get("last_edited_by"),
                )
                db_node.children.append(row_node)

            if not res.get("has_more"):
                break
            cursor = res.get("next_cursor")

        logger.info(f"  Extracted database [{title}] with {len(db_node.children)} rows.")
        return db_node

    def extract_database_rows_for_delta(self, db_id: str) -> PageNode:
        """
        DB差分更新用に、データベースのスキーマと全行プロパティのみを高速抽出する。
        各行の本文ブロック (/v1/blocks/{row_id}/children) は一切取得しないため、API呼び出し数を大幅に削減する。
        """
        db_info = self._call(lambda: self.notion.databases.retrieve(database_id=db_id))
        title = self._get_db_title(db_info)
        schema = db_info.get("properties", {})

        db_node = PageNode(
            id=db_id,
            title=title,
            node_type="database",
            url=db_info.get("url"),
            properties={"schema": schema},
            last_edited_time=db_info.get("last_edited_time"),
        )

        cursor = None
        while True:
            query_kwargs: Dict[str, Any] = {"page_size": 100}
            if cursor:
                query_kwargs["start_cursor"] = cursor
            res = self._call(lambda: self.notion.request(path=f"databases/{db_id}/query", method="POST", body=query_kwargs))
            for row in res.get("results", []):
                row_id = row["id"]
                row_title = self._get_page_title(row)
                row_props = self._parse_row_properties(row.get("properties", {}))
                db_node.children.append(
                    PageNode(
                        id=row_id,
                        title=row_title,
                        node_type="database_row",
                        url=row.get("url"),
                        properties=row_props,
                        last_edited_time=row.get("last_edited_time"),
                    )
                )
            if not res.get("has_more"):
                break
            cursor = res.get("next_cursor")

        logger.info(f"  Extracted database [{title}] metadata/rows for delta ({len(db_node.children)} rows, 0 row-block calls).")
        return db_node

    def probe_database_for_triage(self, db_id: str, max_probe_rows: int = 101) -> Dict[str, Any]:
        """
        新規DBトリアージ用に、行本文ブロックを取得せずスキーマ列数・行数（上限打ち切り）・
        relation列有無・リッチビュー有無（/v1/views）を軽量取得する。
        """
        from src.db_triage import views_config_has_rich_views

        db_info = self._call(lambda: self.notion.databases.retrieve(database_id=db_id))
        title = self._get_db_title(db_info)
        schema = db_info.get("properties") or {}
        col_count = len(schema) if isinstance(schema, dict) else 0
        has_relation = bool(
            isinstance(schema, dict)
            and any(isinstance(p, dict) and p.get("type") == "relation" for p in schema.values())
        )
        url = str(db_info.get("url") or "")

        row_count = 0
        capped = False
        cursor = None
        while True:
            page_size = min(100, max(1, max_probe_rows - row_count))
            query_kwargs: Dict[str, Any] = {"page_size": page_size}
            if cursor:
                query_kwargs["start_cursor"] = cursor
            res = self._call(
                lambda: self.notion.request(path=f"databases/{db_id}/query", method="POST", body=query_kwargs)
            )
            results = res.get("results") or []
            row_count += len(results)
            if row_count >= max_probe_rows:
                capped = True
                break
            if not res.get("has_more") or not res.get("next_cursor"):
                break
            cursor = res.get("next_cursor")

        # Views API (Notion-Version: 2025-09-03) でリッチビュー有無を軽量確認
        has_rich_views = False
        views_checked = False
        if self.token:
            try:
                headers_v2 = {
                    "Authorization": f"Bearer {self.token}",
                    "Notion-Version": "2025-09-03",
                    "Content-Type": "application/json",
                }
                res_v = self._views_get(
                    f"https://api.notion.com/v1/views?database_id={db_id}",
                    headers=headers_v2,
                    timeout=15,
                    action_desc=f"Notion triage views list({db_id})",
                )
                if getattr(res_v, "status_code", 0) == 200:
                    raw_views = (res_v.json() or {}).get("results") or []
                    views_checked = True
                    # 一覧で型が分かる場合も含め、必要時のみ各ビュー詳細を取得
                    views_cfg: List[Dict[str, Any]] = []
                    for v in raw_views:
                        if not isinstance(v, dict):
                            continue
                        if v.get("type") or v.get("filter") or v.get("quick_filters") or v.get("configuration"):
                            views_cfg.append(v)
                        vid = v.get("id")
                        if vid:
                            v_det = self._views_get(
                                f"https://api.notion.com/v1/views/{vid}",
                                headers=headers_v2,
                                timeout=15,
                                action_desc=f"Notion triage view detail({vid})",
                            )
                            if getattr(v_det, "ok", False):
                                vd = v_det.json() or {}
                                if isinstance(vd, dict):
                                    views_cfg.append(vd)
                    has_rich_views = views_config_has_rich_views(views_cfg)
            except Exception as e:
                logger.debug(f"  Views API check skipped for triage DB {db_id}: {e}")

        return {
            "title": title,
            "url": url,
            "col_count": col_count,
            "total_rows": row_count,
            "row_count_capped": capped,
            "has_relation": has_relation,
            "has_rich_views": has_rich_views,
            "views_checked": views_checked,
        }

    def _parse_row_properties(self, props: Dict[str, Any]) -> Dict[str, Any]:
        """Notionレコードのプロパティを型情報や色情報を含めた辞書形式に整理する。"""
        parsed = {}
        for name, p in props.items():
            p_type = p.get("type")
            if p_type == "title":
                val = "".join(t.get("plain_text", "") for t in p.get("title", []))
                parsed[name] = {"type": "title", "value": val}
            elif p_type == "rich_text":
                val = "".join(t.get("plain_text", "") for t in p.get("rich_text", []))
                parsed[name] = {"type": "rich_text", "value": val}
            elif p_type in ("select", "status"):
                opt = p.get(p_type)
                if opt:
                    parsed[name] = {
                        "type": p_type,
                        "value": opt.get("name", ""),
                        "color": opt.get("color", "default"),
                    }
                else:
                    parsed[name] = {"type": p_type, "value": None, "color": "default"}
            elif p_type == "multi_select":
                items = [
                    {"value": opt.get("name", ""), "color": opt.get("color", "default")}
                    for opt in p.get("multi_select", [])
                ]
                parsed[name] = {"type": "multi_select", "items": items}
            elif p_type == "date":
                dt = p.get("date")
                if dt:
                    parsed[name] = {
                        "type": "date",
                        "start": dt.get("start"),
                        "end": dt.get("end"),
                        "time_zone": dt.get("time_zone"),
                    }
                else:
                    parsed[name] = {"type": "date", "start": None, "end": None}
            elif p_type == "checkbox":
                parsed[name] = {"type": "checkbox", "value": p.get("checkbox", False)}
            elif p_type == "url":
                parsed[name] = {"type": "url", "value": p.get("url")}
            elif p_type == "number":
                parsed[name] = {"type": "number", "value": p.get("number")}
            elif p_type == "email":
                parsed[name] = {"type": "email", "value": p.get("email")}
            elif p_type == "phone_number":
                parsed[name] = {"type": "phone_number", "value": p.get("phone_number")}
            elif p_type == "people":
                people_list = [
                    {"id": u.get("id"), "name": u.get("name", "Unknown User")}
                    for u in p.get("people", [])
                ]
                parsed[name] = {"type": "people", "users": people_list}
            elif p_type == "relation":
                relations = [{"id": r.get("id")} for r in p.get("relation", [])]
                parsed[name] = {"type": "relation", "relations": relations}
            elif p_type == "rollup":
                rollup_data = p.get("rollup", {})
                r_type = rollup_data.get("type")
                if r_type == "array":
                    items = []
                    for item in rollup_data.get("array", []):
                        sub_type = item.get("type")
                        if sub_type in ("select", "status"):
                            opt = item.get(sub_type, {})
                            items.append({
                                "type": sub_type,
                                "value": opt.get("name"),
                                "color": opt.get("color", "default"),
                            })
                        elif sub_type == "title":
                            val = "".join(t.get("plain_text", "") for t in item.get("title", []))
                            items.append({"type": "title", "value": val})
                        elif sub_type == "number":
                            items.append({"type": "number", "value": item.get("number")})
                        elif sub_type == "date":
                            dt = item.get("date", {})
                            items.append({"type": "date", "start": dt.get("start") if dt else None})
                        else:
                            items.append({"type": sub_type, "value": str(item.get(sub_type, ""))})
                    parsed[name] = {"type": "rollup", "rollup_type": "array", "items": items}
                elif r_type == "number":
                    parsed[name] = {"type": "rollup", "rollup_type": "number", "value": rollup_data.get("number")}
                elif r_type == "date":
                    dt = rollup_data.get("date", {})
                    parsed[name] = {"type": "rollup", "rollup_type": "date", "start": dt.get("start") if dt else None}
                else:
                    parsed[name] = {"type": "rollup", "rollup_type": r_type, "value": str(rollup_data.get(r_type, ""))}
            elif p_type == "formula":
                form_data = p.get("formula", {})
                f_type = form_data.get("type", "string")
                val = form_data.get(f_type)
                parsed[name] = {"type": "formula", "value": val}
            elif p_type == "unique_id":
                uid_data = p.get("unique_id") or {}
                prefix = str(uid_data.get("prefix") or "").strip()
                num = uid_data.get("number")
                if prefix and num is not None:
                    uid_val = f"{prefix}-{num}"
                elif num is not None:
                    uid_val = str(num)
                else:
                    uid_val = ""
                parsed[name] = {"type": "unique_id", "value": uid_val}
            else:
                raw_val = p.get(p_type)
                parsed[name] = {"type": p_type or "unknown", "value": str(raw_val) if raw_val is not None else ""}
        return parsed


def is_individual_child_pages_database(
    db_node: Any,
    individual_db_child_threshold: int = 0,
) -> bool:
    """--individual-db-child-threshold 指定時、本文あり子ページ数が閾値以下(0件超)なら個別子ページ(従来方式)にするか判定する。"""
    if not individual_db_child_threshold or int(individual_db_child_threshold) <= 0:
        return False
    db_stats = analyze_database_child_page_stats(db_node)
    return bool(
        db_stats["total_rows"] > 0
        and 0 < db_stats["body_rows"] <= int(individual_db_child_threshold)
    )


def find_subtree_with_parent(root_node: Any, target_query: str) -> Tuple[Any, Optional[Any]]:
    """ツリー内から ID（または一意なタイトル）でサブツリーのルートノードとZIP上の親ノードを検索して返す。"""
    if not root_node:
        raise ValueError("Root node is empty.")
    q = (target_query or "").strip()
    if not q:
        raise ValueError("Subtree query is empty.")
    norm_q = normalize_notion_id(q)

    id_matches: List[Tuple[Any, Optional[Any]]] = []
    title_matches: List[Tuple[Any, Optional[Any]]] = []

    def _walk(n: Any, parent: Optional[Any]) -> None:
        nid = getattr(n, "id", "") or ""
        norm_n = normalize_notion_id(nid)
        if (norm_q and norm_n == norm_q) or nid == q:
            id_matches.append((n, parent))
        elif (getattr(n, "title", "") or "").strip() == q:
            title_matches.append((n, parent))
        for c in (getattr(n, "children", None) or []):
            _walk(c, n)

    _walk(root_node, None)
    if id_matches:
        return id_matches[0]
    if len(title_matches) == 1:
        return title_matches[0]
    if len(title_matches) > 1:
        ids = ", ".join(str(getattr(m, "id", "")) for m, _ in title_matches[:5])
        raise ValueError(f"サブツリー指定 '{q}' に複数ページが一致しました ({len(title_matches)} 件: {ids})。IDで指定してください。")
    raise ValueError(f"指定されたサブツリー '{q}' がツリー内に見つかりません。")


def normalize_subtree_queries(raw_queries: Any) -> List[str]:
    """--subtree-id の入力（単一文字列 / リスト / カンマ区切り）を重複除去済みのクエリリストへ正規化する。"""
    if not raw_queries:
        return []
    items = [raw_queries] if isinstance(raw_queries, str) else list(raw_queries)
    out: List[str] = []
    seen: Set[str] = set()
    for item in items:
        if item is None:
            continue
        for part in str(item).split(","):
            q = part.strip()
            if not q:
                continue
            norm = normalize_notion_id(q)
            key = norm if len(norm) == 32 else q
            if key not in seen:
                seen.add(key)
                out.append(q)
    return out


def _is_descendant_node(ancestor: Any, target: Any) -> bool:
    """target が ancestor の配下（子孫）に含まれるかを返す。"""
    target_id = normalize_notion_id(getattr(target, "id", "") or "")
    for ch in (getattr(ancestor, "children", None) or []):
        if ch is target:
            return True
        ch_id = normalize_notion_id(getattr(ch, "id", "") or "")
        if target_id and ch_id == target_id:
            return True
        if _is_descendant_node(ch, target):
            return True
    return False


def extract_subtrees_container(root_node: Any, queries: List[str]) -> Tuple[Any, Optional[Any]]:
    """
    1件または複数件のサブツリー指定から (対象ツリー, 単一指定時の親ノード) を返す。
    複数サブツリーが抽出された場合は _is_virtual_container=True の仮想コンテナを返し、
    各サブツリーのルートに _subtree_parent_node を付与する。
    """
    if not queries:
        raise ValueError("Subtree query list is empty.")
    matched: List[Tuple[Any, Optional[Any]]] = []
    seen_ids: Set[str] = set()
    for q in queries:
        node, parent = find_subtree_with_parent(root_node, q)
        if parent is not None and (
            getattr(parent, "_is_virtual_container", False)
            or getattr(parent, "id", None) == "multi_block_root_page"
        ):
            parent = None
        nid = normalize_notion_id(getattr(node, "id", "") or "") or str(id(node))
        if nid in seen_ids:
            continue
        seen_ids.add(nid)
        matched.append((node, parent))

    # 親子関係が重複している場合は親側のみを残す（子孫は親サブツリーに含まれるため）
    filtered: List[Tuple[Any, Optional[Any]]] = []
    for i, (n_i, p_i) in enumerate(matched):
        covered = False
        for j, (n_j, _) in enumerate(matched):
            if i != j and _is_descendant_node(n_j, n_i):
                covered = True
                break
        if not covered:
            filtered.append((n_i, p_i))

    if len(filtered) == 1:
        return filtered[0]

    sub_nodes: List[Any] = []
    for n, p in filtered:
        setattr(n, "_subtree_parent_node", p)
        sub_nodes.append(n)

    container = PageNode(
        id="__virtual_subtree_container__",
        title="(複数サブツリー統合)",
        node_type="page",
        children=sub_nodes,
    )
    setattr(container, "_is_virtual_container", True)
    return container, None


def find_subtree_node(root_node: Any, target_query: str) -> Any:
    """ツリー内から ID（または一意なタイトル）でサブツリーのルートノードを検索して返す。"""
    node, _parent = find_subtree_with_parent(root_node, target_query)
    return node


def subtree_contains_database(node: Any) -> bool:
    """ノード自身または子孫に database ノード（または非リンク child_database）が含まれるかを返す。"""
    if not node:
        return False
    if getattr(node, "node_type", "") == "database":
        return True
    for b in (getattr(node, "blocks", None) or []):
        if isinstance(b, dict) and b.get("type") == "child_database" and not b.get("is_linked_database"):
            return True
    return any(subtree_contains_database(c) for c in (getattr(node, "children", None) or []))


def count_subtree_blocks(node: Any) -> int:
    """ノード自身および全子孫のブロック総数を返す。"""
    if not node:
        return 0
    total = len(getattr(node, "blocks", None) or [])
    for c in (getattr(node, "children", None) or []):
        total += count_subtree_blocks(c)
    return total


def is_aggregatable_row_subpage(node: Any, max_blocks: int = 50) -> bool:
    """
    DBレコード配下の子ページが集約対象（小規模かつ配下にDB定義を含まない）かどうかを判定する。
    """
    if not node or getattr(node, "node_type", "") != "page":
        return False
    if subtree_contains_database(node):
        return False
    if max_blocks > 0 and count_subtree_blocks(node) > max_blocks:
        return False
    return True


def count_migratable_nodes(
    root_node: Any,
    individual_db_child_threshold: int = 0,
    db_mode_overrides: Optional[Dict[str, str]] = None,
    aggregate_row_subpages: bool = False,
    row_subpage_max_blocks: int = 50,
    skip_notion_ids: Optional[Set[str]] = None,
) -> int:
    """Confluence上で実際に作成・移行されるノード数（ダッシュボード母数と一致）を算出する。"""
    if not root_node:
        return 0
    norm_skip_ids = {normalize_notion_id(x) for x in (skip_notion_ids or ()) if x}

    def _get_db_override(n: Any) -> Optional[str]:
        if not db_mode_overrides:
            return None
        nid = normalize_notion_id(getattr(n, "id", "") or "")
        return db_mode_overrides.get(nid) or db_mode_overrides.get(getattr(n, "id", "") or "")

    def _count(n: Any, under_row: bool = False) -> int:
        if getattr(n, "_is_virtual_container", False):
            return sum(_count(c, under_row=False) for c in (getattr(n, "children", None) or []))
        ntype = getattr(n, "node_type", "")
        nid_norm = normalize_notion_id(getattr(n, "id", "") or "")
        if norm_skip_ids and nid_norm and nid_norm in norm_skip_ids:
            if ntype == "database":
                override_mode = _get_db_override(n)
                if override_mode in ("skip", "consolidate"):
                    return 0
                db_stats = analyze_database_child_page_stats(n)
                if db_stats["skip_child_pages"]:
                    return 0
                if override_mode == "individual" or (
                    override_mode is None
                    and is_individual_child_pages_database(
                        n,
                        individual_db_child_threshold=individual_db_child_threshold,
                    )
                ):
                    return sum(_count(c, under_row=True) for c in (getattr(n, "children", None) or []))
                # 既に移行済みの aggregated DB: 本文なしを含む database_row 自体はページ化されないためスキップし、配下の未移行子ノードのみ集計
                nested_unmigrated = 0
                for c in (getattr(n, "children", None) or []):
                    if is_empty_database_row(c):
                        continue
                    c_norm = normalize_notion_id(getattr(c, "id", "") or "")
                    subpages_done = f"{c_norm}__subpages" in norm_skip_ids
                    has_unmigrated_agg_sub = False
                    for sub in (getattr(c, "children", None) or []):
                        if aggregate_row_subpages and is_aggregatable_row_subpage(sub, max_blocks=row_subpage_max_blocks):
                            sub_norm = normalize_notion_id(getattr(sub, "id", "") or "")
                            if not subpages_done and sub_norm not in norm_skip_ids:
                                has_unmigrated_agg_sub = True
                        else:
                            nested_unmigrated += _count(sub, under_row=False)
                    if has_unmigrated_agg_sub:
                        nested_unmigrated += 1
                return nested_unmigrated
            if ntype == "database_row" and aggregate_row_subpages:
                subpages_done = f"{nid_norm}__subpages" in norm_skip_ids
                has_unmigrated_agg_sub = False
                rem_count = 0
                for c in (getattr(n, "children", None) or []):
                    if is_aggregatable_row_subpage(c, max_blocks=row_subpage_max_blocks):
                        c_norm = normalize_notion_id(getattr(c, "id", "") or "")
                        if not subpages_done and c_norm not in norm_skip_ids:
                            has_unmigrated_agg_sub = True
                    else:
                        rem_count += _count(c, under_row=False)
                return (1 if has_unmigrated_agg_sub else 0) + rem_count
            return sum(_count(c, under_row=(ntype == "database_row")) for c in (getattr(n, "children", None) or []))
        if ntype == "database_row" and is_empty_database_row(n):
            return 0
        if under_row and aggregate_row_subpages and is_aggregatable_row_subpage(n, max_blocks=row_subpage_max_blocks):
            return 0
        if ntype == "database":
            override_mode = _get_db_override(n)
            if override_mode in ("skip", "consolidate"):
                return 0
            db_stats = analyze_database_child_page_stats(n)
            if db_stats["skip_child_pages"]:
                return 1
            if override_mode == "individual" or (
                override_mode is None
                and is_individual_child_pages_database(
                    n,
                    individual_db_child_threshold=individual_db_child_threshold,
                )
            ):
                return 1 + sum(_count(c, under_row=(getattr(c, "node_type", "") == "database_row")) for c in (getattr(n, "children", None) or []))
            # aggregated: 本体1枚 + 集約詳細ページ(上限で分割) + レコードごとの子ページ集約ページ(+1) + 集約対象外ネスト子ページ/DB
            detail_page_count = max(1, math.ceil(db_stats["body_rows"] / AGGREGATED_DETAIL_MAX_ROWS_PER_PAGE))
            nested_count = 0
            for c in (getattr(n, "children", None) or []):
                if is_empty_database_row(c):
                    continue
                row_children = getattr(c, "children", None) or []
                has_agg_sub = False
                for sub in row_children:
                    if aggregate_row_subpages and is_aggregatable_row_subpage(sub, max_blocks=row_subpage_max_blocks):
                        has_agg_sub = True
                    else:
                        nested_count += _count(sub, under_row=False)
                if has_agg_sub:
                    nested_count += 1
            return 1 + detail_page_count + nested_count
        if ntype == "database_row" and aggregate_row_subpages:
            has_agg_sub = False
            rem_count = 0
            for c in (getattr(n, "children", None) or []):
                if is_aggregatable_row_subpage(c, max_blocks=row_subpage_max_blocks):
                    has_agg_sub = True
                else:
                    rem_count += _count(c, under_row=False)
            return 1 + (1 if has_agg_sub else 0) + rem_count
        return 1 + sum(_count(c, under_row=under_row) for c in (getattr(n, "children", None) or []))

    return _count(root_node)
