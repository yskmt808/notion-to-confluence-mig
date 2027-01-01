"""
Notion のブロック・リッチテキスト・データベース情報を
Confluence Storage Format (XHTML) に変換するモジュール。
"""

import os
import re
import html
import math
import hashlib
import logging
import threading
import unicodedata
import urllib.parse
import datetime
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from src.extractor import (
    PageNode,
    classify_external_app_url,
    extract_block_url,
    is_broken_or_placeholder_url,
    is_empty_database_row,
    is_external_embed_webpage_url,
    is_substanceless_unsupported_block,
    normalize_db_title,
)
from src.registry import extract_space_key_from_url
from src.user_mapper import DELETED_USER_LABEL, resolve_fallback_user_label

logger = logging.getLogger(__name__)


def resolve_target_space_key(target_info: Optional[Dict[str, Any]]) -> str:
    """レジストリ/移行マップエントリからリンク先 Confluence スペースキーを解決する。"""
    if not isinstance(target_info, dict):
        return ""
    sk = str(target_info.get("space_key") or "").strip()
    if sk:
        return sk
    return (
        extract_space_key_from_url(target_info.get("web_url") or target_info.get("url"))
        or extract_space_key_from_url(target_info.get("aggregated_detail_page_url"))
    )


def should_use_inline_card_for_link(
    label: Optional[str],
    target_title: Optional[str],
    *,
    is_in_page_link: bool = False,
) -> bool:
    """
    ページ間リンクに ac:card-appearance="inline" を付与すべきかを判定する。
    - 自ページ内リンク / アンカー付きリンクは False（アンカー・表示名を維持）
    - 表示名が空 / URL そのまま / リンク先ページ名と一致（NFC + casefold）なら True（プレビュー可能なカード）
    - 表示名とリンク先ページ名が異なるカスタム表示名なら False（カスタム表示名を維持）
    """
    if is_in_page_link:
        return False
    raw_lbl = str(label or "").strip()
    raw_tgt = str(target_title or "").strip()
    if not raw_lbl or not raw_tgt:
        return True
    if raw_lbl.lower().startswith(("http://", "https://")):
        return True
    return unicodedata.normalize("NFC", raw_lbl).casefold() == unicodedata.normalize("NFC", raw_tgt).casefold()


def format_ri_page(
    title: str,
    target_info: Optional[Dict[str, Any]] = None,
    current_space_key: str = "",
    target_space_key: str = "",
) -> str:
    """Confluence Storage Format の <ri:page> 要素を生成する。別スペースの場合は ri:space-key を付与する。"""
    escaped_title = html.escape(title)
    tgt_sk = str(target_space_key or resolve_target_space_key(target_info) or "").strip()
    cur_sk = str(current_space_key or "").strip()
    if tgt_sk and cur_sk and tgt_sk != cur_sk:
        return f'<ri:page ri:space-key="{html.escape(tgt_sk)}" ri:content-title="{escaped_title}" />'
    return f'<ri:page ri:content-title="{escaped_title}" />'


UUID_PATTERN = re.compile(
    r"(?<![0-9a-fA-F])([0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12})(?![0-9a-fA-F])"
)


def make_aggregated_row_anchor_id(row_id: Optional[str], title: Optional[str] = None) -> str:
    """集約詳細ページ内のDB行に対する一意かつURL安全なアンカーIDを生成する。"""
    raw_id = (row_id or "").strip()
    if raw_id:
        if re.fullmatch(r"[0-9a-fA-F]{8}-?(?:[0-9a-fA-F]{4}-?){3}[0-9a-fA-F]{12}", raw_id):
            return f"row-{raw_id.replace('-', '').lower()}"
        safe_id = re.sub(r"[^A-Za-z0-9_-]+", "-", raw_id).strip("-")
        if safe_id:
            return f"row-{safe_id}"
    raw_title = (title or "").strip()
    if raw_title:
        return urllib.parse.quote(raw_title, safe="-_().,~")
    return "row-untitled"


def _is_external_non_notion_http_url(url: Optional[str]) -> bool:
    """http/https の外部URLで、ホストが Notion ドメイン以外かを厳密判定する。"""
    if not url:
        return False
    s = str(url).strip()
    if not s.lower().startswith(("http://", "https://")):
        return False
    try:
        host = (urllib.parse.urlparse(s).hostname or "").strip().lower()
    except ValueError:
        return False
    if not host:
        return False
    for d in ("notion.so", "notion.site", "notion.com"):
        if host == d or host.endswith(f".{d}"):
            return False
    return True


def _is_notion_web_url(url: Optional[str]) -> bool:
    """http/https の URL が Notion Web ドメイン (notion.so / notion.site / notion.com) か判定する。"""
    if not url:
        return False
    s = str(url).strip()
    if not s.lower().startswith(("http://", "https://")):
        return False
    try:
        host = (urllib.parse.urlparse(s).hostname or "").strip().lower()
    except ValueError:
        return False
    if not host or host == "api.notion.com":
        return False
    return any(host == d or host.endswith(f".{d}") for d in ("notion.so", "notion.site", "notion.com"))


def _extract_notion_url_preferred_uuid(url: Optional[str]) -> str:
    """Notion Web URL から `?p=<uuid>` 優先、次いでパス末尾の32桁正規化 UUID を返す。"""
    if not url or not isinstance(url, str):
        return ""
    base_url = url.split("#", 1)[0]
    try:
        parsed = urllib.parse.urlparse(base_url)
    except ValueError:
        return ""
    qs = urllib.parse.parse_qs(parsed.query)
    p_vals = qs.get("p") or []
    if p_vals:
        uuids = extract_uuids(p_vals[0])
        if uuids:
            return uuids[0].replace("-", "").lower()
    path_uuids = extract_uuids(parsed.path)
    if path_uuids:
        return path_uuids[-1].replace("-", "").lower()
    return ""


def extract_uuids(text: str) -> List[str]:
    """URLエンコードされた文字列等から安全に32桁UUIDを抽出する。"""
    if not text:
        return []
    unquoted = urllib.parse.unquote(str(text))
    matches = UUID_PATTERN.findall(unquoted)
    if not matches and unquoted != text:
        matches = UUID_PATTERN.findall(str(text))
    return matches


NOTION_TO_CONFLUENCE_COLOR_MAP = {
    "default": "Grey",
    "gray": "Grey",
    "brown": "Grey",
    "orange": "Yellow",
    "yellow": "Yellow",
    "green": "Green",
    "blue": "Blue",
    "purple": "Blue",
    "pink": "Red",
    "red": "Red",
}

NOTION_COLOR_TO_BADGE_STYLE = {
    "default": "background-color: rgb(235,236,240); color: rgb(23,43,77);",
    "gray": "background-color: rgb(235,236,240); color: rgb(23,43,77);",
    "brown": "background-color: rgb(235,220,211); color: rgb(83,63,4);",
    "orange": "background-color: rgb(255,227,128); color: rgb(23,43,77);",
    "yellow": "background-color: rgb(255,240,179); color: rgb(23,43,77);",
    "green": "background-color: rgb(227,252,239); color: rgb(0,102,68);",
    "blue": "background-color: rgb(222,235,255); color: rgb(7,71,166);",
    "purple": "background-color: rgb(234,230,255); color: rgb(64,50,148);",
    "pink": "background-color: rgb(255,205,210); color: rgb(191,38,0);",
    "red": "background-color: rgb(255,235,230); color: rgb(191,38,0);",
}

NOTION_TEXT_COLOR_MAP = {
    "gray": "#787774",
    "brown": "#976d57",
    "orange": "#c25c04",
    "yellow": "#b58700",
    "green": "#2b8457",
    "teal": "#2b8457",
    "blue": "#1f75cb",
    "purple": "#7647c2",
    "pink": "#b83085",
    "red": "#df3937",
}

NOTION_BG_COLOR_MAP = {
    "gray_background": "#ebeced",
    "brown_background": "#e9e5e3",
    "orange_background": "#faece3",
    "yellow_background": "#fbf3db",
    "green_background": "#edf3ec",
    "teal_background": "#edf3ec",
    "blue_background": "#e7f3f8",
    "purple_background": "#f4f0f7",
    "pink_background": "#fbf0f4",
    "red_background": "#fdebec",
}


def _render_badge(text: str, color: str = "default") -> str:
    style = NOTION_COLOR_TO_BADGE_STYLE.get(color, NOTION_COLOR_TO_BADGE_STYLE["default"])
    css = f"{style} padding: 2px 8px; border-radius: 3px; font-weight: 500; font-size: 12px; display: inline-block; margin: 2px 4px 2px 0;"
    return f'<span style="{css}">{html.escape(str(text))}</span>'


DEFAULT_METADATA_TEMPLATE = "📄 Notion元情報 — 作成者: {author} | 🕒 作成日時: {created_time}"


def clean_parameter_text(text: str) -> str:
    """<ac:parameter> タグ内部にHTMLタグが混入してConfluence APIが500エラーになるのを防ぐため、
    HTMLタグを完全に除去し、実体参照エスケープしたプレーンテキストを返す。"""
    if not text:
        return ""
    clean = re.sub(r"<[^>]+>", "", text)
    return html.escape(clean.strip())


# Notionコールアウト背景色 -> Confluence パネルマクロ用 HEX カラー定義
CALLOUT_PANEL_COLORS = {
    "default": {"bg": "#f1f1ef", "border": "#e3e2e0"},
    "gray": {"bg": "#f1f1ef", "border": "#e3e2e0"},
    "brown": {"bg": "#f4eeee", "border": "#e8dfdf"},
    "orange": {"bg": "#faebdd", "border": "#f4d8be"},
    "yellow": {"bg": "#fbf3db", "border": "#f4e6b5"},
    "green": {"bg": "#edf3ec", "border": "#dbe8d9"},
    "teal": {"bg": "#edf3ec", "border": "#dbe8d9"},
    "blue": {"bg": "#edf5fb", "border": "#dbeaf6"},
    "purple": {"bg": "#f6f3f9", "border": "#eae3f2"},
    "pink": {"bg": "#faf1f5", "border": "#f2dfea"},
    "red": {"bg": "#fdebec", "border": "#f9d3d6"},
}


class NotionToConfluenceConverter:
    MERMAID_KEYWORDS = (
        "graph ", "flowchart ", "sequencediagram", "statediagram", "classdiagram",
        "erdiagram", "gantt", "pie", "gitgraph", "journey", "mindmap", "timeline",
        "quadrantchart", "sankey", "xychart-beta", "block-beta", "architecture-beta"
    )
    CONFLUENCE_CODE_LANGUAGE_ALIASES = {
        "visual basic": "vb",
        "visual-basic": "vb",
        "visual_basic": "vb",
        "vb.net": "vb",
        "vbnet": "vb",
        "vba": "vb",
        "vbscript": "vb",
        "plain text": "text",
        "plaintext": "text",
        "c++": "cpp",
        "shell": "bash",
        "sh": "bash",
        "zsh": "bash",
        "dockerfile": "bash",
    }

    @classmethod
    def normalize_code_language(cls, lang: str) -> str:
        """Notion コードブロック言語名を Confluence Code Macro の言語識別子へ正規化する。"""
        raw = str(lang or "").strip()
        if not raw:
            return "text"
        return cls.CONFLUENCE_CODE_LANGUAGE_ALIASES.get(raw.lower(), raw)

    @classmethod
    def is_mermaid_code(cls, lang: str, code_str: str) -> Tuple[bool, str]:
        """コードブロックがMermaidダイアグラム定義であるかを判定する。"""
        l_norm = (lang or "").lower().strip()
        c_clean = (code_str or "").strip()
        c_lower = c_clean.lower()
        if l_norm == "mermaid":
            return True, c_clean
        if any(c_lower.startswith(kw) for kw in cls.MERMAID_KEYWORDS):
            return True, c_clean
        return False, c_clean

    def __init__(
        self,
        id_to_title_map: Optional[Dict[str, str]] = None,
        timezone: Optional[Union[str, datetime.tzinfo]] = None,
        user_mapper: Optional[Any] = None,
        metadata_template: Optional[str] = DEFAULT_METADATA_TEMPLATE,
    ):
        self._tls = threading.local()
        self._state_lock = threading.RLock()
        self.id_to_title_map = id_to_title_map or {}
        self.migration_map: Dict[str, Dict[str, Any]] = {}
        self.external_migration_map: Dict[str, Dict[str, Any]] = {}
        self.fallback_db_view_table: bool = False
        self.skip_attachments: bool = False
        self.emit_unresolved_markers: bool = False
        self.unresolved_references_emitted: Dict[str, Dict[str, Any]] = {}
        self._unresolved_seq: int = 0
        self.skipped_db_rows: Dict[str, Dict[str, Any]] = {}
        self.confluence_base_url: str = ""
        self.space_key: str = ""
        self.user_mapper = user_mapper
        self.current_node_id = None
        self.current_page_title = None
        self.current_page_headings = set()
        self.current_page_block_anchors = {}
        self.referenced_anchors = set()
        self.inpage_repair_candidates: List[Dict[str, Any]] = []
        self.current_block_id = None
        self.explicit_link_anchors: Dict[Tuple[str, str], str] = {}
        from src.timezone_util import resolve_timezone
        self.timezone = resolve_timezone(timezone)

        # テンプレート文字列またはファイルパスの解決 (明示的に .txt/.html/.md 等のパス指定時のみ読込)
        if metadata_template and any(metadata_template.endswith(ext) for ext in (".txt", ".html", ".md", ".tpl")) and os.path.isfile(metadata_template):
            try:
                with open(metadata_template, "r", encoding="utf-8") as f:
                    self.metadata_template = f.read().strip()
            except Exception as e:
                logger.warning(f"Could not read metadata template file {metadata_template}: {e}")
                self.metadata_template = metadata_template
        else:
            self.metadata_template = metadata_template

    @property
    def current_node_id(self) -> Optional[str]:
        return getattr(self._tls, "current_node_id", None)

    @current_node_id.setter
    def current_node_id(self, value: Optional[str]) -> None:
        self._tls.current_node_id = value

    @property
    def current_page_title(self) -> Optional[str]:
        return getattr(self._tls, "current_page_title", None)

    @current_page_title.setter
    def current_page_title(self, value: Optional[str]) -> None:
        self._tls.current_page_title = value

    @property
    def current_block_id(self) -> Optional[str]:
        return getattr(self._tls, "current_block_id", None)

    @current_block_id.setter
    def current_block_id(self, value: Optional[str]) -> None:
        self._tls.current_block_id = value

    @property
    def current_page_headings(self) -> Set[str]:
        val = getattr(self._tls, "current_page_headings", None)
        if val is None:
            val = set()
            self._tls.current_page_headings = val
        return val

    @current_page_headings.setter
    def current_page_headings(self, value: Set[str]) -> None:
        self._tls.current_page_headings = value

    @property
    def current_page_block_anchors(self) -> Dict[str, str]:
        val = getattr(self._tls, "current_page_block_anchors", None)
        if val is None:
            val = {}
            self._tls.current_page_block_anchors = val
        return val

    @current_page_block_anchors.setter
    def current_page_block_anchors(self, value: Dict[str, str]) -> None:
        self._tls.current_page_block_anchors = value

    @property
    def referenced_anchors(self) -> Set[str]:
        val = getattr(self._tls, "referenced_anchors", None)
        if val is None:
            val = set()
            self._tls.referenced_anchors = val
        return val

    @referenced_anchors.setter
    def referenced_anchors(self, value: Set[str]) -> None:
        self._tls.referenced_anchors = value

    @property
    def _unresolved_seq(self) -> int:
        return int(getattr(self._tls, "unresolved_seq", 0))

    @_unresolved_seq.setter
    def _unresolved_seq(self, value: int) -> None:
        self._tls.unresolved_seq = int(value)

    def _lookup_migration_entry(self, node_id: Optional[str]) -> Optional[Dict[str, Any]]:
        """現在の migration_map および external_migration_map からノード情報を検索する。"""
        if not node_id:
            return None
        norm = str(node_id).replace("-", "").strip().lower()
        hyphenated = (
            f"{norm[:8]}-{norm[8:12]}-{norm[12:16]}-{norm[16:20]}-{norm[20:]}"
            if len(norm) == 32
            else ""
        )
        for store_name in ("migration_map", "external_migration_map"):
            store = getattr(self, store_name, None)
            if not store:
                continue
            for k in (node_id, norm, hyphenated):
                if k and k in store:
                    return store[k]
        return None

    def _lookup_database_entry(
        self,
        candidate_ids: List[str],
        source_name: str = "",
        allow_page: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """migration_map および external_migration_map からDB（またはページ）エントリをID・タイトルで検索する。"""
        allowed_types = ("database", "page") if allow_page else ("database",)
        for store_name in ("migration_map", "external_migration_map"):
            store = getattr(self, store_name, None)
            if not store:
                continue
            for cid in candidate_ids:
                if not cid:
                    continue
                norm_cid = str(cid).replace("-", "").strip().lower()
                direct = store.get(cid) or store.get(norm_cid)
                if direct and direct.get("node_type") in allowed_types:
                    return direct
                for mid, minfo in list(store.items()):
                    if str(mid).replace("-", "").strip().lower() == norm_cid and minfo.get("node_type") in allowed_types:
                        return minfo

        if source_name:
            norm_source = normalize_db_title(source_name)
            for store_name in ("migration_map", "external_migration_map"):
                store = getattr(self, store_name, None)
                if not store:
                    continue
                for minfo in list(store.values()):
                    if minfo.get("node_type") != "database":
                        continue
                    for cand_t in (minfo.get("title", ""), minfo.get("raw_title", "")):
                        if not cand_t:
                            continue
                        norm_m_title = normalize_db_title(cand_t)
                        if (
                            cand_t == source_name
                            or cand_t.endswith(source_name)
                            or (
                                norm_source
                                and (
                                    norm_m_title == norm_source
                                    or norm_m_title.endswith(norm_source)
                                    or norm_source.endswith(norm_m_title)
                                )
                            )
                        ):
                            return minfo
        return None

    def _lookup_wrapper_page_entry(
        self,
        db_info: Optional[Dict[str, Any]],
        candidate_ids: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """DBエントリに対応するラッパーページ情報（{db_id}__wrapper / wrapper_page_id）を検索する。"""
        raw_cands: List[str] = []
        for cid in list(candidate_ids or []):
            if cid:
                raw_cands.append(str(cid))
        if isinstance(db_info, dict):
            for k in ("notion_id", "consolidated_from_id"):
                if db_info.get(k):
                    raw_cands.append(str(db_info[k]))

        wrapper_keys: List[str] = []
        seen_keys: Set[str] = set()
        for cid in raw_cands:
            base = cid[:-9] if cid.endswith("__wrapper") else cid
            norm = base.replace("-", "").strip().lower()
            cands = [base, norm]
            if len(norm) == 32:
                cands.append(f"{norm[:8]}-{norm[8:12]}-{norm[12:16]}-{norm[16:20]}-{norm[20:]}")
            for b in cands:
                wk = f"{b}__wrapper"
                if b and wk not in seen_keys:
                    seen_keys.add(wk)
                    wrapper_keys.append(wk)

        for store_name in ("migration_map", "external_migration_map"):
            store = getattr(self, store_name, None)
            if not store:
                continue
            for wk in wrapper_keys:
                w_entry = store.get(wk)
                if isinstance(w_entry, dict) and (
                    w_entry.get("title") or w_entry.get("url") or w_entry.get("web_url") or w_entry.get("confluence_id")
                ):
                    return w_entry

        wrap_cid = str(db_info.get("wrapper_page_id") or "").strip() if isinstance(db_info, dict) else ""
        if wrap_cid:
            for store_name in ("migration_map", "external_migration_map"):
                store = getattr(self, store_name, None)
                if not store:
                    continue
                for mk, mv in list(store.items()):
                    if not isinstance(mv, dict):
                        continue
                    if str(mv.get("confluence_id") or "").strip() == wrap_cid and (
                        mv.get("node_type") == "page" or str(mk).endswith("__wrapper")
                    ):
                        return mv

            w_url = str(db_info.get("wrapper_url") or "").strip() if isinstance(db_info, dict) else ""
            if not w_url and isinstance(db_info, dict):
                raw_db_url = str(db_info.get("web_url") or db_info.get("url") or "").strip()
                if raw_db_url and "/database/" in raw_db_url:
                    w_url = re.sub(r"/database/[^/?#]+.*$", f"/pages/{wrap_cid}", raw_db_url)
                elif self.confluence_base_url:
                    w_url = f"{self.confluence_base_url.rstrip('/')}/pages/{wrap_cid}"
            if w_url:
                return {"confluence_id": wrap_cid, "url": w_url, "node_type": "page"}

        return None

    def _render_database_simple_link(
        self,
        db_info: Optional[Dict[str, Any]],
        candidate_ids: Optional[List[str]] = None,
        label: Optional[str] = None,
        link_body_html: Optional[str] = None,
        current_space_key: Optional[str] = None,
    ) -> Optional[str]:
        """DBへの単純リンクをConfluenceインラインリンクHTMLへ変換する（ラッパーページ優先）。"""
        if not isinstance(db_info, dict):
            return None

        cur_sk = (current_space_key if current_space_key is not None else getattr(self, "space_key", "")) or ""
        wrapper_info = self._lookup_wrapper_page_entry(db_info, candidate_ids=candidate_ids)
        if wrapper_info:
            w_title = str(wrapper_info.get("title") or "").strip()
            w_url = str(wrapper_info.get("url") or wrapper_info.get("web_url") or "").strip()
            if w_title:
                w_space = resolve_target_space_key(wrapper_info) or resolve_target_space_key(db_info)
                ri_page_xml = format_ri_page(w_title, current_space_key=cur_sk, target_space_key=w_space)
                body_html = link_body_html if link_body_html is not None else html.escape(label or w_title)
                plain_body = html.unescape(re.sub(r"<[^>]+>", "", body_html)).strip()
                card_attr = ' ac:card-appearance="inline"' if should_use_inline_card_for_link(plain_body, w_title) else ""
                return (
                    f'<ac:link{card_attr}>'
                    f'{ri_page_xml}'
                    f'<ac:link-body>{body_html}</ac:link-body>'
                    f'</ac:link>'
                )
            if w_url:
                escaped_wurl = html.escape(w_url)
                return f'<a href="{escaped_wurl}" data-card-appearance="inline">{escaped_wurl}</a>'

        node_type = db_info.get("node_type")
        db_url = str(
            db_info.get("web_url")
            or db_info.get("url")
            or (
                f"{self.confluence_base_url}/database/{db_info.get('confluence_id')}"
                if self.confluence_base_url and db_info.get("confluence_id") and node_type == "database"
                else ""
            )
        ).strip()

        if node_type == "page":
            p_title = str(db_info.get("title") or "").strip()
            if p_title:
                ri_page_xml = format_ri_page(p_title, target_info=db_info, current_space_key=cur_sk)
                body_html = link_body_html if link_body_html is not None else html.escape(label or p_title)
                plain_body = html.unescape(re.sub(r"<[^>]+>", "", body_html)).strip()
                card_attr = ' ac:card-appearance="inline"' if should_use_inline_card_for_link(plain_body, p_title) else ""
                return (
                    f'<ac:link{card_attr}>'
                    f'{ri_page_xml}'
                    f'<ac:link-body>{body_html}</ac:link-body>'
                    f'</ac:link>'
                )
            if db_url:
                escaped_url = html.escape(db_url)
                return f'<a href="{escaped_url}" data-card-appearance="inline">{escaped_url}</a>'
            return None

        if db_url:
            escaped_db_url = html.escape(db_url)
            return f'<a href="{escaped_db_url}" data-card-appearance="inline">{escaped_db_url}</a>'
        return None

    def _make_unresolved_marker_id(self, ref_type: str, target_key: str) -> str:
        """未解決参照の事後自動置換用の一意かつ決定的なマーカーIDを生成する。"""
        with self._state_lock:
            self._unresolved_seq = getattr(self, "_unresolved_seq", 0) + 1
            seq = self._unresolved_seq
        src = str(getattr(self, "current_node_id", "") or "root").replace("-", "").lower()
        seed = f"{src}|{ref_type}|{target_key}|{seq}"
        return "u-" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]

    def _wrap_unresolved_marker(self, ref_type: str, html_body: str, ref_meta: Dict[str, Any]) -> str:
        """未解決マークHTMLをアンカー境界マーカーで囲み、unresolved_references_emitted へ記録する。"""
        target_key = ref_meta.get("target_notion_id") or ref_meta.get("target_raw_title") or "unknown"
        marker_id = self._make_unresolved_marker_id(ref_type, str(target_key))
        rec = dict(ref_meta)
        rec["id"] = marker_id
        rec["marker_id"] = marker_id
        rec["ref_type"] = ref_type
        rec["source_notion_id"] = str(getattr(self, "current_node_id", "") or "").replace("-", "").lower()
        rec["source_title"] = str(getattr(self, "current_page_title", "") or "")
        with self._state_lock:
            if not hasattr(self, "unresolved_references_emitted") or self.unresolved_references_emitted is None:
                self.unresolved_references_emitted = {}
            self.unresolved_references_emitted[marker_id] = rec
        if not getattr(self, "emit_unresolved_markers", False):
            return html_body
        return (
            f'<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-start:{marker_id}</ac:parameter></ac:structured-macro>'
            f"{html_body}"
            f'<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-end:{marker_id}</ac:parameter></ac:structured-macro>'
        )

    @staticmethod
    def _render_fallback_db_table_html(fallback_rows: List[List[str]], db_label: str) -> str:
        """--fallback-db-view-table 有効時に未解決DBビューをConfluence標準テーブルとして描画する。"""
        if not fallback_rows:
            return ""
        escaped_label = html.escape(db_label or "Database")
        header = fallback_rows[0]
        body_rows = fallback_rows[1:]
        ths = "".join(f"<th><p>{html.escape(c)}</p></th>" for c in header)
        trs = []
        for r in body_rows:
            tds = "".join(f"<td><p>{html.escape(c)}</p></td>" for c in r)
            trs.append(f"<tr>{tds}</tr>")
        return (
            f"<p><strong>📊 {escaped_label} (テーブルフォールバック)</strong></p>"
            f"<table><thead><tr>{ths}</tr></thead><tbody>{''.join(trs)}</tbody></table>"
        )

    def _lookup_skipped_db_row(self, target_id: Optional[str]) -> Optional[Dict[str, Any]]:
        """子ページ作成をスキップしたDB行IDかどうかを判定し、スキップメタ情報を返す。"""
        if not target_id or not getattr(self, "skipped_db_rows", None):
            return None
        norm_id = str(target_id).replace("-", "").lower()
        return self.skipped_db_rows.get(target_id) or self.skipped_db_rows.get(norm_id)

    def _render_skipped_db_row_link(self, skipped_info: Dict[str, Any], label: Optional[str] = None) -> str:
        """子ページ未作成のDB行への参照を、親DBリンクまたはテキストへ安全にフォールバック変換する。"""
        disp = label or skipped_info.get("title") or "Page"
        escaped_disp = html.escape(disp)
        db_url = skipped_info.get("url")
        if db_url:
            return f'<a href="{html.escape(db_url)}">{escaped_disp}</a>'
        return f'<span>{escaped_disp}</span>'

    def _resolve_notion_url_target(
        self, url: Optional[str]
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]], Optional[str]]:
        """URL文字列に含まれるNotion UUIDから (target_uuid, target_info, target_title) を解決する。"""
        if not url or not isinstance(url, str):
            return None, None, None
        ordered_uuids: List[str] = []
        pref = _extract_notion_url_preferred_uuid(url)
        if pref:
            ordered_uuids.append(pref)
        for u in extract_uuids(url):
            un = u.replace("-", "").lower()
            if un not in ordered_uuids:
                ordered_uuids.append(un)
        for u_norm in ordered_uuids:
            target_info = None
            target_title = None
            for key in (u_norm, f"{u_norm[:8]}-{u_norm[8:12]}-{u_norm[12:16]}-{u_norm[16:20]}-{u_norm[20:]}"):
                if not target_info:
                    target_info = self._lookup_migration_entry(key)
                if not target_title and self.id_to_title_map and key in self.id_to_title_map:
                    target_title = self.id_to_title_map[key]
            if target_info and target_info.get("title"):
                target_title = target_info["title"]
            if target_title or target_info:
                return u_norm, target_info, target_title
            if self._lookup_skipped_db_row(u_norm):
                return u_norm, None, None
        return None, None, None

    @staticmethod
    def _is_aggregated_row_entry(target_info: Optional[Dict[str, Any]]) -> bool:
        """migration_map エントリが集約詳細ページ内のDB行・集約子ページアンカー参照かどうかを判定する。"""
        if not isinstance(target_info, dict):
            return False
        if target_info.get("aggregated_page_title") or target_info.get("aggregated_anchor"):
            return True
        return (
            target_info.get("node_type") == "database_row"
            and "#" in str(target_info.get("url") or "")
        )

    @staticmethod
    def _render_aggregated_row_link(
        target_info: Dict[str, Any],
        label: Optional[str] = None,
        current_space_key: str = "",
    ) -> str:
        """集約詳細ページ内のDB行・集約子ページへの参照を、ページIDベースURL＋アンカーの <a> リンクへ優先変換する。"""
        disp = label or target_info.get("title") or "Page"
        escaped_disp = html.escape(disp)
        row_url = str(target_info.get("url") or "").strip()
        agg_anchor = str(target_info.get("aggregated_anchor") or "").strip()
        if row_url:
            if agg_anchor and "#" not in row_url:
                row_url = f"{row_url}#{urllib.parse.quote(agg_anchor, safe='')}"
            return f'<a href="{html.escape(row_url)}">{escaped_disp}</a>'
        agg_page_title = target_info.get("aggregated_page_title")
        if agg_page_title:
            anchor_val = agg_anchor or target_info.get("title") or ""
            anchor_attr = f' ac:anchor="{html.escape(anchor_val)}"' if anchor_val else ""
            ri_page_xml = format_ri_page(agg_page_title, target_info=target_info, current_space_key=current_space_key)
            return (
                f'<ac:link{anchor_attr}>'
                f'{ri_page_xml}'
                f'<ac:link-body>{escaped_disp}</ac:link-body>'
                f'</ac:link>'
            )
        return f'<span>{escaped_disp}</span>'

    @staticmethod
    def _sanitize_attachment_filename(raw_fn: str, max_len: int = 200) -> str:
        """添付ファイル名をURLデコード・NFC正規化し、Confluence DBの255文字制限を超えないよう安全に短縮する。"""
        fn = urllib.parse.unquote(str(raw_fn or "")).strip()
        fn = unicodedata.normalize("NFC", os.path.basename(fn) if ("/" in fn or "\\" in fn) else fn)
        fn = re.sub(r"[\x00-\x1f\x7f]+", "", fn).strip()
        if not fn:
            return "attachment.bin"
        if len(fn) <= max_len:
            return fn
        import hashlib as _hashlib
        stem, ext = os.path.splitext(fn)
        if len(ext) > 20:
            stem = fn
            ext = ""
        suffix = "_" + _hashlib.sha1(fn.encode("utf-8")).hexdigest()[:8] + ext
        keep = max(1, max_len - len(suffix))
        return stem[:keep] + suffix

    def _get_attachment_filename(self, block: Dict[str, Any]) -> str:
        """ブロック情報からConfluence用の一意で分かりやすい添付ファイル名を導出する。"""
        att_ref_re = re.compile(
            r"^attachment:[0-9a-fA-F]{8}-?(?:[0-9a-fA-F]{4}-?){3}[0-9a-fA-F]{12}:(.+)$",
            re.IGNORECASE,
        )
        if block.get("_attachment_filename"):
            raw_fn = str(block["_attachment_filename"]).strip()
            m = att_ref_re.match(raw_fn)
            if m:
                raw_fn = m.group(1).strip()
            return self._sanitize_attachment_filename(raw_fn)
        b_type = block.get("type", "")
        b_id_short = block.get("id", "").replace("-", "")[:8]
        data = block.get(b_type, {})
        f_obj = data.get("file") or {}
        e_obj = data.get("external") or {}
        url = f_obj.get("url") or e_obj.get("url") or ""

        ext_map = {
            "image": "png",
            "pdf": "pdf",
            "file": "bin",
            "video": "mp4",
            "audio": "mp3",
        }
        default_ext = ext_map.get(b_type, "bin")
        if url:
            unquoted_url = urllib.parse.unquote(str(url)).strip()
            m_url = att_ref_re.match(unquoted_url)
            if m_url:
                return self._sanitize_attachment_filename(m_url.group(1).strip())
            parsed_path = urllib.parse.urlparse(url).path
            base = os.path.basename(parsed_path)
            if base and "." in base:
                name, ext = os.path.splitext(urllib.parse.unquote(base))
                clean_ext = ext.lstrip(".").lower()
                if len(clean_ext) <= 5 and clean_ext.isalnum():
                    clean_name = re.sub(r"[^\w\-_.]", "_", name)[:30]
                    return self._sanitize_attachment_filename(f"{clean_name}_{b_id_short}.{clean_ext}")
        return f"{b_type}_{b_id_short}.{default_ext}"

    @staticmethod
    def _sanitize_ri_url(url: str) -> str:
        """Confluence <ri:url ri:value="..."/> (特に iframe src) で HTTP 500 を起こす RFC 3986 非準拠文字を安全にパーセントエンコードする。"""
        s = (url or "").strip()
        if not s:
            return s
        s = re.sub(r"[\x00-\x1f\x7f]+", "", s)
        for raw_ch, enc in (
            ("\\", "%5C"),
            ("|", "%7C"),
            ("`", "%60"),
            ("^", "%5E"),
            ("{", "%7B"),
            ("}", "%7D"),
            (" ", "%20"),
        ):
            s = s.replace(raw_ch, enc)
        return s

    @classmethod
    def _render_iframe_embed_macro(cls, url: str, label: str = "", caption_html: str = "") -> str:
        """外部Web/Embedページ（例: mackerel.io/embed/...）をツール側通信なしのiframeマクロ＋直リンクとして描画する。"""
        clean_url = cls._sanitize_ri_url(url)
        if not clean_url or not clean_url.lower().startswith(("http://", "https://")):
            disp = (label or "").strip() or (url or "").strip()
            return f"<p>🔗 {html.escape(disp)}</p>{caption_html}" if disp else caption_html
        escaped_url = html.escape(clean_url)
        disp = (label or "").strip() or clean_url
        escaped_label = html.escape(disp)
        return (
            f'<ac:structured-macro ac:name="iframe" ac:schema-version="1">'
            f'<ac:parameter ac:name="src"><ri:url ri:value="{escaped_url}" /></ac:parameter>'
            f'<ac:parameter ac:name="width">100%</ac:parameter>'
            f'<ac:parameter ac:name="height">450</ac:parameter>'
            f'<ac:parameter ac:name="frameborder">show</ac:parameter>'
            f'<ac:parameter ac:name="scrolling">auto</ac:parameter>'
            f'</ac:structured-macro>'
            f'<p>🔗 <a href="{escaped_url}">{escaped_label}</a></p>{caption_html}'
        )

    def _render_warning_note_macro(self, title: str, body_html: str) -> str:
        """移行時の未対応・未展開・ZIP未収録要素を統一された簡潔な Confluence note マクロで描画する。"""
        # noteマクロ自体がConfluence標準の「！」アイコンを描画するため、タイトル先頭に ⚠️ を付けない
        title_param = clean_parameter_text(title)
        return (
            f'<ac:structured-macro ac:name="note">'
            f'<ac:parameter ac:name="title">{title_param}</ac:parameter>'
            f'<ac:rich-text-body>{body_html}</ac:rich-text-body>'
            f'</ac:structured-macro>'
        )

    def _render_unsupported_external_embed_note(self, b: Dict[str, Any]) -> str:
        """未対応外部アプリ連携・URL空・破損プレースホルダーURLブロックをConfluence noteマクロで安全にレンダリングする。
        実質的に無意味な空要素の場合は警告ブロックを出さず空文字列を返す。"""
        if is_substanceless_unsupported_block(b):
            logger.info(
                f"Skipping substanceless unsupported Notion element from Confluence body "
                f"(id={b.get('id')}, type={b.get('type')}, reason={b.get('_unsupported_reason', 'empty')})"
            )
            return ""

        b_type = str(b.get("type") or "unsupported")
        raw_url = extract_block_url(b)
        is_broken = is_broken_or_placeholder_url(raw_url)
        safe_url = "" if (is_broken or not raw_url.startswith(("http://", "https://"))) else raw_url

        svc_name = b.get("service_name") or b.get("_unsupported_service_name") or ""
        if not svc_name and safe_url:
            app_info = classify_external_app_url(safe_url)
            if app_info:
                svc_name = app_info[0]
        if not svc_name:
            if b_type == "google_drive":
                svc_name = "Google Drive"
            elif b_type == "link_preview":
                svc_name = "Link Preview"
            elif b_type == "embed":
                svc_name = "外部埋め込み (Embed)"
            elif b_type == "miro":
                svc_name = "Miro"
            elif b_type == "trello":
                svc_name = "Trello"
            else:
                svc_name = "外部埋め込み / 未対応リンク"

        raw_label = str(b.get("raw_label") or b.get("_display_name") or "").strip()
        data = b.get(b_type) if isinstance(b.get(b_type), dict) else {}
        caption = self.convert_rich_text(data.get("caption", [])) if isinstance(data, dict) else ""
        caption_html = f"<p><em>{caption}</em></p>" if caption else ""
        children_html = ""
        if b.get("children_blocks"):
            children_html = self.blocks_to_storage_format(b["children_blocks"])

        body_parts: List[str] = []
        if safe_url:
            body_parts.append(
                f"<p>この要素（種別: <code>{html.escape(b_type)}</code> / サービス: <strong>{html.escape(svc_name)}</strong>）は"
                f"認証・埋め込み制限によりConfluenceへ直接取り込めないため、フォールバック注記として保持されています。</p>"
            )
        else:
            body_parts.append(
                f"<p>この要素（種別: <code>{html.escape(b_type)}</code> / 対象: <strong>{html.escape(svc_name)}</strong>）は"
                f"元のリンクURLがエクスポートデータ内に含まれていない（または無効・プレースホルダーURL）ため、フォールバック注記として保持されています。</p>"
            )

        if raw_label and raw_label != safe_url:
            body_parts.append(f"<p>元ラベル: {html.escape(raw_label)}</p>")

        if safe_url:
            escaped_url = html.escape(safe_url)
            body_parts.append(f'<p>🔗 元リンクを開く: <a href="{escaped_url}">{escaped_url}</a></p>')

        body_parts.append("<p>💡 必要に応じてNotion元ページまたは外部サービス上で直接開いて内容をご確認ください。</p>")
        if caption_html:
            body_parts.append(caption_html)
        if children_html:
            body_parts.append(children_html)

        return self._render_warning_note_macro(f"未対応ページ要素: {svc_name}", "".join(body_parts))

    def format_property_for_confluence(self, prop: Any) -> str:
        """Notionプロパティ辞書をConfluenceのXHTML表現にフォーマットする。"""
        if prop is None:
            return "-"
        if not isinstance(prop, dict):
            return html.escape(str(prop))

        p_type = prop.get("type")

        if p_type in ("select", "status"):
            val = prop.get("value")
            if not val and isinstance(prop.get(p_type), dict):
                val = prop[p_type].get("name") or prop[p_type].get("value")
            if not val:
                return "-"
            color = prop.get("color", "default")
            return _render_badge(str(val), color)

        elif p_type == "multi_select":
            items = (
                prop.get("items")
                or prop.get("multi_select")
                or (prop.get("value") if isinstance(prop.get("value"), list) else [])
            )
            if not items:
                return "-"
            badges = []
            for item in items:
                if isinstance(item, dict):
                    val = item.get("value") or item.get("name")
                    color = item.get("color", "default")
                else:
                    val = str(item) if item else None
                    color = "default"
                if not val:
                    continue
                badges.append(_render_badge(str(val), color))
            return " ".join(badges) if badges else "-"

        elif p_type in ("date", "created_time", "last_edited_time"):
            date_obj = prop.get("date") if isinstance(prop.get("date"), dict) else {}
            raw_typed = prop.get(p_type)
            start = (
                prop.get("start")
                or date_obj.get("start")
                or (raw_typed if not isinstance(raw_typed, dict) else None)
                or prop.get("value")
            )
            if isinstance(start, dict):
                start = start.get("start")
            end = prop.get("end") or date_obj.get("end")
            if not start:
                return "-"
            from src.timezone_util import format_iso_datetime

            def _fmt_dt_piece(raw_dt: Any, shift_date_for_tz: bool = False) -> Tuple[str, str]:
                s_dt = str(raw_dt).strip()
                has_tz = bool(re.search(r"(?:Z|[+-]\d{2}:?\d{2})$", s_dt, re.IGNORECASE))
                if "T" in s_dt:
                    if has_tz:
                        d_part = format_iso_datetime(s_dt, tz=self.timezone, fmt="%Y-%m-%d") if shift_date_for_tz else s_dt.split("T")[0]
                        t_part = f" {format_iso_datetime(s_dt, tz=self.timezone, fmt='%H:%M %Z')}"
                        return d_part, t_part
                    d_part, rest = s_dt.split("T", 1)
                    m_hm = re.match(r"(\d{2}:\d{2})", rest)
                    t_part = f" {m_hm.group(1)}" if m_hm else ""
                    return d_part, t_part
                return s_dt, ""

            shift_date = p_type in ("created_time", "last_edited_time")
            clean_start, start_time_str = _fmt_dt_piece(start, shift_date_for_tz=shift_date)
            if end:
                clean_end, end_time_str = _fmt_dt_piece(end, shift_date_for_tz=shift_date)
                return f'<time datetime="{clean_start}" />{start_time_str} 〜 <time datetime="{clean_end}" />{end_time_str}'
            return f'<time datetime="{clean_start}" />{start_time_str}'

        elif p_type == "checkbox":
            val = prop.get("value", False)
            return "☑️ 完了" if val else "⬜ 未完了"

        elif p_type == "url":
            url = prop.get("value") or prop.get("url")
            if not url:
                return "-"
            s_url = str(url)
            target_uuid, target_info, target_title = self._resolve_notion_url_target(s_url)
            if target_info and target_info.get("node_type") == "database":
                simple_html = self._render_database_simple_link(
                    target_info,
                    candidate_ids=[target_uuid] if target_uuid else None,
                )
                if simple_html:
                    return simple_html
            if not target_info and target_uuid and (skipped_info := self._lookup_skipped_db_row(target_uuid)):
                return self._render_skipped_db_row_link(skipped_info, label=target_title or skipped_info.get("title"))
            if self._is_aggregated_row_entry(target_info):
                return self._render_aggregated_row_link(
                    target_info,
                    label=target_info.get("title") or target_title,
                    current_space_key=getattr(self, "space_key", ""),
                )
            if target_info or target_title:
                disp_title = (target_info.get("title") if target_info else None) or target_title or s_url
                escaped_title = html.escape(disp_title)
                if not target_info and getattr(self, "emit_unresolved_markers", False) and target_uuid:
                    norm_tid = str(target_uuid).replace("-", "").strip().lower()
                    ext_url = s_url if s_url.startswith(("http://", "https://")) else (
                        f"https://www.notion.so/{norm_tid}" if len(norm_tid) == 32 else ""
                    )
                    if ext_url:
                        ph = f'<a href="{html.escape(ext_url)}">{escaped_title}</a>（⚠️ 移行対象外ページ）'
                    else:
                        ph = f'<span>{escaped_title}（⚠️ 移行対象外ページ）</span>'
                    return self._wrap_unresolved_marker(
                        "page_link",
                        ph,
                        {
                            "target_notion_id": norm_tid,
                            "target_raw_title": disp_title,
                            "link_label": disp_title,
                        },
                    )
                ri_page_xml = format_ri_page(
                    disp_title,
                    target_info=target_info,
                    current_space_key=getattr(self, "space_key", ""),
                )
                return (
                    f'<ac:link ac:card-appearance="inline">'
                    f'{ri_page_xml}'
                    f'<ac:link-body>{escaped_title}</ac:link-body>'
                    f'</ac:link>'
                )
            if (
                getattr(self, "emit_unresolved_markers", False)
                and _is_notion_web_url(s_url)
                and (pref_uid := _extract_notion_url_preferred_uuid(s_url))
            ):
                ph = f'<a href="{html.escape(s_url)}">{html.escape(s_url)}</a>（⚠️ 移行対象外ページ）'
                return self._wrap_unresolved_marker(
                    "page_link",
                    ph,
                    {
                        "target_notion_id": pref_uid,
                        "target_raw_title": s_url,
                        "link_label": s_url,
                    },
                )
            return f'<a href="{html.escape(s_url)}">{html.escape(s_url)}</a>'

        elif p_type in ("people", "created_by", "last_edited_by"):
            users = prop.get("users") or ([prop[p_type]] if isinstance(prop.get(p_type), dict) and prop[p_type] else [])
            if not users:
                return "-"
            if self.user_mapper:
                badges = []
                for u in users:
                    u_id = u.get("id")
                    u_name = u.get("name")
                    u_email = u.get("person", {}).get("email") if isinstance(u.get("person"), dict) else None
                    badges.append(self.user_mapper.format_mention(user_id=u_id, email=u_email, name=u_name))
                return "👤 " + ", ".join(badges)
            names = [
                resolve_fallback_user_label(
                    name=u.get("name"),
                    email=(u.get("person") or {}).get("email") if isinstance(u.get("person"), dict) else None,
                    user_id=u.get("id"),
                )
                for u in users
                if isinstance(u, dict)
            ]
            names = [n for n in names if n]
            return "👤 " + ", ".join(html.escape(n) for n in names) if names else "-"

        elif p_type == "relation":
            relations = prop.get("relations") or prop.get("relation") or []
            if not relations:
                return "-"
            links = []
            for r in relations:
                target_id = r.get("id", "")
                norm_id = target_id.replace("-", "").lower()
                target_title = None
                target_info = None
                if self.id_to_title_map:
                    target_title = self.id_to_title_map.get(target_id) or self.id_to_title_map.get(norm_id)
                if self.migration_map:
                    target_info = self.migration_map.get(target_id) or self.migration_map.get(norm_id)
                    if not target_info:
                        for mid, minfo in list(self.migration_map.items()):
                            if mid.replace("-", "").lower() == norm_id:
                                target_info = minfo
                                break

                if not target_info:
                    target_info = self._lookup_migration_entry(target_id)

                disp_title = (target_info.get("title") if target_info else None) or target_title or r.get("text")
                if target_info and target_info.get("node_type") == "database":
                    simple_html = self._render_database_simple_link(
                        target_info,
                        candidate_ids=[target_id] if target_id else None,
                        label=disp_title,
                    )
                    if simple_html:
                        links.append(simple_html)
                    else:
                        db_url = target_info.get("url") or f"{self.confluence_base_url}/database/{target_info.get('confluence_id')}"
                        links.append(f'<a href="{html.escape(db_url)}" data-card-appearance="inline">{html.escape(db_url)}</a>')
                elif self._is_aggregated_row_entry(target_info):
                    links.append(
                        self._render_aggregated_row_link(
                            target_info,
                            label=disp_title,
                            current_space_key=getattr(self, "space_key", ""),
                        )
                    )
                elif (skipped_info := self._lookup_skipped_db_row(target_id)):
                    links.append(self._render_skipped_db_row_link(skipped_info, label=disp_title or skipped_info.get("title")))
                elif disp_title:
                    escaped_title = html.escape(disp_title)
                    if not target_info and getattr(self, "emit_unresolved_markers", False) and norm_id:
                        ext_url = f"https://www.notion.so/{norm_id}" if len(norm_id) == 32 else ""
                        if ext_url:
                            ph = f'<a href="{html.escape(ext_url)}">{escaped_title}</a>（⚠️ 移行対象外ページ）'
                        else:
                            ph = f'<span>{escaped_title}（⚠️ 移行対象外ページ）</span>'
                        links.append(
                            self._wrap_unresolved_marker(
                                "mention",
                                ph,
                                {
                                    "target_notion_id": norm_id,
                                    "target_raw_title": disp_title,
                                    "link_label": disp_title,
                                },
                            )
                        )
                    else:
                        ri_page_xml = format_ri_page(
                            disp_title,
                            target_info=target_info,
                            current_space_key=getattr(self, "space_key", ""),
                        )
                        links.append(
                            f'<ac:link ac:card-appearance="inline">'
                            f'{ri_page_xml}'
                            f'<ac:link-body>{escaped_title}</ac:link-body>'
                            f'</ac:link>'
                        )
                else:
                    links.append(f'🔗 <em>{target_id[:8]}...</em>')
            return ", ".join(links)

        elif p_type == "rollup":
            r_type = prop.get("rollup_type")
            if r_type == "array":
                items = prop.get("items", [])
                if not items:
                    return "-"
                rendered_items = []
                for it in items:
                    rendered_items.append(self.format_property_for_confluence(it))
                return " ".join(rendered_items)
            elif r_type == "number":
                val = prop.get("value")
                return str(val) if val is not None else "-"
            elif r_type == "date":
                st = prop.get("start")
                return f"📅 {html.escape(st)}" if st else "-"
            else:
                val = prop.get("value")
                return html.escape(str(val)) if val is not None else "-"

        elif p_type in ("title", "rich_text", "text", "number", "email", "phone_number", "formula"):
            if p_type in ("rich_text", "text") and isinstance(prop.get("rich_text"), list) and prop.get("rich_text"):
                rendered_rt = self.convert_rich_text(prop["rich_text"])
                if rendered_rt:
                    return rendered_rt.replace("\r\n", "<br/>").replace("\n", "<br/>").replace("\r", "<br/>")
            val = prop.get("value")
            if val is None:
                return "-"
            s_val = str(val)
            if p_type in ("rich_text", "text") and ("\n" in s_val or "\r" in s_val):
                return html.escape(s_val).replace("\r\n", "<br/>").replace("\n", "<br/>").replace("\r", "<br/>")
            return html.escape(s_val)

        else:
            val = prop.get("value")
            return html.escape(str(val)) if val is not None else "-"

    def convert_rich_text(
        self,
        rich_text_list: List[Dict[str, Any]],
        default_color: str = "default",
        suppress_bg_color: Optional[str] = None,
    ) -> str:
        """Notionのrich_text配列をConfluence Storage FormatのXHTML文字列に変換する。
        メンション（日付、ページ、データベース、ユーザー、リンクプレビュー等）や書式、カラーも完全サポート。"""
        if not rich_text_list:
            return ""
        norm_suppress = (
            "green_background"
            if suppress_bg_color == "teal_background"
            else (suppress_bg_color.lower().strip() if suppress_bg_color else None)
        )

        result = []
        for item in rich_text_list:
            item_type = item.get("type", "text")

            # 1. メンション記法 (mention) の処理
            if item_type == "mention":
                mention_data = item.get("mention", {})
                m_type = mention_data.get("type")

                # 1-a. 日付メンション (<time datetime="YYYY-MM-DD" />)
                if m_type == "date":
                    date_info = mention_data.get("date", {})
                    start_date = date_info.get("start", "")
                    end_date = date_info.get("end")
                    if start_date:
                        date_val = str(start_date).split("T")[0]
                        from src.timezone_util import format_iso_datetime
                        s_time = f" {format_iso_datetime(start_date, tz=self.timezone, fmt='%H:%M %Z')}" if "T" in str(start_date) else ""
                        if end_date:
                            end_val = str(end_date).split("T")[0]
                            e_time = f" {format_iso_datetime(end_date, tz=self.timezone, fmt='%H:%M %Z')}" if "T" in str(end_date) else ""
                            time_html = f'<time datetime="{date_val}" />{s_time} → <time datetime="{end_val}" />{e_time}'
                        else:
                            time_html = f'<time datetime="{date_val}" />{s_time}'
                        result.append(time_html)
                        continue

                # 1-b. ページメンション (<ac:link ac:card-appearance="inline">)
                elif m_type == "page":
                    target_page_id = mention_data.get("page", {}).get("id", "")
                    norm_id = target_page_id.replace("-", "").lower()
                    target_title = None
                    target_info = self._lookup_migration_entry(target_page_id)
                    if target_info and target_info.get("title"):
                        target_title = target_info.get("title")
                    elif self.id_to_title_map:
                        target_title = self.id_to_title_map.get(target_page_id) or self.id_to_title_map.get(norm_id)
                    if not target_title:
                        target_title = item.get("plain_text", "").replace("@", "").strip() or "Page"

                    skipped_info = self._lookup_skipped_db_row(target_page_id) if not target_info else None
                    if skipped_info:
                        result.append(self._render_skipped_db_row_link(skipped_info, label=target_title))
                        continue

                    if self._is_aggregated_row_entry(target_info):
                        result.append(
                            self._render_aggregated_row_link(
                                target_info,
                                label=target_title,
                                current_space_key=getattr(self, "space_key", ""),
                            )
                        )
                        continue

                    escaped_title = html.escape(target_title)
                    if (
                        not target_info
                        and (
                            item.get("_is_unresolved_external_page")
                            or (
                                getattr(self, "emit_unresolved_markers", False)
                                and norm_id
                                and norm_id != str(getattr(self, "current_node_id", "") or "").replace("-", "").lower()
                            )
                        )
                    ):
                        m_href = (item.get("href") or "").strip()
                        if m_href.startswith(("http://", "https://")):
                            ext_url = m_href
                        elif m_href.startswith("/"):
                            ext_url = f"https://www.notion.so{m_href}"
                        elif norm_id and len(norm_id) == 32:
                            ext_url = f"https://www.notion.so/{norm_id}"
                        else:
                            ext_url = ""
                        if ext_url:
                            ph = f'<a href="{html.escape(ext_url)}">{escaped_title}</a>（⚠️ 移行対象外ページ）'
                        else:
                            ph = f'<span>{escaped_title}（⚠️ 移行対象外ページ）</span>'
                        result.append(
                            self._wrap_unresolved_marker(
                                "mention",
                                ph,
                                {
                                    "target_notion_id": norm_id,
                                    "target_raw_title": target_title,
                                    "link_label": target_title,
                                },
                            )
                        )
                        continue

                    ri_page_xml = format_ri_page(
                        target_title,
                        target_info=target_info,
                        current_space_key=getattr(self, "space_key", ""),
                    )
                    link_html = (
                        f'<ac:link ac:card-appearance="inline">'
                        f'{ri_page_xml}'
                        f'<ac:link-body>{escaped_title}</ac:link-body>'
                        f'</ac:link>'
                    )
                    result.append(link_html)
                    continue

                # 1-c. データベースメンション (<ac:link ac:card-appearance="inline">)
                elif m_type == "database":
                    target_db_id = mention_data.get("database", {}).get("id", "")
                    norm_id = target_db_id.replace("-", "").lower()
                    target_title = None
                    target_info = self._lookup_migration_entry(target_db_id)
                    simple_html = self._render_database_simple_link(
                        target_info,
                        candidate_ids=[target_db_id] if target_db_id else None,
                    )
                    if simple_html:
                        link_html = simple_html
                    else:
                        if target_info and target_info.get("title"):
                            target_title = target_info.get("title")
                        elif self.id_to_title_map:
                            target_title = self.id_to_title_map.get(target_db_id) or self.id_to_title_map.get(norm_id)
                        if not target_title:
                            target_title = item.get("plain_text", "").replace("@", "").strip() or "Database"

                        escaped_title = html.escape(target_title)
                        if not target_info and getattr(self, "emit_unresolved_markers", False) and norm_id:
                            ext_url = f"https://www.notion.so/{norm_id}" if len(norm_id) == 32 else ""
                            if ext_url:
                                ph = f'<a href="{html.escape(ext_url)}">{escaped_title}</a>（⚠️ 移行対象外ページ）'
                            else:
                                ph = f'<span>{escaped_title}（⚠️ 移行対象外ページ）</span>'
                            link_html = self._wrap_unresolved_marker(
                                "mention",
                                ph,
                                {
                                    "target_notion_id": norm_id,
                                    "target_raw_title": target_title,
                                    "link_label": target_title,
                                },
                            )
                        else:
                            ri_page_xml = format_ri_page(
                                target_title,
                                target_info=target_info,
                                current_space_key=getattr(self, "space_key", ""),
                            )
                            link_html = (
                                f'<ac:link ac:card-appearance="inline">'
                                f'{ri_page_xml}'
                                f'<ac:link-body>{escaped_title}</ac:link-body>'
                                f'</ac:link>'
                            )
                    result.append(link_html)
                    continue

                # 1-d. ユーザーメンション
                elif m_type == "user":
                    user_info = mention_data.get("user", {})
                    user_id = user_info.get("id")
                    user_name = user_info.get("name") or item.get("plain_text", "")
                    user_email = user_info.get("person", {}).get("email") if isinstance(user_info.get("person"), dict) else None
                    if user_name.startswith("@"):
                        user_name = user_name[1:]
                    if self.user_mapper:
                        mention_html = self.user_mapper.format_mention(user_id=user_id, email=user_email, name=user_name)
                        result.append(mention_html)
                    else:
                        disp_name = resolve_fallback_user_label(name=user_name, email=user_email, user_id=user_id) or DELETED_USER_LABEL
                        escaped_name = html.escape(disp_name)
                        result.append(f'<strong>@{escaped_name}</strong>')
                    continue

                # 1-e. リンクプレビューメンション
                elif m_type == "link_preview":
                    lp_obj = mention_data.get("link_preview") or {}
                    url = lp_obj.get("url", "")
                    if url:
                        result.append(f'<a href="{html.escape(url)}" data-card-appearance="inline">{html.escape(url)}</a>')
                        continue

            # 2. インライン数式 (equation) の処理
            elif item_type == "equation":
                expr = item.get("equation", {}).get("expression", "") or item.get("plain_text", "")
                result.append(f'<code>{html.escape(expr)}</code>')
                continue

            # 3. 通常テキスト (text) の処理
            content = item.get("text", {}).get("content", "") or item.get("plain_text", "")
            if not content:
                continue

            escaped = html.escape(content).replace("\n", "<br />")
            annotations = item.get("annotations", {})

            if annotations.get("code"):
                escaped = f"<code>{escaped}</code>"
            if annotations.get("bold"):
                escaped = f"<strong>{escaped}</strong>"
            if annotations.get("italic"):
                escaped = f"<em>{escaped}</em>"
            if annotations.get("underline"):
                escaped = f"<u>{escaped}</u>"
            if annotations.get("strikethrough"):
                escaped = f"<s>{escaped}</s>"

            # テキストカラー / 背景色
            color = annotations.get("color", "default")
            if color == "default" and default_color != "default":
                color = default_color
            if color and color != "default":
                if color == "teal":
                    color = "green"
                elif color == "teal_background":
                    color = "green_background"
                if norm_suppress and color == norm_suppress:
                    color = "default"
                elif color in NOTION_TEXT_COLOR_MAP:
                    escaped = f'<span style="color: {NOTION_TEXT_COLOR_MAP[color]};">{escaped}</span>'
                elif color in NOTION_BG_COLOR_MAP:
                    escaped = f'<span style="background-color: {NOTION_BG_COLOR_MAP[color]}; padding: 2px 4px; border-radius: 3px;">{escaped}</span>'

            # リンク
            text_obj = item.get("text") or {}
            link_obj = text_obj.get("link") or {}
            href = link_obj.get("url") if isinstance(link_obj, dict) else None
            if (not href or href.strip() == "#") and item.get("href"):
                if not href or _is_external_non_notion_http_url(item.get("href")):
                    href = item.get("href")
            item_page_id = item.get("page_id")
            if href or item_page_id:
                is_external_http_non_notion = _is_external_non_notion_http_url(href)
                if is_external_http_non_notion and not item.get("_is_unresolved_external_page"):
                    result.append(f'<a href="{html.escape(href)}">{escaped}</a>')
                    continue

                # Notion内部リンク / クロスブロックリンク（UUID検出）
                target_uuid = None
                target_title = None
                target_info = None
                anchor_name = None

                if href and "#" in href and not is_external_http_non_notion:
                    anchor_part = urllib.parse.unquote(href.split("#", 1)[1].strip())
                    if anchor_part:
                        norm_anchor = anchor_part.replace("-", "").lower()
                        if hasattr(self, "current_page_block_anchors") and (
                            anchor_part in self.current_page_block_anchors
                            or norm_anchor in self.current_page_block_anchors
                        ):
                            anchor_name = self.current_page_block_anchors.get(anchor_part) or self.current_page_block_anchors.get(norm_anchor)
                        else:
                            anchor_name = anchor_part

                candidate_uuids = []
                if item_page_id:
                    candidate_uuids.append(item_page_id.replace("-", "").lower())
                if href and not is_external_http_non_notion:
                    for u in extract_uuids(href):
                        u_norm = u.replace("-", "").lower()
                        if u_norm not in candidate_uuids:
                            candidate_uuids.append(u_norm)

                # 候補UUIDからページまたはDBの情報を探索 (migration_map + external_migration_map)
                for c_uid in candidate_uuids:
                    for key in (c_uid, f"{c_uid[:8]}-{c_uid[8:12]}-{c_uid[12:16]}-{c_uid[16:20]}-{c_uid[20:]}"):
                        if self.id_to_title_map and key in self.id_to_title_map:
                            target_title = self.id_to_title_map[key]
                    ext_or_cur = self._lookup_migration_entry(c_uid)
                    if ext_or_cur:
                        target_info = ext_or_cur
                    if target_title or target_info:
                        target_uuid = c_uid
                        break

                # 自ページIDとの直接一致判定 (id_to_title_map未登録時や同一ページ内リンクの確実な解決)
                if not target_title and not target_info and getattr(self, "current_node_id", None):
                    curr_norm = self.current_node_id.replace("-", "").lower()
                    if curr_norm in candidate_uuids:
                        target_uuid = curr_norm
                        target_title = getattr(self, "current_page_title", None)

                # href にアンカー (#) が含まれる場合の自ページ判定
                # ※ 外部URL（例: https://talk.worksmobile.com/# や https://example.com/doc#sec）を
                #   自ページリンクとして誤認しないよう、相対アンカー (#...) のみに限定する
                if not target_title and not target_info and href and href.startswith("#"):
                    target_uuid = (getattr(self, "current_node_id", None) or "").replace("-", "").lower()
                    target_title = getattr(self, "current_page_title", None)

                if target_info and target_info.get("node_type") == "database":
                    simple_html = self._render_database_simple_link(
                        target_info,
                        candidate_ids=candidate_uuids or ([target_uuid] if target_uuid else None),
                        link_body_html=escaped,
                    )
                    if simple_html:
                        escaped = simple_html
                    else:
                        db_url = target_info.get("web_url") or target_info.get("url") or f"{self.confluence_base_url}/database/{target_info.get('confluence_id')}"
                        escaped = f'<a href="{html.escape(db_url)}" data-card-appearance="inline">{html.escape(db_url)}</a>'
                elif not target_info and (skipped_info := self._lookup_skipped_db_row(target_uuid)):
                    raw_label = re.sub(r"<[^>]+>", "", (item.get("plain_text") or (item.get("text") or {}).get("content", ""))).strip()
                    escaped = self._render_skipped_db_row_link(skipped_info, label=raw_label or target_title)
                elif self._is_aggregated_row_entry(target_info):
                    raw_label = re.sub(r"<[^>]+>", "", (item.get("plain_text") or (item.get("text") or {}).get("content", ""))).strip()
                    escaped = self._render_aggregated_row_link(
                        target_info,
                        label=raw_label or target_info.get("title") or target_title,
                        current_space_key=getattr(self, "space_key", ""),
                    )
                elif target_info or (not item.get("_is_unresolved_external_page") and (target_title or (href and href.startswith("#")))):
                    disp_title = (target_info.get("title") if target_info else None) or target_title or getattr(self, "current_page_title", "") or escaped
                    escaped_title = html.escape(disp_title)

                    cur_space_key = str(getattr(self, "space_key", "") or "").strip()
                    tgt_space_key = resolve_target_space_key(target_info)
                    is_cross_space = bool(cur_space_key and tgt_space_key and tgt_space_key != cur_space_key)

                    # 自ページ（現在変換中のページ）へのリンクかどうか判定
                    is_self_page = False
                    if href and href.startswith("#"):
                        is_self_page = True
                    elif is_cross_space:
                        is_self_page = False
                    elif target_uuid and getattr(self, "current_node_id", None):
                        norm_target = target_uuid.replace("-", "").lower()
                        norm_current = self.current_node_id.replace("-", "").lower()
                        if norm_target == norm_current:
                            is_self_page = True
                    elif disp_title and getattr(self, "current_page_title", None):
                        curr_t = self.current_page_title.strip()
                        disp_t = disp_title.strip()
                        if curr_t == disp_t:
                            is_self_page = True
                        else:
                            clean_curr = re.sub(r"\s*\(\d+\)$", "", curr_t).rstrip(".")
                            clean_disp = re.sub(r"\s*\(\d+\)$", "", disp_t).rstrip(".")
                            if clean_curr == clean_disp:
                                is_self_page = True

                    raw_plain = (item.get("plain_text") or (item.get("text") or {}).get("content", "")).strip()
                    clean_plain = re.sub(r"<[^>]+>", "", raw_plain).strip()

                    # 明示的なアンカー修復マッピングの適用 (InPageLinkRepairer / Notion API修復連携)
                    if is_self_page and not anchor_name and hasattr(self, "explicit_link_anchors"):
                        key = (getattr(self, "current_node_id", ""), clean_plain)
                        if key in self.explicit_link_anchors:
                            anchor_name = self.explicit_link_anchors[key]
                            if hasattr(self, "referenced_anchors"):
                                self.referenced_anchors.add(anchor_name)

                    # 自ページ内リンクでアンカーが未設定の場合（Notion HTMLエクスポートで#フラグメントが欠落した場合の救済）:
                    # リンクテキストが現在のページの見出しと一致すれば、見出しアンカーを自動補完
                    if is_self_page and not anchor_name and hasattr(self, "current_page_headings") and self.current_page_headings:
                        if clean_plain in self.current_page_headings:
                            anchor_name = clean_plain

                    # 自ページ内リンクで依然としてアンカーが未解決の場合、修復候補リストに記録
                    if is_self_page and not anchor_name:
                        cand = {
                            "page_id": getattr(self, "current_node_id", ""),
                            "page_title": getattr(self, "current_page_title", ""),
                            "block_id": getattr(self, "current_block_id", None),
                            "link_text": clean_plain or raw_plain,
                            "href": href,
                            "status": "unresolved_in_page_link",
                        }
                        with self._state_lock:
                            if not hasattr(self, "inpage_repair_candidates"):
                                self.inpage_repair_candidates = []
                            if not any(
                                c.get("page_id") == cand["page_id"]
                                and c.get("link_text") == cand["link_text"]
                                and c.get("block_id") == cand["block_id"]
                                for c in self.inpage_repair_candidates
                            ):
                                self.inpage_repair_candidates.append(cand)

                    # ページ内リンク（アンカー指定あり、または同一自ページへのリンク）および
                    # 表示名がリンク先ページ名と異なるカスタム表示名リンクは、Confluenceがインラインカード化して
                    # アンカーや表示テキストを上書きするのを防ぐため card-appearance を付与しない。
                    # 表示名とページ名が一致する別ページリンクのみプレビュー可能なインラインカードにする。
                    is_in_page_link = bool(anchor_name or is_self_page)
                    card_attr = (
                        ' ac:card-appearance="inline"'
                        if should_use_inline_card_for_link(clean_plain, disp_title, is_in_page_link=is_in_page_link)
                        else ""
                    )
                    anchor_attr = f' ac:anchor="{html.escape(anchor_name)}"' if anchor_name else ""
                    if (
                        not target_info
                        and not is_self_page
                        and getattr(self, "emit_unresolved_markers", False)
                        and (target_uuid or candidate_uuids)
                    ):
                        norm_target_uid = (target_uuid or candidate_uuids[0] or "").replace("-", "").lower()
                        if href and href.startswith(("http://", "https://")):
                            ext_url = href
                        elif href and href.startswith("/"):
                            ext_url = f"https://www.notion.so{href}"
                        elif len(norm_target_uid) == 32:
                            ext_url = f"https://www.notion.so/{norm_target_uid}"
                        else:
                            ext_url = ""
                        if ext_url:
                            ph = f'<a href="{html.escape(ext_url)}">{escaped}</a>（⚠️ 移行対象外ページ）'
                        else:
                            ph = f'<span>{escaped}（⚠️ 移行対象外ページ）</span>'
                        escaped = self._wrap_unresolved_marker(
                            "page_link",
                            ph,
                            {
                                "target_notion_id": target_uuid or candidate_uuids[0],
                                "target_raw_title": clean_plain or disp_title or "",
                                "link_label": clean_plain or disp_title or "",
                                "anchor": anchor_name or "",
                            },
                        )
                    else:
                        ri_page_xml = (
                            ""
                            if (is_self_page and anchor_name)
                            else format_ri_page(
                                disp_title,
                                target_info=target_info,
                                current_space_key=cur_space_key,
                            )
                        )
                        escaped = (
                            f'<ac:link{card_attr}{anchor_attr}>'
                            f'{ri_page_xml}'
                            f'<ac:link-body>{escaped}</ac:link-body>'
                            f'</ac:link>'
                        )
                elif item.get("_is_unresolved_external_page") and not target_info:
                    raw_label = re.sub(r"<[^>]+>", "", (item.get("plain_text") or (item.get("text") or {}).get("content", ""))).strip()
                    if href and href.startswith(("http://", "https://")):
                        ph = f'<a href="{html.escape(href)}">{escaped}</a>（⚠️ 移行対象外ページ）'
                    elif href and href.startswith("/"):
                        abs_url = f"https://www.notion.so{href}"
                        ph = f'<a href="{html.escape(abs_url)}">{escaped}</a>（⚠️ 移行対象外ページ）'
                    else:
                        ph = f'<span>{escaped}（⚠️ 移行対象外ページ）</span>'
                    escaped = self._wrap_unresolved_marker(
                        "page_link",
                        ph,
                        {
                            "target_notion_id": target_uuid or (candidate_uuids[0] if candidate_uuids else ""),
                            "target_raw_title": raw_label or target_title or "",
                            "link_label": raw_label or target_title or "",
                            "anchor": anchor_name or "",
                        },
                    )
                elif href:
                    safe_href = f"https://www.notion.so{href}" if href.startswith("/") else href
                    if (
                        getattr(self, "emit_unresolved_markers", False)
                        and _is_notion_web_url(safe_href)
                        and (pref_uid := _extract_notion_url_preferred_uuid(safe_href) or (candidate_uuids[0] if candidate_uuids else ""))
                        and len(pref_uid) == 32
                    ):
                        raw_label = re.sub(
                            r"<[^>]+>",
                            "",
                            (item.get("plain_text") or (item.get("text") or {}).get("content", "")),
                        ).strip()
                        ph = f'<a href="{html.escape(safe_href)}">{escaped}</a>（⚠️ 移行対象外ページ）'
                        escaped = self._wrap_unresolved_marker(
                            "page_link",
                            ph,
                            {
                                "target_notion_id": pref_uid,
                                "target_raw_title": raw_label or "",
                                "link_label": raw_label or "",
                                "anchor": anchor_name or "",
                            },
                        )
                    else:
                        escaped = f'<a href="{html.escape(safe_href)}">{escaped}</a>'

            result.append(escaped)

        return "".join(result)

    def _normalize_block_color(self, color: Optional[str]) -> str:
        """ブロック単位の色指定を正規化する（teal系→green系、default_background→default）。"""
        if not color:
            return "default"
        c = str(color).strip().lower()
        if not c or c in ("default", "default_background"):
            return "default"
        if c == "teal":
            return "green"
        if c == "teal_background":
            return "green_background"
        return c

    def _is_background_color(self, color: Optional[str]) -> bool:
        """ブロック単位の色指定が背景色（xxx_background）であるか判定する。"""
        return self._normalize_block_color(color) in NOTION_BG_COLOR_MAP

    def _render_bg_panel_macro(self, bg_color: str, body_html: str) -> str:
        """ブロック（行単位）背景色を Confluence Cloud で幅100%描画される panel マクロでラップする。"""
        norm = self._normalize_block_color(bg_color)
        bg_hex = NOTION_BG_COLOR_MAP.get(norm, CALLOUT_PANEL_COLORS["default"]["bg"])
        color_key = norm[:-len("_background")] if norm.endswith("_background") else norm
        border_hex = CALLOUT_PANEL_COLORS.get(color_key, CALLOUT_PANEL_COLORS["default"])["border"]
        safe_body = body_html if body_html else "<p></p>"
        return (
            f'<ac:structured-macro ac:name="panel">'
            f'<ac:parameter ac:name="bgColor">{bg_hex}</ac:parameter>'
            f'<ac:parameter ac:name="borderColor">{border_hex}</ac:parameter>'
            f'<ac:rich-text-body>{safe_body}</ac:rich-text-body>'
            f'</ac:structured-macro>'
        )

    def _get_block_style_attr(self, color: str, base_padding: str = "6px 10px") -> Tuple[str, str]:
        """ブロックレベルの色指定から、タグのstyle属性とインライン用default_colorを返す。
        - 背景色(xxx_background): panelマクロでラップするためstyle属性は付与せず、インライン重複を防ぐためdefault_colorは'default'とする。
        - 文字色(xxx): 行全体に文字色スタイルを適用し、default_colorとしても引き継ぐ。
        """
        norm = self._normalize_block_color(color)
        if norm == "default":
            return "", "default"

        if norm in NOTION_BG_COLOR_MAP:
            return "", "default"
        elif norm in NOTION_TEXT_COLOR_MAP:
            txt_hex = NOTION_TEXT_COLOR_MAP[norm]
            style_attr = f' style="color: {txt_hex};"'
            return style_attr, norm
        return "", "default"

    def _collect_page_anchors(self, blocks: List[Dict[str, Any]]) -> None:
        """ページ内の見出しやブロックからアンカー名およびブロックIDマッピングを事前抽出する。"""
        if not blocks:
            return
        for b in blocks:
            if not isinstance(b, dict):
                continue
            b_type = b.get("type")
            b_id = b.get("id")

            # ブロック内のリンクから参照されているアンカーを抽出
            data_dict = b.get(b_type, {}) if isinstance(b.get(b_type), dict) else {}
            for rt in data_dict.get("rich_text", []):
                link_obj = (rt.get("text") or {}).get("link") or {}
                url = link_obj.get("url") if isinstance(link_obj, dict) else None
                if not url and rt.get("href"):
                    url = rt.get("href")
                if url and "#" in url and not _is_external_non_notion_http_url(url):
                    anchor = urllib.parse.unquote(url.split("#", 1)[1].strip())
                    if anchor:
                        self.referenced_anchors.add(anchor)
                        self.referenced_anchors.add(anchor.replace("-", "").lower())

            if b_type in ("heading_1", "heading_2", "heading_3", "heading_4"):
                rich_texts = data_dict.get("rich_text", [])
                raw_text = "".join(t.get("plain_text", "") for t in rich_texts).strip()
                clean_text = re.sub(r"<[^>]+>", "", raw_text).strip()
                if clean_text:
                    self.current_page_headings.add(clean_text)
                    if b_id:
                        self.current_page_block_anchors[b_id] = clean_text
                        norm_id = b_id.replace("-", "").lower()
                        self.current_page_block_anchors[norm_id] = clean_text
            elif b_id:
                norm_id = b_id.replace("-", "").lower()
                self.current_page_block_anchors[b_id] = norm_id
                self.current_page_block_anchors[norm_id] = norm_id

            if b.get("children_blocks"):
                self._collect_page_anchors(b["children_blocks"])

    def blocks_to_storage_format(self, blocks: List[Dict[str, Any]], context_heading: str = "") -> str:
        """NotionブロックのリストをConfluence Storage Format (XHTML) に変換する。
        連続する箇条書き、番号付きリスト、ToDoリストを適切にタグでラップする。"""
        if not context_heading and not self.current_page_headings:
            self._collect_page_anchors(blocks)

        output = []
        current_list_type = None  # "bulleted", "numbered", "to_do"
        list_buffer = []
        current_heading = context_heading

        def flush_list():
            nonlocal current_list_type, list_buffer
            if not current_list_type:
                return
            if current_list_type == "bulleted":
                output.append("<ul>" + "".join(list_buffer) + "</ul>")
            elif current_list_type == "numbered":
                output.append("<ol>" + "".join(list_buffer) + "</ol>")
            elif current_list_type == "to_do":
                output.append(
                    '<ac:task-list>' + "".join(list_buffer) + '</ac:task-list>'
                )
            current_list_type = None
            list_buffer = []

        for b in blocks:
            if isinstance(b, dict):
                self.current_block_id = b.get("id")
            b_type = b.get("type")

            # リスト系の処理
            if b_type == "bulleted_list_item":
                if current_list_type != "bulleted":
                    flush_list()
                    current_list_type = "bulleted"
                b_color = b.get("bulleted_list_item", {}).get("color", "default")
                norm_bg = self._normalize_block_color(b_color) if self._is_background_color(b_color) else None
                style_attr, inline_color = self._get_block_style_attr(b_color, base_padding="2px 6px")
                text = self.convert_rich_text(
                    b.get("bulleted_list_item", {}).get("rich_text", []),
                    default_color=inline_color,
                    suppress_bg_color=norm_bg,
                )
                nested_html = ""
                if b.get("children_blocks"):
                    nested_html = self.blocks_to_storage_format(b["children_blocks"])
                if norm_bg:
                    body_parts = []
                    if text or not nested_html:
                        body_parts.append(f"<p>{text}</p>")
                    if nested_html:
                        body_parts.append(nested_html)
                    list_buffer.append(f"<li>{self._render_bg_panel_macro(norm_bg, ''.join(body_parts))}</li>")
                else:
                    list_buffer.append(f"<li{style_attr}>{text}{nested_html}</li>")
                continue

            elif b_type == "numbered_list_item":
                if current_list_type != "numbered":
                    flush_list()
                    current_list_type = "numbered"
                b_color = b.get("numbered_list_item", {}).get("color", "default")
                norm_bg = self._normalize_block_color(b_color) if self._is_background_color(b_color) else None
                style_attr, inline_color = self._get_block_style_attr(b_color, base_padding="2px 6px")
                text = self.convert_rich_text(
                    b.get("numbered_list_item", {}).get("rich_text", []),
                    default_color=inline_color,
                    suppress_bg_color=norm_bg,
                )
                nested_html = ""
                if b.get("children_blocks"):
                    nested_html = self.blocks_to_storage_format(b["children_blocks"])
                if norm_bg:
                    body_parts = []
                    if text or not nested_html:
                        body_parts.append(f"<p>{text}</p>")
                    if nested_html:
                        body_parts.append(nested_html)
                    list_buffer.append(f"<li>{self._render_bg_panel_macro(norm_bg, ''.join(body_parts))}</li>")
                else:
                    list_buffer.append(f"<li{style_attr}>{text}{nested_html}</li>")
                continue

            elif b_type == "to_do":
                todo_data = b.get("to_do", {})
                is_checked = todo_data.get("checked", False)
                status = "complete" if is_checked else "incomplete"
                b_color = todo_data.get("color", "default")
                norm_bg = self._normalize_block_color(b_color) if self._is_background_color(b_color) else None
                _, inline_color = self._get_block_style_attr(b_color, base_padding="2px 6px")
                text = self.convert_rich_text(
                    todo_data.get("rich_text", []),
                    default_color=inline_color,
                    suppress_bg_color=norm_bg,
                )
                nested_html = ""
                if b.get("children_blocks"):
                    nested_html = self.blocks_to_storage_format(b["children_blocks"])
                task_item_html = (
                    f'<ac:task><ac:task-status>{status}</ac:task-status><ac:task-body>{text}{nested_html}</ac:task-body></ac:task>'
                )
                if norm_bg:
                    flush_list()
                    output.append(self._render_bg_panel_macro(norm_bg, f'<ac:task-list>{task_item_html}</ac:task-list>'))
                else:
                    if current_list_type != "to_do":
                        flush_list()
                        current_list_type = "to_do"
                    list_buffer.append(task_item_html)
                continue

            # リスト以外のブロックが来たらバッファをフラッシュ
            flush_list()

            if b_type == "paragraph":
                p_data = b.get("paragraph", {})
                p_color = p_data.get("color", "default")
                norm_bg = self._normalize_block_color(p_color) if self._is_background_color(p_color) else None
                style_attr, inline_color = self._get_block_style_attr(p_color, base_padding="6px 10px")
                text = self.convert_rich_text(
                    p_data.get("rich_text", []),
                    default_color=inline_color,
                    suppress_bg_color=norm_bg,
                )
                children_html = ""
                if b.get("children_blocks"):
                    children_html = self.blocks_to_storage_format(b["children_blocks"])
                inner_html = f"<p{style_attr}>{text if text else '<br />'}</p>{children_html}"
                if norm_bg:
                    output.append(self._render_bg_panel_macro(norm_bg, inner_html))
                else:
                    output.append(inner_html)

            elif b_type in ("heading_1", "heading_2", "heading_3", "heading_4"):
                h_tag = f"h{b_type[-1]}"
                h_data = b.get(b_type, {})
                h_color = h_data.get("color", "default")
                norm_bg = self._normalize_block_color(h_color) if self._is_background_color(h_color) else None
                style_attr, inline_color = self._get_block_style_attr(h_color, base_padding="6px 10px")
                text = self.convert_rich_text(
                    h_data.get("rich_text", []),
                    default_color=inline_color,
                    suppress_bg_color=norm_bg,
                )
                current_heading = text
                raw_h_text = "".join(t.get("plain_text", "") for t in h_data.get("rich_text", [])).strip()
                clean_h_text = re.sub(r"<[^>]+>", "", raw_h_text).strip()
                b_id = b.get("id")
                anchor_macro = ""
                if clean_h_text:
                    anchor_macro += (
                        f'<ac:structured-macro ac:name="anchor">'
                        f'<ac:parameter ac:name="">{html.escape(clean_h_text)}</ac:parameter>'
                        f'</ac:structured-macro>'
                    )
                if b_id:
                    norm_id = b_id.replace("-", "").lower()
                    if norm_id and norm_id != clean_h_text:
                        anchor_macro += (
                            f'<ac:structured-macro ac:name="anchor">'
                            f'<ac:parameter ac:name="">{norm_id}</ac:parameter>'
                            f'</ac:structured-macro>'
                        )
                if h_data.get("is_toggleable") and b.get("children_blocks"):
                    children_html = self.blocks_to_storage_format(b["children_blocks"], context_heading=text)
                    param_title = clean_parameter_text(text) or "詳細"
                    inner_html = (
                        f'{anchor_macro}'
                        f'<ac:structured-macro ac:name="expand">'
                        f'<ac:parameter ac:name="title">{param_title}</ac:parameter>'
                        f'<ac:rich-text-body>{children_html if children_html else "<p></p>"}</ac:rich-text-body>'
                        f'</ac:structured-macro>'
                    )
                else:
                    inner_html = f"<{h_tag}{style_attr}>{anchor_macro}{text}</{h_tag}>"
                if norm_bg:
                    output.append(self._render_bg_panel_macro(norm_bg, inner_html))
                else:
                    output.append(inner_html)

            elif b_type == "table_of_contents":
                # Confluence 目次マクロ (TOC Macro)
                output.append(
                    '<ac:structured-macro ac:name="toc">'
                    '<ac:parameter ac:name="maxLevel">3</ac:parameter>'
                    '<ac:parameter ac:name="type">list</ac:parameter>'
                    '</ac:structured-macro>'
                )

            elif b_type == "column_list":
                # Confluence セクションマクロ (Section / Columns)
                columns_html = []
                for col in b.get("children_blocks", []):
                    col_content = self.blocks_to_storage_format(col.get("children_blocks", []))
                    columns_html.append(
                        f'<ac:structured-macro ac:name="column">'
                        f'<ac:rich-text-body>{col_content if col_content else "<p></p>"}</ac:rich-text-body>'
                        f'</ac:structured-macro>'
                    )
                output.append(
                    f'<ac:structured-macro ac:name="section">'
                    f'<ac:rich-text-body>{"".join(columns_html)}</ac:rich-text-body>'
                    f'</ac:structured-macro>'
                )

            elif b_type == "equation":
                # 数式ブロック: Confluence Cloud標準で100%エラーなく美しく表示するため高解像度画像として埋め込み
                expr = b.get("equation", {}).get("expression", "")
                block_id_short = b.get("id", "").replace("-", "")[:8]
                filename = b.get("_attachment_filename") or f"equation_{block_id_short}.png"
                if self.skip_attachments or b.get("_skipped_attachment"):
                    output.append(
                        f'<p><code>{html.escape(expr)}</code> <em>[数式画像省略]</em></p>'
                    )
                else:
                    output.append(
                        f'<p><ac:image ac:align="center">'
                        f'<ri:attachment ri:filename="{html.escape(filename)}" />'
                        f'</ac:image></p>'
                    )

            elif b_type == "code":
                code_data = b.get("code", {})
                lang = code_data.get("language", "text")
                raw_code = "".join(t.get("plain_text", "") for t in code_data.get("rich_text", []))
                caption_list = code_data.get("caption", [])
                caption_text = "".join(t.get("plain_text", "") for t in caption_list).strip() if caption_list else ""
                is_mermaid, _ = self.is_mermaid_code(lang, raw_code)

                if is_mermaid:
                    # Task B.8: 方式② Confluence codeマクロ (language: mermaid) による完全ローカル・外部API不要のネイティブ移行
                    macro_title = clean_parameter_text(caption_text or "📊 Mermaid ダイアグラム")
                    safe_cdata = raw_code.replace("]]>", "]]]]><![CDATA[>")
                    output.append(
                        f'<ac:structured-macro ac:name="code">'
                        f'<ac:parameter ac:name="language">mermaid</ac:parameter>'
                        f'<ac:parameter ac:name="title">{macro_title}</ac:parameter>'
                        f'<ac:parameter ac:name="linenumbers">true</ac:parameter>'
                        f'<ac:plain-text-body><![CDATA[{safe_cdata}]]></ac:plain-text-body>'
                        f'</ac:structured-macro>'
                    )
                else:
                    conf_lang = self.normalize_code_language(lang)
                    caption_html_str = self.convert_rich_text(caption_list) if caption_list else ""
                    caption_html = f"<p><em>{caption_html_str}</em></p>" if caption_html_str else ""
                    safe_cdata = raw_code.replace("]]>", "]]]]><![CDATA[>")
                    output.append(
                        f'<ac:structured-macro ac:name="code">'
                        f'<ac:parameter ac:name="language">{html.escape(conf_lang)}</ac:parameter>'
                        f'<ac:parameter ac:name="linenumbers">true</ac:parameter>'
                        f'<ac:plain-text-body><![CDATA[{safe_cdata}]]></ac:plain-text-body>'
                        f'</ac:structured-macro>{caption_html}'
                    )

            elif b_type == "quote":
                q_data = b.get("quote", {})
                q_color = q_data.get("color", "default")
                norm_bg = self._normalize_block_color(q_color) if self._is_background_color(q_color) else None
                style_attr, inline_color = self._get_block_style_attr(q_color, base_padding="8px 12px")
                text = self.convert_rich_text(
                    q_data.get("rich_text", []),
                    default_color=inline_color,
                    suppress_bg_color=norm_bg,
                )
                children_html = ""
                if b.get("children_blocks"):
                    children_html = self.blocks_to_storage_format(b["children_blocks"])
                inner_html = f"<blockquote{style_attr}><p>{text}</p>{children_html}</blockquote>"
                if norm_bg:
                    output.append(self._render_bg_panel_macro(norm_bg, inner_html))
                else:
                    output.append(inner_html)

            elif b_type == "callout":
                from src.icon_mapper import resolve_notion_icon_to_emoji
                callout_data = b.get("callout", {})
                color = self._normalize_block_color(callout_data.get("color", "default"))
                color_key = color.replace("_background", "").strip()
                color_info = CALLOUT_PANEL_COLORS.get(color_key, CALLOUT_PANEL_COLORS["default"])
                norm_bg = color if color in NOTION_BG_COLOR_MAP else None

                icon_obj = callout_data.get("icon") or {}
                emoji = resolve_notion_icon_to_emoji(icon_obj)
                text = self.convert_rich_text(callout_data.get("rich_text", []), suppress_bg_color=norm_bg)

                # Confluenceのinfoマクロに固定表示される(i)アイコンを排除し、
                # Notion本来のアイコン（絵文字・Notionアイコン）のみを単一表示するためpanelマクロを採用
                prefix = f"{emoji} " if emoji else ""
                full_text = f"{prefix}{text}" if text else (emoji or "")

                children_html = ""
                if b.get("children_blocks"):
                    children_html = self.blocks_to_storage_format(b["children_blocks"])

                body_parts = []
                if full_text:
                    body_parts.append(f"<p>{full_text}</p>")
                if children_html:
                    body_parts.append(children_html)
                if not body_parts:
                    body_parts.append("<p></p>")

                output.append(
                    f'<ac:structured-macro ac:name="panel">'
                    f'<ac:parameter ac:name="bgColor">{color_info["bg"]}</ac:parameter>'
                    f'<ac:parameter ac:name="borderColor">{color_info["border"]}</ac:parameter>'
                    f'<ac:rich-text-body>{"".join(body_parts)}</ac:rich-text-body>'
                    f'</ac:structured-macro>'
                )

            elif b_type == "toggle":
                toggle_data = b.get("toggle", {})
                t_color = toggle_data.get("color", "default")
                norm_bg = self._normalize_block_color(t_color) if self._is_background_color(t_color) else None
                _, inline_color = self._get_block_style_attr(t_color, base_padding="6px 10px")
                title_text = (
                    self.convert_rich_text(
                        toggle_data.get("rich_text", []),
                        default_color=inline_color,
                        suppress_bg_color=norm_bg,
                    )
                    or "詳細"
                )
                param_title = clean_parameter_text(title_text) or "詳細"
                children_html = ""
                if b.get("children_blocks"):
                    children_html = self.blocks_to_storage_format(b["children_blocks"], context_heading=title_text)
                expand_html = (
                    f'<ac:structured-macro ac:name="expand">'
                    f'<ac:parameter ac:name="title">{param_title}</ac:parameter>'
                    f'<ac:rich-text-body>{children_html if children_html else "<p></p>"}</ac:rich-text-body>'
                    f'</ac:structured-macro>'
                )
                if norm_bg:
                    output.append(self._render_bg_panel_macro(norm_bg, expand_html))
                else:
                    output.append(expand_html)

            elif b_type == "divider":
                output.append("<hr />")

            elif b_type == "table":
                output.append(self._convert_simple_table(b))

            elif b_type == "child_page":
                child_title = b.get("child_page", {}).get("title", "Untitled Page")
                target_id = b.get("id")
                target_info = self._lookup_migration_entry(target_id)
                _norm_child_tid = str(target_id or "").replace("-", "").strip().lower()
                _has_exact_uuid = bool(re.fullmatch(r"[0-9a-f]{32}", _norm_child_tid))

                if (
                    not target_info
                    and hasattr(self, "migration_map")
                    and self.migration_map
                    and not (getattr(self, "emit_unresolved_markers", False) and _has_exact_uuid)
                    and not b.get("_is_unresolved_external_page")
                ):
                    # 2. タイトルによる探索（UUID 未確定または非レジストリモード時のみ）
                    for m in list(self.migration_map.values()):
                        if m.get("node_type") == "page":
                            m_title = m.get("title", "")
                            if (
                                m_title == child_title
                                or m_title.startswith(child_title)
                                or m_title.endswith(child_title)
                                or child_title in m_title
                            ):
                                target_info = m
                                break

                if not target_info and b.get("_is_unresolved_external_page"):
                    norm_tid = str(target_id or "").replace("-", "").strip().lower()
                    note_html = self._render_warning_note_macro(
                        f"移行対象外の外部ページ: {child_title}",
                        "<p>参照先ページがエクスポートZIPに含まれていないためリンクを解決できませんでした。</p>",
                    )
                    output.append(
                        self._wrap_unresolved_marker(
                            "link_to_page",
                            note_html,
                            {
                                "target_notion_id": norm_tid,
                                "target_raw_title": child_title,
                                "link_label": child_title,
                            },
                        )
                    )
                elif not target_info and getattr(self, "emit_unresolved_markers", False) and target_id:
                    norm_tid = str(target_id or "").replace("-", "").strip().lower()
                    escaped_title = html.escape(child_title)
                    ext_url = f"https://www.notion.so/{norm_tid}" if len(norm_tid) == 32 else ""
                    if ext_url:
                        ph = f'<p><a href="{html.escape(ext_url)}">{escaped_title}</a>（⚠️ 移行対象外ページ）</p>'
                    else:
                        ph = f'<p><span>{escaped_title}（⚠️ 移行対象外ページ）</span></p>'
                    output.append(
                        self._wrap_unresolved_marker(
                            "link_to_page",
                            ph,
                            {
                                "target_notion_id": norm_tid,
                                "target_raw_title": child_title,
                                "link_label": child_title,
                            },
                        )
                    )
                elif self._is_aggregated_row_entry(target_info):
                    disp_title = (target_info.get("title") if target_info else None) or child_title
                    output.append(
                        f"<p>{self._render_aggregated_row_link(target_info, label=disp_title, current_space_key=getattr(self, 'space_key', ''))}</p>"
                    )
                elif target_info and target_info.get("node_type") == "database":
                    simple_html = self._render_database_simple_link(
                        target_info,
                        candidate_ids=[target_id] if target_id else None,
                    )
                    if simple_html:
                        output.append(f"<p>{simple_html}</p>")
                    else:
                        disp_title = (target_info.get("title") if target_info else None) or child_title
                        escaped_title = html.escape(disp_title)
                        ri_page_xml = format_ri_page(
                            disp_title,
                            target_info=target_info,
                            current_space_key=getattr(self, "space_key", ""),
                        )
                        output.append(
                            f'<p><ac:link ac:card-appearance="inline">'
                            f'{ri_page_xml}'
                            f'<ac:link-body>{escaped_title}</ac:link-body>'
                            f'</ac:link></p>'
                        )
                else:
                    disp_title = (target_info.get("title") if target_info else None) or child_title
                    escaped_title = html.escape(disp_title)
                    ri_page_xml = format_ri_page(
                        disp_title,
                        target_info=target_info,
                        current_space_key=getattr(self, "space_key", ""),
                    )
                    output.append(
                        f'<p><ac:link ac:card-appearance="inline">'
                        f'{ri_page_xml}'
                        f'<ac:link-body>{escaped_title}</ac:link-body>'
                        f'</ac:link></p>'
                    )

            elif b_type == "child_database":
                if b.get("is_linked_database"):
                    # Notionのリンクされたデータベースビュー（Linked Database View）
                    data_sources = b.get("data_sources", [])
                    views_info = b.get("views", [])
                    source_name = data_sources[0].get("name", "") if data_sources else ""

                    candidate_ids = []
                    if b.get("database_id"):
                        candidate_ids.append(b.get("database_id"))
                    if b.get("id"):
                        candidate_ids.append(b.get("id"))
                    for ds in data_sources:
                        if isinstance(ds, dict) and ds.get("id"):
                            candidate_ids.append(ds.get("id"))

                    db_info = self._lookup_database_entry(candidate_ids, source_name=source_name, allow_page=True)

                    if db_info:
                        db_url = db_info.get("url")
                        if db_info.get("node_type") == "page" and not db_info.get("is_consolidated_alias"):
                            raw_disp_name = str(db_info.get("title") or source_name or "").strip()
                            if raw_disp_name:
                                ri_page_xml = format_ri_page(
                                    raw_disp_name,
                                    target_info=db_info,
                                    current_space_key=getattr(self, "space_key", ""),
                                )
                                output.append(
                                    '<ac:structured-macro ac:name="include">'
                                    f'<ac:parameter ac:name=""><ac:link>{ri_page_xml}</ac:link></ac:parameter>'
                                    '</ac:structured-macro>'
                                )
                            elif db_url:
                                escaped_db_url = html.escape(db_url)
                                output.append(
                                    f'<p><a href="{escaped_db_url}" data-card-appearance="inline">{escaped_db_url}</a></p>'
                                )
                            continue
                        if db_info.get("is_consolidated_alias") and db_url:
                            output.append(self.generate_database_view_embed(db_url, db_info.get("consolidated_view_id")))
                            continue
                        conf_views = db_info.get("views", {})

                        primary_view = views_info[0] if views_info else {}
                        v_name = primary_view.get("name", "")
                        v_type = primary_view.get("type", "")
                        v_config = primary_view.get("configuration", {}) or {}
                        group_by = v_config.get("group_by")

                        # Notionで Group by（グループ化）が設定されたビューの場合：
                        # Confluence Databasesには単一ビュー内でのGroup by機能がないため、
                        # ハイブリッド方式（未完了グループ: 未着手・進行中等は常時展開の見出し＋完了グループ: 完了等はExpandマクロ折りたたみ）として自動近似移植する
                        if group_by and group_by.get("property_name"):
                            prop_name = group_by.get("property_name")
                            open_groups = []
                            collapsed_groups = []
                            for cv_name, cv_id in conf_views.items():
                                if cv_name.startswith(f"{prop_name}: "):
                                    gval = cv_name[len(f"{prop_name}: "):]
                                    if any(done_word in gval for done_word in ("完了", "Done", "Closed", "アーカイブ")):
                                        collapsed_groups.append((gval, cv_id))
                                    else:
                                        open_groups.append((gval, cv_id))

                            if open_groups or collapsed_groups:
                                hybrid_parts = []
                                for gval, vid in open_groups:
                                    card = self.generate_database_view_embed(db_url, vid)
                                    hybrid_parts.append(f"<h3>📌 {html.escape(prop_name)}: {html.escape(gval)} (常時展開)</h3>\n{card}")
                                for gval, vid in collapsed_groups:
                                    card = self.generate_database_view_embed(db_url, vid)
                                    title_text = html.escape(f"📂 {prop_name}: {gval} (折りたたみ保管)")
                                    hybrid_parts.append(
                                        f'<ac:structured-macro ac:name="expand">'
                                        f'<ac:parameter ac:name="title">{title_text}</ac:parameter>'
                                        f'<ac:rich-text-body>{card}</ac:rich-text-body>'
                                        f'</ac:structured-macro>'
                                    )
                                output.append("\n".join(hybrid_parts))
                                continue

                        target_view_id = None
                        views_list = db_info.get("views_info", [])

                        if v_type == "board" or "ボード" in v_name:
                            board_group_field = group_by.get("property_name") if group_by else None
                            # 1. views_info から type == 'board' を最優先で検索
                            if views_list:
                                if board_group_field:
                                    target_view_id = next((v["id"] for v in views_list if v.get("type") == "board" and board_group_field in v.get("name", "")), None)
                                if not target_view_id:
                                    target_view_id = next((v["id"] for v in views_list if v.get("type") == "board"), None)

                            # 2. conf_views からフォールバック
                            if not target_view_id:
                                if board_group_field:
                                    target_view_id = next((vid for name, vid in conf_views.items() if board_group_field in name and ("ボード" in name or "board" in name.lower())), None)
                                if not target_view_id:
                                    target_view_id = next((vid for name, vid in conf_views.items() if "ボード" in name or "board" in name.lower()), None)

                        elif v_type == "gallery" or "ギャラリー" in v_name:
                            # 1. views_info から type == 'gallery' を最優先で検索
                            if views_list:
                                target_view_id = next((v["id"] for v in views_list if v.get("type") == "gallery"), None)
                            # 2. conf_views からフォールバック
                            if not target_view_id:
                                target_view_id = next((vid for name, vid in conf_views.items() if "ギャラリー" in name or "gallery" in name.lower()), None)

                        elif "未着手" in v_name:
                            target_view_id = next((vid for name, vid in conf_views.items() if "未着手" in name), None)
                        elif "進行中" in v_name:
                            target_view_id = next((vid for name, vid in conf_views.items() if "進行中" in name), None)
                        elif "完了" in v_name:
                            target_view_id = next((vid for name, vid in conf_views.items() if "完了" in name), None)
                        else:
                            if v_name and v_name in conf_views:
                                target_view_id = conf_views[v_name]
                            if not target_view_id:
                                target_view_id = next((vid for name, vid in conf_views.items() if "すべてのデータ" in name or "default" in name.lower()), None)
                            if not target_view_id and conf_views:
                                target_view_id = next(iter(conf_views.values()), None)

                        embed_html = self.generate_database_view_embed(db_url, target_view_id)

                        # 完了グループは方式A（Expandマクロ折りたたみ）でラップ（全体ビューであるboard/galleryは除外）
                        is_completed_group = (v_type not in ("board", "gallery")) and (
                            v_name == "完了" or "ステータス: 完了" in v_name or (": 完了" in v_name)
                        )
                        if is_completed_group:
                            output.append(
                                f'<ac:structured-macro ac:name="expand">'
                                f'<ac:parameter ac:name="title">📂 ステータス: 完了 (折りたたみ保管)</ac:parameter>'
                                f'<ac:rich-text-body>{embed_html}</ac:rich-text-body>'
                                f'</ac:structured-macro>'
                            )
                        else:
                            output.append(embed_html)
                    else:
                        db_label = source_name or b.get("database_id") or b.get("id") or "外部データベース"
                        if getattr(self, "fallback_db_view_table", False) and b.get("fallback_rows"):
                            output.append(self._render_fallback_db_table_html(b.get("fallback_rows", []), str(db_label)))
                        else:
                            norm_db_id = str(b.get("database_id") or b.get("id") or "").replace("-", "").strip().lower()
                            primary_v = views_info[0] if views_info else {}
                            v_cfg = primary_v.get("configuration", {}) or {}
                            gb = (v_cfg.get("group_by") or {}).get("property_name") if isinstance(v_cfg.get("group_by"), dict) else None
                            note_html = self._render_warning_note_macro(
                                f"未展開の外部データベース: {db_label}",
                                "<p>移行対象外（エクスポートZIP未収録）の外部データベースのため展開できませんでした。</p>",
                            )
                            output.append(
                                self._wrap_unresolved_marker(
                                    "db_view",
                                    note_html,
                                    {
                                        "target_notion_id": norm_db_id,
                                        "target_raw_title": str(source_name or db_label),
                                        "view_spec": {
                                            "name": primary_v.get("name", ""),
                                            "type": primary_v.get("type", ""),
                                            "group_by": gb or "",
                                        },
                                    },
                                )
                            )

                else:
                    db_title = b.get("database_title") or b.get("child_database", {}).get("title", "Untitled Database")
                    escaped_title = html.escape(db_title)
                    db_url = None
                    is_consolidated_alias = False
                    consolidated_view_id = None
                    cand_db_ids = [b.get("id")] if b.get("id") else []
                    lookup_db_name = (
                        ""
                        if str(db_title or "").strip().lower() in ("untitled", "untitled database", "(無題)", "無題")
                        else db_title
                    )
                    m_entry = self._lookup_database_entry(
                        cand_db_ids,
                        source_name=lookup_db_name,
                        allow_page=True,
                    )
                    if m_entry and m_entry.get("node_type") in ("database", "page"):
                        db_url = m_entry.get("url")
                        is_consolidated_alias = bool(m_entry.get("is_consolidated_alias"))
                        consolidated_view_id = m_entry.get("consolidated_view_id")

                    if b.get("_is_simple_link"):
                        simple_html = self._render_database_simple_link(
                            m_entry,
                            candidate_ids=cand_db_ids,
                        )
                        if simple_html:
                            output.append(f"<p>{simple_html}</p>")
                        elif not m_entry and (b.get("_is_unresolved_external_db") or getattr(self, "emit_unresolved_markers", False)):
                            norm_bid = str(b.get("id") or "").replace("-", "").strip().lower()
                            disp_db = db_title if lookup_db_name else (norm_bid or db_title)
                            note_html = self._render_warning_note_macro(
                                f"未展開の外部データベース: {disp_db}",
                                "<p>移行対象外（未移行サブツリー）のデータベースのため、後続実行で自動連結されます。</p>",
                            )
                            output.append(
                                self._wrap_unresolved_marker(
                                    "link_to_page_db",
                                    note_html,
                                    {
                                        "target_notion_id": norm_bid,
                                        "target_raw_title": db_title,
                                        "link_label": db_title,
                                        "is_simple_link": True,
                                    },
                                )
                            )
                        else:
                            ri_page_xml = format_ri_page(
                                db_title,
                                target_info=m_entry,
                                current_space_key=getattr(self, "space_key", ""),
                            )
                            output.append(
                                f'<p><ac:link ac:card-appearance="inline">'
                                f'{ri_page_xml}'
                                f'<ac:link-body>{escaped_title}</ac:link-body>'
                                f'</ac:link></p>'
                            )
                    elif db_url:
                        if is_consolidated_alias:
                            # 統合元DBの配置箇所は統合先DBの共通ビュー（未設定時はデフォルトビュー）埋め込みへ転換する
                            output.append(self.generate_database_view_embed(db_url, consolidated_view_id))
                        elif m_entry and m_entry.get("node_type") == "database":
                            # 通常のインラインDB配置も Confluence Databases の埋め込みビューとして出力（ZIP版と統一）
                            conf_views = m_entry.get("views") or {}
                            target_view_id = None
                            if conf_views:
                                target_view_id = next(
                                    (
                                        vid
                                        for name, vid in conf_views.items()
                                        if "すべてのデータ" in name or "default" in name.lower()
                                    ),
                                    None,
                                )
                                if not target_view_id:
                                    target_view_id = next(iter(conf_views.values()), None)
                            output.append(self.generate_database_view_embed(db_url, target_view_id))
                        else:
                            # フォールバックページ等の場合はインラインのスマートリンク（URL）として出力
                            escaped_db_url = html.escape(db_url)
                            output.append(
                                f'<p><a href="{escaped_db_url}" data-card-appearance="inline">{escaped_db_url}</a></p>'
                            )
                    elif not m_entry and (b.get("_is_unresolved_external_db") or getattr(self, "emit_unresolved_markers", False)):
                        norm_bid = str(b.get("id") or "").replace("-", "").strip().lower()
                        disp_db = db_title if lookup_db_name else (norm_bid or db_title)
                        note_html = self._render_warning_note_macro(
                            f"未展開の外部データベース: {disp_db}",
                            "<p>移行対象外（未移行サブツリー）のデータベースのため、後続実行で自動連結されます。</p>",
                        )
                        output.append(
                            self._wrap_unresolved_marker(
                                "link_to_page_db",
                                note_html,
                                {
                                    "target_notion_id": norm_bid,
                                    "target_raw_title": db_title,
                                },
                            )
                        )
                    else:
                        ri_page_xml = format_ri_page(
                            db_title,
                            target_info=m_entry,
                            current_space_key=getattr(self, "space_key", ""),
                        )
                        output.append(
                            f'<p><ac:link ac:card-appearance="inline">'
                            f'{ri_page_xml}'
                            f'<ac:link-body>{escaped_title}</ac:link-body>'
                            f'</ac:link></p>'
                        )

            elif b_type == "link_to_page":
                link_data = b.get("link_to_page", {})
                target_page_id = link_data.get("page_id") or link_data.get("database_id")
                saved_view_id = link_data.get("saved_view_id")
                db_url = link_data.get("db_url")

                # migration_map / external_migration_map からデータベース/ページ情報を逆引き
                db_info = None
                if target_page_id:
                    norm_id = target_page_id.replace("-", "").lower()
                    db_info = self._lookup_migration_entry(target_page_id)
                    if not db_info:
                        for store_name in ("migration_map", "external_migration_map"):
                            store = getattr(self, store_name, None)
                            if not store:
                                continue
                            for mid, minfo in list(store.items()):
                                if mid.replace("-", "").lower() == norm_id:
                                    db_info = minfo
                                    break
                            if db_info:
                                break

                if db_info and db_info.get("node_type") == "database":
                    db_url = db_info.get("url")
                    views = db_info.get("views", {})
                    active_context = (context_heading or current_heading).strip()
                    page_title_ctx = (getattr(self, "current_page_title", "") or "").strip()
                    combined_ctx = f"{active_context} {page_title_ctx}".strip()

                    # 見出し・トグル・ページタイトルの文脈に応じた最適なConfluence DatabasesビューIDの自動選択
                    if not saved_view_id and views:
                        act_lower = combined_ctx.lower()
                        if any(kw in act_lower for kw in ("ボード", "カンバン", "board")):
                            saved_view_id = next((vid for name, vid in views.items() if "ボード" in name or "board" in name.lower()), None)
                        elif any(kw in act_lower for kw in ("ギャラリー", "カード", "gallery")):
                            saved_view_id = next((vid for name, vid in views.items() if "ギャラリー" in name or "gallery" in name.lower()), None)
                        elif any(kw in act_lower for kw in ("リスト", "list", "テーブル", "table")):
                            saved_view_id = next((vid for name, vid in views.items() if "すべてのデータ" in name or "default" in name.lower()), None)
                        else:
                            # Group by / カテゴリフィルタービューの自動マッピング (見出し優先、なければページタイトルで一致判定)
                            for vname, vid in views.items():
                                clean_vname = vname.split(": ")[-1] if ": " in vname else vname
                                if clean_vname and (
                                    (active_context and clean_vname in active_context)
                                    or (page_title_ctx and len(clean_vname) >= 2 and clean_vname in page_title_ctx)
                                ):
                                    saved_view_id = vid
                                    break

                    output.append(self.generate_database_view_embed(db_url, saved_view_id))

                elif db_url:
                    output.append(self.generate_database_view_embed(db_url, saved_view_id))
                else:
                    target_title = db_info.get("title") if db_info else None
                    if not target_title and target_page_id and self.id_to_title_map:
                        norm_id = target_page_id.replace("-", "").lower()
                        hyph_id = (
                            f"{norm_id[:8]}-{norm_id[8:12]}-{norm_id[12:16]}-{norm_id[16:20]}-{norm_id[20:]}"
                            if len(norm_id) == 32
                            else ""
                        )
                        target_title = (
                            self.id_to_title_map.get(target_page_id)
                            or self.id_to_title_map.get(norm_id)
                            or (self.id_to_title_map.get(hyph_id) if hyph_id else None)
                        )
                    if target_page_id and not db_info and (skipped_info := self._lookup_skipped_db_row(target_page_id)):
                        output.append(f"<p>{self._render_skipped_db_row_link(skipped_info, label=target_title)}</p>")
                    elif self._is_aggregated_row_entry(db_info):
                        output.append(
                            f"<p>{self._render_aggregated_row_link(db_info, label=target_title or db_info.get('title'), current_space_key=getattr(self, 'space_key', ''))}</p>"
                        )
                    elif not db_info and b.get("_is_unresolved_external_db"):
                        norm_target_id = str(target_page_id or "").replace("-", "").strip().lower()
                        note_html = self._render_warning_note_macro(
                            f"未展開の外部データベース: {target_page_id}",
                            "<p>移行対象外（エクスポートZIP未収録）の外部データベースのため展開できませんでした。</p>",
                        )
                        output.append(
                            self._wrap_unresolved_marker(
                                "link_to_page_db",
                                note_html,
                                {
                                    "target_notion_id": norm_target_id,
                                    "target_raw_title": target_title or str(target_page_id),
                                    "link_label": target_title or str(target_page_id),
                                    "is_simple_link": True,
                                },
                            )
                        )
                    elif target_title:
                        escaped_title = html.escape(target_title)
                        if not db_info and getattr(self, "emit_unresolved_markers", False) and target_page_id:
                            norm_target_id = str(target_page_id or "").replace("-", "").strip().lower()
                            ext_url = f"https://www.notion.so/{norm_target_id}" if len(norm_target_id) == 32 else ""
                            if ext_url:
                                ph = f'<p><a href="{html.escape(ext_url)}">{escaped_title}</a>（⚠️ 移行対象外ページ）</p>'
                            else:
                                ph = f'<p><span>{escaped_title}（⚠️ 移行対象外ページ）</span></p>'
                            link_p = self._wrap_unresolved_marker(
                                "link_to_page",
                                ph,
                                {
                                    "target_notion_id": norm_target_id,
                                    "target_raw_title": target_title,
                                    "link_label": target_title,
                                },
                            )
                        else:
                            ri_page_xml = format_ri_page(
                                target_title,
                                target_info=db_info,
                                current_space_key=getattr(self, "space_key", ""),
                            )
                            link_p = (
                                f'<p><ac:link ac:card-appearance="inline">'
                                f'{ri_page_xml}'
                                f'<ac:link-body>{escaped_title}</ac:link-body>'
                                f'</ac:link></p>'
                            )
                        output.append(link_p)
                    elif b.get("_is_unresolved_external_page"):
                        norm_target_id = str(target_page_id or "").replace("-", "").strip().lower()
                        note_html = self._render_warning_note_macro(
                            f"移行対象外の外部ページ: {target_page_id}",
                            "<p>参照先ページがエクスポートZIPに含まれていないためリンクを解決できませんでした。</p>",
                        )
                        output.append(
                            self._wrap_unresolved_marker(
                                "link_to_page",
                                note_html,
                                {
                                    "target_notion_id": norm_target_id,
                                    "target_raw_title": str(target_title or target_page_id or ""),
                                },
                            )
                        )
                    else:
                        output.append(
                            f'<p>🔗 <em>Notionリンク: {target_page_id}</em></p>'
                        )

            elif b_type == "synced_block":
                synced_data = b.get("synced_block", {})
                synced_from = synced_data.get("synced_from")
                children_blocks = b.get("children_blocks", [])
                if children_blocks:
                    # 子ブロックが単一の synced_block の場合は多重枠線を避けてアンラップ
                    while (
                        len(children_blocks) == 1
                        and children_blocks[0].get("type") == "synced_block"
                        and children_blocks[0].get("children_blocks")
                    ):
                        children_blocks = children_blocks[0]["children_blocks"]
                    children_html = self.blocks_to_storage_format(children_blocks)
                    # Notionの同期ブロック風に、左端に薄紫のバーを配したコンテナとして描画
                    output.append(
                        f'<div style="border-left: 3px solid #8777D9; padding-left: 14px; margin: 12px 0;">'
                        f'{children_html}'
                        f'</div>'
                    )
                elif synced_from:
                    sync_orig_id = synced_from.get("block_id", "")
                    output.append(
                        self._render_warning_note_macro(
                            "未展開の外部同期ブロック",
                            f"<p>同期元（<code>{html.escape(sync_orig_id)}</code>）がHTMLエクスポートに含まれていないため本文を展開できませんでした。</p>",
                        )
                    )
                elif b.get("_is_external_synced_block"):
                    output.append(
                        self._render_warning_note_macro(
                            "未展開の外部同期ブロック",
                            "<p>同期元がHTMLエクスポートに含まれていないため本文を展開できませんでした。</p>",
                        )
                    )

            elif b_type in ("embed", "figma", "miro", "trello", "maps", "google_drive", "twitter", "gist", "codepen"):
                embed_data = b.get(b_type, {}) if isinstance(b.get(b_type), dict) else {}
                url = (embed_data.get("url") or "").strip()
                caption = self.convert_rich_text(embed_data.get("caption", []))
                caption_html = f"<p><em>{caption}</em></p>" if caption else ""
                if (
                    b.get("_is_unsupported_external_embed")
                    or b_type == "google_drive"
                    or not url
                    or is_broken_or_placeholder_url(url)
                    or classify_external_app_url(url) is not None
                ):
                    note_html = self._render_unsupported_external_embed_note(b)
                    if note_html:
                        output.append(note_html)
                elif b.get("_iframe_embed") or (
                    not any(svc in url.lower() for svc in ("figma.com", "maps.google", "codepen.io"))
                    and is_external_embed_webpage_url(url)
                ):
                    output.append(
                        self._render_iframe_embed_macro(
                            url,
                            label=str(b.get("_display_name") or url),
                            caption_html=caption_html,
                        )
                    )
                else:
                    # Confluenceのスマートリンク Embed カード + 直リンク
                    output.append(
                        f'<p><a href="{html.escape(url)}" data-card-appearance="embed">{html.escape(url)}</a></p>'
                        f'<p>🔗 <a href="{html.escape(url)}">{html.escape(url)}</a></p>'
                        f'{caption_html}'
                    )

            elif b_type == "link_preview":
                lp_data = b.get("link_preview", {}) if isinstance(b.get("link_preview"), dict) else {}
                url = (lp_data.get("url") or "").strip()
                if (
                    b.get("_is_unsupported_external_embed")
                    or not url
                    or is_broken_or_placeholder_url(url)
                    or classify_external_app_url(url) is not None
                ):
                    note_html = self._render_unsupported_external_embed_note(b)
                    if note_html:
                        output.append(note_html)
                else:
                    output.append(
                        f'<p><a href="{html.escape(url)}" data-card-appearance="block">{html.escape(url)}</a></p>'
                    )

            elif b_type in ("breadcrumb", "unsupported", "button", "template"):
                if b.get("_is_unsupported_external_embed"):
                    note_html = self._render_unsupported_external_embed_note(b)
                    if note_html:
                        output.append(note_html)
                elif is_substanceless_unsupported_block(b):
                    logger.info(
                        f"Skipping substanceless Notion UI block from Confluence body "
                        f"(id={b.get('id')}, type={b_type})"
                    )
                else:
                    # Notion固有・Confluence非対応ブロックのフォールバック表示
                    b_name_map = {
                        "breadcrumb": "ページ内パンくず (Breadcrumb)",
                        "button": "アクションボタン (Button)",
                        "template": "テンプレートボタン (Template)",
                        "unsupported": "未対応独自機能 (Unsupported)",
                    }
                    disp_name = b_name_map.get(b_type, f"Notionブロック ({b_type})")
                    children_html = ""
                    if b.get("children_blocks"):
                        children_html = self.blocks_to_storage_format(b["children_blocks"])
                    output.append(
                        f'<ac:structured-macro ac:name="note">'
                        f'<ac:parameter ac:name="title">Notion固有機能: {html.escape(disp_name)}</ac:parameter>'
                        f'<ac:rich-text-body><p>この要素（種別: <code>{html.escape(b_type)}</code>）はConfluence側に同等の機能が存在しないため、フォールバック注記として保持されています。</p>{children_html}</ac:rich-text-body>'
                        f'</ac:structured-macro>'
                    )

            elif b_type == "bookmark":
                bm_data = b.get("bookmark", {}) if isinstance(b.get("bookmark"), dict) else {}
                url = (bm_data.get("url") or "").strip()
                caption = self.convert_rich_text(bm_data.get("caption", []))
                caption_html = f"<p><em>{caption}</em></p>" if caption else ""
                if (
                    b.get("_is_unsupported_external_embed")
                    or not url
                    or is_broken_or_placeholder_url(url, allow_notion_page_url=True)
                ):
                    note_html = self._render_unsupported_external_embed_note(b)
                    if note_html:
                        output.append(note_html)
                else:
                    output.append(
                        f'<p><a href="{html.escape(url)}" data-card-appearance="block">{html.escape(url)}</a></p>{caption_html}'
                    )

            elif b_type == "image":
                img_data = b.get("image", {})
                img_file = img_data.get("file") or {}
                img_ext = img_data.get("external") or {}
                img_url = str(img_file.get("url") or img_ext.get("url") or "").strip()
                filename = b.get("_attachment_filename") or self._get_attachment_filename(b)
                caption = self.convert_rich_text(img_data.get("caption", []))
                caption_html = f"<p><em>{caption}</em></p>" if caption else ""
                b_id = b.get("id")
                img_anchor = ""
                if b_id:
                    norm_id = b_id.replace("-", "").lower()
                    if hasattr(self, "referenced_anchors") and (
                        b_id in self.referenced_anchors or norm_id in self.referenced_anchors
                    ):
                        img_anchor = (
                            f'<ac:structured-macro ac:name="anchor">'
                            f'<ac:parameter ac:name="">{norm_id}</ac:parameter>'
                            f'</ac:structured-macro>'
                        )
                if self.skip_attachments or b.get("_skipped_attachment"):
                    disp = filename or b.get("_missing_attachment_src") or "image"
                    output.append(
                        f'<p>{img_anchor}<em>[添付画像省略: {html.escape(disp)}]</em></p>{caption_html}'
                    )
                elif b.get("_attachment_missing_in_zip"):
                    disp = filename or b.get("_missing_attachment_src") or "画像ファイル"
                    output.append(
                        self._render_warning_note_macro(
                            f"未収録の添付画像: {disp}",
                            f"<p>{img_anchor}元画像（<code>{html.escape(disp)}</code>）がエクスポートZIP内に含まれていないため取り込めませんでした。</p>{caption_html}",
                        )
                    )
                elif b.get("_is_unsupported_external_embed"):
                    note_html = self._render_unsupported_external_embed_note(b)
                    if note_html:
                        output.append(note_html)
                elif not b.get("_attachment_uploaded", True):
                    if img_url and img_url.lower().startswith(("http://", "https://")) and not is_broken_or_placeholder_url(img_url):
                        output.append(
                            f'<p>{img_anchor}<ac:image>'
                            f'<ri:url ri:value="{html.escape(self._sanitize_ri_url(img_url))}" />'
                            f'</ac:image></p>{caption_html}'
                        )
                    else:
                        note_html = self._render_unsupported_external_embed_note(b)
                        if note_html:
                            output.append(note_html)
                elif filename:
                    output.append(
                        f'<p>{img_anchor}<ac:image>'
                        f'<ri:attachment ri:filename="{html.escape(filename)}" />'
                        f'</ac:image></p>{caption_html}'
                    )

            elif b_type == "pdf":
                pdf_data = b.get("pdf", {}) if isinstance(b.get("pdf"), dict) else {}
                pdf_file = pdf_data.get("file") or {}
                pdf_ext = pdf_data.get("external") or {}
                pdf_url = (pdf_file.get("url") or pdf_ext.get("url") or "").strip()
                filename = self._get_attachment_filename(b)
                caption = self.convert_rich_text(pdf_data.get("caption", []))
                caption_html = f"<p><em>{caption}</em></p>" if caption else ""
                has_local_attachment = bool(
                    ("_attachment_bytes" in b) or b.get("_attachment_zip_entry") or b.get("_attachment_filename")
                )
                if self.skip_attachments or b.get("_skipped_attachment"):
                    disp = str(b.get("_display_name") or filename or "PDF")
                    output.append(
                        f'<p><em>[添付PDF省略: {html.escape(disp)}]</em></p>{caption_html}'
                    )
                elif b.get("_attachment_missing_in_zip"):
                    disp = str(b.get("_display_name") or filename or b.get("_missing_attachment_src") or "PDF文書")
                    output.append(
                        self._render_warning_note_macro(
                            f"未収録のPDF: {disp}",
                            f"<p>元ファイル（<code>{html.escape(disp)}</code>）がエクスポートZIP内に含まれていないため取り込めませんでした。</p>{caption_html}",
                        )
                    )
                elif b.get("_is_unsupported_external_embed") or (
                    not b.get("_attachment_uploaded", True)
                    and ("_attachment_bytes" not in b)
                    and not b.get("_attachment_zip_entry")
                    and (
                        not pdf_url
                        or is_broken_or_placeholder_url(pdf_url)
                        or classify_external_app_url(pdf_url) is not None
                    )
                ):
                    note_html = self._render_unsupported_external_embed_note(b)
                    if note_html:
                        output.append(note_html)
                elif b.get("_attachment_uploaded", True):
                    output.append(
                        f'<ac:structured-macro ac:name="viewpdf">'
                        f'<ac:parameter ac:name="name"><ri:attachment ri:filename="{html.escape(filename)}" /></ac:parameter>'
                        f'</ac:structured-macro>{caption_html}'
                    )
                elif pdf_url and pdf_url.startswith(("http://", "https://")):
                    output.append(
                        f'<p>📄 <a href="{html.escape(pdf_url)}">PDF文書を開く: {html.escape(filename)}</a></p>{caption_html}'
                    )
                elif has_local_attachment and filename:
                    output.append(
                        f'<p>📄 {html.escape(filename)}</p>{caption_html}'
                    )
                else:
                    note_html = self._render_unsupported_external_embed_note(b)
                    if note_html:
                        output.append(note_html)

            elif b_type == "file":
                file_data = b.get("file", {}) if isinstance(b.get("file"), dict) else {}
                file_file = file_data.get("file") or {}
                file_ext = file_data.get("external") or {}
                file_url = (file_file.get("url") or file_ext.get("url") or "").strip()
                filename = self._get_attachment_filename(b)
                display_label = unicodedata.normalize("NFC", str(b.get("_display_name") or filename))
                caption = self.convert_rich_text(file_data.get("caption", []))
                caption_html = f"<p><em>{caption}</em></p>" if caption else ""
                if self.skip_attachments or b.get("_skipped_attachment"):
                    disp = display_label or filename or "file"
                    output.append(
                        f'<p><em>[添付ファイル省略: {html.escape(disp)}]</em></p>{caption_html}'
                    )
                elif b.get("_attachment_missing_in_zip"):
                    disp = display_label or str(b.get("_missing_attachment_src") or "添付ファイル")
                    output.append(
                        self._render_warning_note_macro(
                            f"未収録の添付ファイル: {disp}",
                            f"<p>元ファイル（<code>{html.escape(disp)}</code>）がエクスポートZIP内に含まれていないため取り込めませんでした。</p>{caption_html}",
                        )
                    )
                elif b.get("_is_unsupported_external_embed") or (
                    not b.get("_attachment_uploaded", True)
                    and ("_attachment_bytes" not in b)
                    and not b.get("_attachment_zip_entry")
                    and (
                        not file_url
                        or is_broken_or_placeholder_url(file_url)
                        or classify_external_app_url(file_url) is not None
                    )
                ):
                    note_html = self._render_unsupported_external_embed_note(b)
                    if note_html:
                        output.append(note_html)
                elif b.get("_attachment_uploaded", True):
                    if filename.lower().endswith((".ppt", ".pptx")):
                        output.append(
                            f'<ac:structured-macro ac:name="viewppt">'
                            f'<ac:parameter ac:name="name"><ri:attachment ri:filename="{html.escape(filename)}" /></ac:parameter>'
                            f'</ac:structured-macro>{caption_html}'
                        )
                    else:
                        safe_fn_cdata = display_label.replace("]]>", "]]]]><![CDATA[>")
                        output.append(
                            f'<p><ac:link>'
                            f'<ri:attachment ri:filename="{html.escape(filename)}" />'
                            f'<ac:plain-text-link-body><![CDATA[📎 {safe_fn_cdata} (添付ファイルをダウンロード)]]></ac:plain-text-link-body>'
                            f'</ac:link></p>{caption_html}'
                        )
                elif file_url and file_url.startswith(("http://", "https://")):
                    if is_external_embed_webpage_url(file_url) and not b.get("_attachment_missing_in_zip"):
                        output.append(
                            self._render_iframe_embed_macro(
                                file_url,
                                label=display_label or file_url,
                                caption_html=caption_html,
                            )
                        )
                    else:
                        output.append(
                            f'<p>📎 <a href="{html.escape(file_url)}">添付ファイルを開く: {html.escape(display_label)}</a></p>{caption_html}'
                        )
                else:
                    note_html = self._render_unsupported_external_embed_note(b)
                    if note_html:
                        output.append(note_html)

            elif b_type == "video":
                video_data = b.get("video", {}) if isinstance(b.get("video"), dict) else {}
                video_file = video_data.get("file") or {}
                video_ext = video_data.get("external") or {}
                video_url = (video_file.get("url") or video_ext.get("url") or "").strip()
                caption = self.convert_rich_text(video_data.get("caption", []))
                caption_html = f"<p><em>{caption}</em></p>" if caption else ""

                is_embed_service = any(h in video_url.lower() for h in ("youtube.com", "youtu.be", "vimeo.com", "loom.com", "twitch.tv", "wistia.com"))
                if is_embed_service:
                    output.append(
                        f'<ac:structured-macro ac:name="info">'
                        f'<ac:parameter ac:name="title">🎥 動画コンテンツ</ac:parameter>'
                        f'<ac:rich-text-body>'
                        f'<p><a href="{html.escape(video_url)}" data-card-appearance="embed">{html.escape(video_url)}</a></p>'
                        f'<p>🔗 <a href="{html.escape(video_url)}">動画を別ウィンドウで開いて視聴する ({html.escape(video_url)})</a></p>'
                        f'{caption_html}'
                        f'</ac:rich-text-body>'
                        f'</ac:structured-macro>'
                    )
                elif self.skip_attachments or b.get("_skipped_attachment"):
                    filename = b.get("_attachment_filename") or self._get_attachment_filename(b)
                    disp = str(b.get("_display_name") or filename or "video")
                    output.append(
                        f'<p><em>[添付動画省略: {html.escape(disp)}]</em></p>{caption_html}'
                    )
                elif b.get("_attachment_missing_in_zip"):
                    disp = str(b.get("_display_name") or b.get("_attachment_filename") or b.get("_missing_attachment_src") or "動画ファイル")
                    output.append(
                        self._render_warning_note_macro(
                            f"未収録の動画ファイル: {disp}",
                            f"<p>元ファイル（<code>{html.escape(disp)}</code>）がエクスポートZIP内に含まれていないため取り込めませんでした。</p>{caption_html}",
                        )
                    )
                elif b.get("_is_unsupported_external_embed") or (
                    not b.get("_attachment_uploaded", True)
                    and ("_attachment_bytes" not in b)
                    and not b.get("_attachment_zip_entry")
                    and (not video_url or is_broken_or_placeholder_url(video_url) or classify_external_app_url(video_url) is not None)
                ):
                    note_html = self._render_unsupported_external_embed_note(b)
                    if note_html:
                        output.append(note_html)
                else:
                    filename = b.get("_attachment_filename") or self._get_attachment_filename(b)
                    if b.get("_attachment_uploaded", True):
                        safe_fn_cdata = filename.replace("]]>", "]]]]><![CDATA[>")
                        output.append(
                            f'<p><ac:structured-macro ac:name="multimedia">'
                            f'<ac:parameter ac:name="name"><ri:attachment ri:filename="{html.escape(filename)}" /></ac:parameter>'
                            f'</ac:structured-macro></p>'
                            f'<p><ac:link>'
                            f'<ri:attachment ri:filename="{html.escape(filename)}" />'
                            f'<ac:plain-text-link-body><![CDATA[🎬 {safe_fn_cdata} (動画再生・ダウンロード)]]></ac:plain-text-link-body>'
                            f'</ac:link></p>{caption_html}'
                        )
                    else:
                        output.append(
                            f'<p>🎬 <a href="{html.escape(video_url)}">動画を再生・ダウンロード: {html.escape(filename)}</a></p>{caption_html}'
                        )

            elif b_type == "audio":
                audio_data = b.get("audio", {}) if isinstance(b.get("audio"), dict) else {}
                audio_file = audio_data.get("file") or {}
                audio_ext = audio_data.get("external") or {}
                audio_url = (audio_file.get("url") or audio_ext.get("url") or "").strip()
                caption = self.convert_rich_text(audio_data.get("caption", []))
                caption_html = f"<p><em>{caption}</em></p>" if caption else ""

                is_embed_service = any(h in audio_url.lower() for h in ("spotify.com", "soundcloud.com", "apple.com"))
                if is_embed_service:
                    output.append(
                        f'<ac:structured-macro ac:name="info">'
                        f'<ac:parameter ac:name="title">🎵 音声コンテンツ</ac:parameter>'
                        f'<ac:rich-text-body>'
                        f'<p><a href="{html.escape(audio_url)}" data-card-appearance="embed">{html.escape(audio_url)}</a></p>'
                        f'<p>🔗 <a href="{html.escape(audio_url)}">音声を別ウィンドウで再生する</a></p>'
                        f'{caption_html}'
                        f'</ac:rich-text-body>'
                        f'</ac:structured-macro>'
                    )
                elif self.skip_attachments or b.get("_skipped_attachment"):
                    filename = b.get("_attachment_filename") or self._get_attachment_filename(b)
                    disp = str(b.get("_display_name") or filename or "audio")
                    output.append(
                        f'<p><em>[添付音声省略: {html.escape(disp)}]</em></p>{caption_html}'
                    )
                elif b.get("_attachment_missing_in_zip"):
                    disp = str(b.get("_display_name") or b.get("_attachment_filename") or b.get("_missing_attachment_src") or "音声ファイル")
                    output.append(
                        self._render_warning_note_macro(
                            f"未収録の音声ファイル: {disp}",
                            f"<p>元ファイル（<code>{html.escape(disp)}</code>）がエクスポートZIP内に含まれていないため取り込めませんでした。</p>{caption_html}",
                        )
                    )
                elif b.get("_is_unsupported_external_embed") or (
                    not b.get("_attachment_uploaded", True)
                    and ("_attachment_bytes" not in b)
                    and not b.get("_attachment_zip_entry")
                    and (not audio_url or is_broken_or_placeholder_url(audio_url) or classify_external_app_url(audio_url) is not None)
                ):
                    note_html = self._render_unsupported_external_embed_note(b)
                    if note_html:
                        output.append(note_html)
                else:
                    filename = b.get("_attachment_filename") or self._get_attachment_filename(b)
                    if b.get("_attachment_uploaded", True):
                        safe_fn_cdata = filename.replace("]]>", "]]]]><![CDATA[>")
                        # Confluence Cloud の旧 multimedia マクロは非推奨（export_view で未展開変数や
                        # 非ASCII URL 未エンコードも発生）なため、音声ファイルは Cloud 標準の view-file (media-group) カードで出力する。
                        output.append(
                            f'<p class="media-group"><ac:structured-macro ac:name="view-file">'
                            f'<ac:parameter ac:name="name"><ri:attachment ri:filename="{html.escape(filename)}" /></ac:parameter>'
                            f'</ac:structured-macro></p>'
                            f'<p><ac:link>'
                            f'<ri:attachment ri:filename="{html.escape(filename)}" />'
                            f'<ac:plain-text-link-body><![CDATA[🎵 {safe_fn_cdata} (音声ダウンロード)]]></ac:plain-text-link-body>'
                            f'</ac:link></p>{caption_html}'
                        )
                    else:
                        output.append(
                            f'<p>🎵 <a href="{html.escape(audio_url)}">音声ファイルを再生・ダウンロード: {html.escape(filename)}</a></p>{caption_html}'
                        )

            else:
                if b.get("_is_unsupported_external_embed"):
                    note_html = self._render_unsupported_external_embed_note(b)
                    if note_html:
                        output.append(note_html)
                elif is_substanceless_unsupported_block(b):
                    logger.info(
                        f"Skipping substanceless unknown Notion block from Confluence body "
                        f"(id={b.get('id')}, type={b_type})"
                    )
                else:
                    # 未知・未対応のNotionブロック型
                    logger.warning(f"Unknown or unsupported Notion block type: {b_type}")
                    children_html = ""
                    if b.get("children_blocks"):
                        children_html = self.blocks_to_storage_format(b["children_blocks"])
                    output.append(
                        f'<ac:structured-macro ac:name="note">'
                        f'<ac:parameter ac:name="title">未対応ブロック: {html.escape(str(b_type))}</ac:parameter>'
                        f'<ac:rich-text-body><p>種別 <code>{html.escape(str(b_type))}</code> のNotionブロックが検出されました。</p>{children_html}</ac:rich-text-body>'
                        f'</ac:structured-macro>'
                    )

        flush_list()
        return "\n".join(output)

    def _convert_simple_table(self, table_block: Dict[str, Any]) -> str:
        """シンプルテーブルのブロックをConfluenceのtableタグに変換する。"""
        rows = table_block.get("children_blocks", [])
        has_header = table_block.get("table", {}).get("has_column_header", False)

        html_rows = []
        for idx, row in enumerate(rows):
            cells = row.get("table_row", {}).get("cells", [])
            tag = "th" if (idx == 0 and has_header) else "td"
            cell_strs = []
            for cell in cells:
                cell_content = self.convert_rich_text(cell)
                cell_strs.append(f"<{tag}>{cell_content}</{tag}>")
            html_rows.append(f"<tr>{''.join(cell_strs)}</tr>")

        return f'<table class="wrapped"><tbody>{"".join(html_rows)}</tbody></table>'

    def _escape_csv_cell(self, val: Any) -> str:
        """Confluence Database CSV用の安全なセルエスケープ。
        Confluence Databases API (<data> CSV表現) はセル内改行をサポートせず行分割とみなすため、
        改行文字は半角スペースに正規化して1行1レコードを厳格に保証する。
        """
        if val is None:
            return '""'
        s = str(val).strip()
        if not s or s == "-":
            return '""'
        # 改行文字が含まれている場合、半角スペースに正規化して単一物理行を維持
        if '\n' in s or '\r' in s:
            s = re.sub(r'[\r\n]+', ' ', s).strip()
        if any(c in s for c in (',', '"')):
            escaped = s.replace('"', '""')
            return f'"{escaped}"'
        return s

    @staticmethod
    def _is_datetime_or_range_prop_value(prop: Any) -> bool:
        """プロパティ値が時刻 (HH:MM) または日付範囲 (end / →) を含むか判定する。"""
        if not isinstance(prop, dict):
            return False
        p_type = prop.get("type")
        if p_type in ("created_time", "last_edited_time"):
            return True
        if p_type != "date":
            return False
        date_obj = prop.get("date") if isinstance(prop.get("date"), dict) else {}
        end = prop.get("end") or date_obj.get("end")
        if end:
            return True
        start = prop.get("start") or date_obj.get("start") or prop.get("value")
        if not start:
            return False
        s_val = str(start).strip()
        if "→" in s_val:
            return True
        if re.search(r"(?:T|\s)\d{1,2}:\d{2}", s_val):
            return True
        return False

    @staticmethod
    def _sanitize_db_field_name(name: Any) -> str:
        """DBカラム名から不可視文字・制御文字（BOM/ゼロ幅スペース等）を除去して正規化する。"""
        if name is None:
            return ""
        s = unicodedata.normalize("NFC", str(name))
        s = s.replace("\u00a0", " ")
        cleaned = "".join(
            ch for ch in s
            if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co")
        )
        return re.sub(r"\s+", " ", cleaned).strip()

    @classmethod
    def column_requires_text_for_url(cls, db_node: PageNode, col_name: str) -> bool:
        """URL型カラムに共有フォルダパス等の非HTTP(S)値が含まれる場合、Confluence text型へフォールバックすべきか判定する。"""
        for child in getattr(db_node, "children", []) or []:
            prop = (getattr(child, "properties", None) or {}).get(col_name)
            if prop is None:
                continue
            if isinstance(prop, dict):
                raw_val = prop.get("value")
                if raw_val is None:
                    raw_val = prop.get("url")
                if isinstance(raw_val, dict):
                    raw_val = raw_val.get("url") or raw_val.get("value")
            else:
                raw_val = prop
            if raw_val is None:
                continue
            s_val = str(raw_val).strip()
            if not s_val:
                continue
            if any(ch.isspace() for ch in s_val):
                return True
            parsed = urllib.parse.urlparse(s_val)
            scheme = parsed.scheme.lower()
            if scheme in ("http", "https"):
                if not parsed.netloc:
                    return True
            elif scheme == "mailto":
                if not parsed.path or "@" not in parsed.path:
                    return True
            else:
                return True
        return False

    @classmethod
    def column_requires_text_for_datetime(cls, db_node: PageNode, col_name: str, prop_type: str) -> bool:
        """DBカラムが日時/日付範囲を保持するため Confluence text 型にすべきかを判定する。"""
        if prop_type in ("created_time", "last_edited_time"):
            return True
        if prop_type != "date":
            return False
        for child in getattr(db_node, "children", []) or []:
            prop = (getattr(child, "properties", None) or {}).get(col_name)
            if cls._is_datetime_or_range_prop_value(prop):
                return True
        return False

    @staticmethod
    def _normalize_number_for_csv(val: Any) -> str:
        """Notion の数値・通貨・パーセント表記を Confluence number カラム用の純粋な有限数値文字列へ正規化する。"""
        if val is None or val == "" or isinstance(val, bool):
            return ""
        if isinstance(val, (int, float)):
            if not math.isfinite(val):
                return ""
            return str(val)

        s_num = unicodedata.normalize("NFKC", str(val)).strip()
        if not s_num:
            return ""
        if re.match(r"^[+-]?(?:0|[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)(?:\.\d+)?$", s_num):
            return s_num.replace(",", "")

        # 通貨記号・通貨コード・単位・パーセント等を除去して数値部分を取り出す
        cleaned = re.sub(
            r"^(?:US\$|JP¥|JPY|USD|EUR|GBP|CNY|KRW|[¥￥$€£₩₹฿₫₱₪₴₦₲₵₡₮₭₯₰₳₶₷₸₺₻₼₽₾₿])\s*",
            "",
            s_num,
            flags=re.IGNORECASE,
        )
        # 符号が通貨記号の前にあった場合（例: -¥1,980）も考慮
        if cleaned == s_num:
            m_sign_curr = re.match(
                r"^([+-])\s*(?:US\$|JP¥|JPY|USD|EUR|GBP|CNY|KRW|[¥￥$€£₩₹฿₫₱₪₴₦₲₵₡₮₭₯₰₳₶₷₸₺₻₼₽₾₿])\s*(.+)$",
                s_num,
                flags=re.IGNORECASE,
            )
            if m_sign_curr:
                cleaned = f"{m_sign_curr.group(1)}{m_sign_curr.group(2)}"

        cleaned = re.sub(r"\s*(?:円|元|%|JPY|USD|EUR|GBP|CNY|KRW)$", "", cleaned, flags=re.IGNORECASE).strip()
        cleaned = cleaned.replace(",", "").replace(" ", "")
        if re.match(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$", cleaned):
            try:
                num_f = float(cleaned)
                if math.isfinite(num_f):
                    if "." not in cleaned and not cleaned.startswith("+"):
                        return str(int(cleaned))
                    return cleaned.lstrip("+")
            except ValueError:
                pass
        logger.warning(f"Non-numeric value {val!r} in 'number' column; emitting empty cell to avoid Confluence HTTP 400.")
        return ""

    def _format_single_datetime_for_csv(self, raw_val: Any, preserve_time: bool) -> str:
        """単一の日付/日時値を CSV 用文字列（YYYY-MM-DD または YYYY-MM-DD HH:MM）へ整形する。"""
        s_val = str(raw_val).strip()
        if not s_val:
            return ""
        has_tz = bool(re.search(r"(?:Z|[+-]\d{2}:?\d{2})$", s_val, re.IGNORECASE))
        if has_tz:
            from src.timezone_util import format_iso_datetime
            fmt = "%Y-%m-%d %H:%M" if preserve_time else "%Y-%m-%d"
            return format_iso_datetime(s_val, tz=self.timezone, fmt=fmt)

        m_iso = re.match(
            r"^(\d{4}-\d{2}-\d{2})(?:[T\s](\d{1,2}):(\d{2})(?::\d{2})?(?:\.\d+)?)?$",
            s_val,
        )
        if m_iso:
            date_part = m_iso.group(1)
            if preserve_time and m_iso.group(2) is not None and m_iso.group(3) is not None:
                return f"{date_part} {int(m_iso.group(2)):02d}:{m_iso.group(3)}"
            return date_part

        if preserve_time:
            from src.html_extractor import _parse_date_or_datetime
            parsed_dt = _parse_date_or_datetime(s_val)
            if parsed_dt:
                m_p = re.match(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})", parsed_dt)
                if m_p:
                    return f"{m_p.group(1)} {m_p.group(2)}"
                return parsed_dt
            return s_val

        from src.html_extractor import _parse_date_string
        parsed_d = _parse_date_string(s_val)
        return parsed_d if parsed_d else s_val.split("T")[0]

    def _split_csv_users(self, prop: Any) -> Tuple[str, str]:
        """people/created_by/last_edited_by プロパティから (解決済みaccountIdパイプ結合, 未解決ユーザー表示名カンマ結合) を返す。"""
        if not isinstance(prop, dict):
            return "", ""
        p_type = prop.get("type", "")
        if p_type not in ("people", "created_by", "last_edited_by"):
            return "", ""
        users = prop.get("users") or ([prop[p_type]] if isinstance(prop.get(p_type), dict) and prop[p_type] else [])
        acc_ids: List[str] = []
        unresolved_names: List[str] = []
        has_mapper = bool(self.user_mapper and getattr(self.user_mapper, "mappings", None))
        for u in users:
            if not isinstance(u, dict):
                continue
            u_id = u.get("id")
            u_name = u.get("name")
            u_email = u.get("person", {}).get("email") if isinstance(u.get("person"), dict) else None
            m = None
            if has_mapper:
                m = self.user_mapper.resolve_user(user_id=u_id, email=u_email, name=u_name)
                if m and m.is_resolved():
                    acc_ids.append(m.confluence_account_id)
                    continue
            label = resolve_fallback_user_label(
                name=u_name,
                email=u_email,
                user_id=u_id,
                mapped_notion_name=(m.notion_name if m else None),
            )
            if label:
                unresolved_names.append(label)
        return "|".join(acc_ids), ", ".join(unresolved_names)

    def _format_prop_for_csv(
        self,
        prop: Any,
        prop_name: str,
        fallback_title: str,
        preserve_time: Optional[bool] = None,
    ) -> str:
        """NotionプロパティをConfluence Database CSV用のセル値に変換する。"""
        if prop is None:
            return ""
        if not isinstance(prop, dict):
            return str(prop)

        p_type = prop.get("type")
        if p_type == "title":
            val = prop.get("value") or fallback_title
            return str(val) if val else ""
        elif p_type in ("select", "status"):
            val = prop.get("value")
            if not val and isinstance(prop.get(p_type), dict):
                val = prop[p_type].get("name") or prop[p_type].get("value")
            return str(val) if val else ""
        elif p_type == "multi_select":
            items = (
                prop.get("items")
                or prop.get("multi_select")
                or (prop.get("value") if isinstance(prop.get("value"), list) else [])
            )
            vals = []
            for it in items:
                if isinstance(it, dict):
                    v = it.get("value") or it.get("name")
                else:
                    v = str(it) if it else None
                if v:
                    vals.append(str(v))
            return "|".join(vals) if vals else ""
        elif p_type in ("date", "created_time", "last_edited_time"):
            date_obj = prop.get("date") if isinstance(prop.get("date"), dict) else {}
            raw_typed = prop.get(p_type)
            start = (
                prop.get("start")
                or date_obj.get("start")
                or (raw_typed if not isinstance(raw_typed, dict) else None)
                or prop.get("value")
            )
            if isinstance(start, dict):
                start = start.get("start")
            end = prop.get("end") or date_obj.get("end")
            if not start:
                return ""
            keep_time = (
                True
                if p_type in ("created_time", "last_edited_time")
                else (self._is_datetime_or_range_prop_value(prop) if preserve_time is None else bool(preserve_time))
            )
            if not end and isinstance(start, str) and "→" in start:
                from src.html_extractor import _parse_date_range
                rng = _parse_date_range(start)
                if rng:
                    start, end = rng[0], rng[1]
            start_fmt = self._format_single_datetime_for_csv(start, preserve_time=keep_time)
            if keep_time and end:
                end_fmt = self._format_single_datetime_for_csv(end, preserve_time=True)
                return f"{start_fmt} → {end_fmt}"
            return start_fmt
        elif p_type == "checkbox":
            val = prop.get("value") if "value" in prop else prop.get("checkbox")
            if val is None:
                return ""
            if isinstance(val, bool):
                return "true" if val else "false"
            if isinstance(val, str):
                v_low = val.strip().lower()
                if v_low in ("true", "yes", "1", "☑", "✅"):
                    return "true"
                if v_low in ("false", "no", "0", "⬜", "☐"):
                    return "false"
                if not v_low:
                    return ""
            return "true" if val else "false"
        elif p_type == "url":
            val = prop.get("value")
            if val is None:
                val = prop.get("url")
            if isinstance(val, dict):
                val = val.get("url") or val.get("value")
            if not val:
                return ""
            s_val = str(val).strip()
            _, target_info, _ = self._resolve_notion_url_target(s_val)
            if isinstance(target_info, dict):
                resolved_url = target_info.get("web_url") or target_info.get("url")
                if resolved_url:
                    return str(resolved_url).strip()
            return s_val
        elif p_type == "number":
            val = prop.get("value") if prop.get("value") is not None else prop.get("number")
            return self._normalize_number_for_csv(val)
        elif p_type in ("people", "created_by", "last_edited_by"):
            resolved_str, unresolved_str = self._split_csv_users(prop)
            if self.user_mapper and getattr(self.user_mapper, "mappings", None):
                return resolved_str
            return unresolved_str
        elif p_type == "relation":
            relations = prop.get("relations") or prop.get("relation") or []
            titles = []
            for r in relations:
                t_id = r.get("id")
                norm_id = t_id.replace("-", "").lower() if t_id else ""
                t_title = None
                m = self._lookup_migration_entry(t_id) if t_id else None
                if isinstance(m, dict) and m.get("title"):
                    t_title = m.get("title")
                if not t_title and self.id_to_title_map:
                    hyph_id = (
                        f"{norm_id[:8]}-{norm_id[8:12]}-{norm_id[12:16]}-{norm_id[16:20]}-{norm_id[20:]}"
                        if len(norm_id) == 32
                        else ""
                    )
                    t_title = (
                        self.id_to_title_map.get(t_id)
                        or self.id_to_title_map.get(norm_id)
                        or (self.id_to_title_map.get(hyph_id) if hyph_id else None)
                    )
                titles.append(t_title if t_title else (r.get("text") or (t_id[:8] if t_id else "")))
            return ", ".join(t for t in titles if t)
        elif p_type == "rollup":
            r_type = prop.get("rollup_type")
            if r_type == "array":
                items = prop.get("items", [])
                vals = [str(it.get("value") or "") for it in items if it.get("value")]
                return ", ".join(vals) if vals else ""
            val = prop.get("value")
            return str(val) if val is not None else ""
        else:
            val = prop.get("value")
            return str(val) if val is not None else ""

    def get_select_field_configurations(self, db_node: PageNode) -> Tuple[List[str], List[str]]:
        """
        データベースノードから、単一選択 (single-select) と複数選択 (multi-select) のフィールド名を分類して返す。
        - single_select: select, status
        - multi_select: multi_select
        全レコードの値を検証し、改行が含まれる列やキーカラムは除外する。
        """
        single_select = []
        multi_select = []
        schema = db_node.properties.get("schema", {})
        key_col_name = db_node.properties.get("title_column")
        if not key_col_name and schema:
            for p_name, p_info in schema.items():
                if isinstance(p_info, dict) and p_info.get("type") == "title":
                    key_col_name = p_name
                    break

        if schema:
            for p_name, p_info in schema.items():
                p_type = p_info.get("type", "")
                if p_name == key_col_name or p_type == "title":
                    continue
                if p_type in ("status", "select"):
                    single_select.append(p_name)
                elif p_type == "multi_select":
                    multi_select.append(p_name)
        elif db_node.children:
            col_types: Dict[str, str] = {}
            col_has_multiline: Set[str] = set()

            for child in db_node.children:
                for p_name, p_val in child.properties.items():
                    if isinstance(p_val, dict):
                        p_type = p_val.get("type", "text")
                        raw_v = p_val.get("value")
                    else:
                        p_type = "text"
                        raw_v = p_val

                    if p_name == key_col_name or p_type == "title":
                        continue

                    if p_type == "text" or (raw_v and ("\n" in str(raw_v) or "\r" in str(raw_v))):
                        col_has_multiline.add(p_name)
                    elif p_name not in col_types:
                        col_types[p_name] = p_type

            for p_name, p_type in col_types.items():
                if p_name in col_has_multiline or p_name == key_col_name:
                    continue
                if p_type in ("status", "select"):
                    single_select.append(p_name)
                elif p_type == "multi_select":
                    multi_select.append(p_name)

        return (
            list(dict.fromkeys(self._sanitize_db_field_name(x) for x in single_select if self._sanitize_db_field_name(x))),
            list(dict.fromkeys(self._sanitize_db_field_name(x) for x in multi_select if self._sanitize_db_field_name(x))),
        )

    def generate_database_csv(
        self,
        db_node: PageNode,
        page_link_map: Dict[str, str],
        use_text_title: bool = False,
        add_hidden_link_col: bool = False,
        extra_views: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        """Confluence Databases (type: database) 用の構造化CSV (<fields>, <views>, <data>) を生成する。"""
        schema = db_node.properties.get("schema", {})
        key_col_name = db_node.properties.get("title_column")
        if not key_col_name and schema:
            for p_name, p_info in schema.items():
                if isinstance(p_info, dict) and p_info.get("type") == "title":
                    key_col_name = p_name
                    break
        if not key_col_name and db_node.children:
            for child in db_node.children:
                for p_name, p_val in child.properties.items():
                    if isinstance(p_val, dict) and p_val.get("type") == "title":
                        key_col_name = p_name
                        break
                if key_col_name:
                    break
        if not key_col_name:
            key_col_name = "リンク"
        key_col_name = self._sanitize_db_field_name(key_col_name) or "リンク"

        key_col_type = "text" if use_text_title else "confluence-page-link"
        fields: List[Tuple[str, str, str]] = [(key_col_name, key_col_type, "")]
        seen_field_names: Set[str] = {key_col_name.lower()}

        prop_pairs: List[Tuple[str, str]] = []
        if schema:
            for p_name, p_info in schema.items():
                p_type = p_info.get("type", "rich_text")
                clean_p_name = self._sanitize_db_field_name(p_name)
                if not clean_p_name or clean_p_name.lower() in seen_field_names or p_type == "title":
                    continue
                seen_field_names.add(clean_p_name.lower())
                if p_type in ("select", "status", "multi_select"):
                    conf_type = "tag"
                elif p_type == "checkbox":
                    conf_type = "checkbox"
                elif p_type in ("date", "created_time", "last_edited_time"):
                    conf_type = (
                        "text"
                        if self.column_requires_text_for_datetime(db_node, p_name, p_type)
                        else "date"
                    )
                elif p_type == "number":
                    conf_type = "number"
                elif p_type == "url":
                    conf_type = (
                        "text"
                        if self.column_requires_text_for_url(db_node, p_name)
                        else "hyperlink"
                    )
                elif p_type in ("people", "created_by", "last_edited_by") and self.user_mapper and self.user_mapper.mappings:
                    conf_type = "user"
                else:
                    conf_type = "text"

                cfg = 'number_format:number' if conf_type == "number" else ''
                fields.append((clean_p_name, conf_type, cfg))
                prop_pairs.append((clean_p_name, p_name))
        elif db_node.children:
            # 全子ノードのプロパティを走査して網羅的なスキーマを構築
            all_col_names: List[str] = []
            col_types: Dict[str, str] = {}
            col_has_multiline: Set[str] = set()

            for child in db_node.children:
                for p_name, p_val in child.properties.items():
                    if isinstance(p_val, dict):
                        p_type = p_val.get("type", "text")
                        raw_v = p_val.get("value")
                    else:
                        p_type = "text"
                        raw_v = p_val

                    clean_p_name = self._sanitize_db_field_name(p_name)
                    if not clean_p_name or clean_p_name.lower() in seen_field_names or p_type == "title":
                        continue

                    if p_name not in all_col_names:
                        all_col_names.append(p_name)

                    if p_type == "text" or (raw_v and ("\n" in str(raw_v) or "\r" in str(raw_v))):
                        col_has_multiline.add(p_name)
                    elif p_name not in col_types:
                        col_types[p_name] = p_type

            for p_name in all_col_names:
                clean_p_name = self._sanitize_db_field_name(p_name)
                if not clean_p_name or clean_p_name.lower() in seen_field_names:
                    continue
                seen_field_names.add(clean_p_name.lower())
                p_type = col_types.get(p_name, "text")
                if p_name in col_has_multiline:
                    conf_type = "text"
                elif p_type in ("select", "status", "multi_select"):
                    conf_type = "tag"
                elif p_type == "checkbox":
                    conf_type = "checkbox"
                elif p_type in ("date", "created_time", "last_edited_time"):
                    conf_type = (
                        "text"
                        if self.column_requires_text_for_datetime(db_node, p_name, p_type)
                        else "date"
                    )
                elif p_type == "number":
                    conf_type = "number"
                elif p_type == "url":
                    conf_type = (
                        "text"
                        if self.column_requires_text_for_url(db_node, p_name)
                        else "hyperlink"
                    )
                elif p_type in ("people", "created_by", "last_edited_by") and self.user_mapper and self.user_mapper.mappings:
                    conf_type = "user"
                else:
                    conf_type = "text"

                cfg = 'number_format:number' if conf_type == "number" else ''
                fields.append((clean_p_name, conf_type, cfg))
                prop_pairs.append((clean_p_name, p_name))

        # user型カラムに未解決ユーザーが含まれる場合、元のカラム名をprefixにした退避用text列を追加
        expanded_fields: List[Tuple[str, str, str]] = [fields[0]]
        prop_entries: List[Tuple[str, str, str]] = []
        for (clean_p_name, conf_type, cfg), (_, raw_p_name) in zip(fields[1:], prop_pairs):
            if conf_type == "user":
                expanded_fields.append((clean_p_name, conf_type, cfg))
                prop_entries.append((clean_p_name, raw_p_name, "user"))
                has_unresolved = False
                for child in getattr(db_node, "children", []) or []:
                    prop = child.properties.get(raw_p_name)
                    if prop is None and clean_p_name != raw_p_name:
                        prop = child.properties.get(clean_p_name)
                    _, unresolved_str = self._split_csv_users(prop)
                    if unresolved_str:
                        has_unresolved = True
                        break
                if has_unresolved:
                    fb_base = f"{clean_p_name} (未解決ユーザー)"
                    fb_col_name = fb_base
                    suffix_idx = 2
                    while fb_col_name.lower() in seen_field_names:
                        fb_col_name = f"{fb_base}_{suffix_idx}"
                        suffix_idx += 1
                    seen_field_names.add(fb_col_name.lower())
                    expanded_fields.append((fb_col_name, "text", ""))
                    prop_entries.append((fb_col_name, raw_p_name, "user_unresolved"))
            else:
                expanded_fields.append((clean_p_name, conf_type, cfg))
                prop_entries.append((clean_p_name, raw_p_name, "normal"))
        fields = expanded_fields

        field_type_map = {f_name: f_type for f_name, f_type, _ in fields}

        hidden_link_col_name: Optional[str] = None
        if add_hidden_link_col:
            cand_col = "詳細ページ"
            existing_names = {f[0] for f in fields}
            if cand_col in existing_names:
                cand_col = "詳細ページリンク"
            hidden_link_col_name = cand_col
            # キーカラム(index 0)の右(index 1)に非表示のハイパーリンク型カラムを配置（アンカー付きURLを保持）
            fields.insert(1, (hidden_link_col_name, "hyperlink", ""))
            field_type_map[hidden_link_col_name] = "hyperlink"

        field_lines = ["<fields>", "field_name,type,configuration"]
        for f_name, f_type, f_cfg in fields:
            field_lines.append(f"{self._escape_csv_cell(f_name)},{f_type},{f_cfg}")
        field_lines.append("</fields>")

        hidden_cols: List[str] = []
        if hidden_link_col_name:
            hidden_cols.append(hidden_link_col_name)
        views_cfg = (db_node.properties or {}).get("views_config") or []
        if isinstance(views_cfg, list) and views_cfg:
            # デフォルトビュー（Untitled/Default view、または先頭ビュー）の visible=false 列を反映
            default_vc = next(
                (v for v in views_cfg if isinstance(v, dict) and (v.get("name") or "").strip() in ("", "Untitled", "Default view")),
                views_cfg[0] if isinstance(views_cfg[0], dict) else None,
            )
            if isinstance(default_vc, dict):
                field_name_set = {f[0] for f in fields}
                for cp in (default_vc.get("configuration") or {}).get("properties") or []:
                    if isinstance(cp, dict) and cp.get("visible") is False and cp.get("property_name"):
                        h_name = self._sanitize_db_field_name(str(cp["property_name"]))
                        if h_name and h_name in field_name_set and h_name != key_col_name and h_name not in hidden_cols:
                            hidden_cols.append(h_name)

        hidden_fields_cell = f'"{",".join(hidden_cols)}"' if hidden_cols else '""'
        view_lines = [
            "<views>",
            "view_name,layout,filters,sorts,hidden_fields",
            f'すべてのデータ,table,"","",{hidden_fields_cell}',
        ]
        seen_view_names = {"すべてのデータ"}
        max_total_create_views = 10
        for ev in (extra_views or []):
            if len(seen_view_names) >= max_total_create_views:
                break
            if not isinstance(ev, dict):
                continue
            ev_name = str(ev.get("name") or "").strip()
            if not ev_name or ev_name in seen_view_names:
                continue
            seen_view_names.add(ev_name)
            ev_layout = str(ev.get("layout") or "table").strip().lower()
            if ev_layout not in ("table", "gallery", "card"):
                ev_layout = "table"
            ev_filters = self._escape_csv_cell(str(ev.get("filters") or ""))
            ev_sorts = self._escape_csv_cell(str(ev.get("sorts") or ""))
            ev_hidden = ev.get("hidden_fields")
            if isinstance(ev_hidden, list):
                ev_hidden_cell = f'"{",".join(str(x) for x in ev_hidden)}"' if ev_hidden else '""'
            else:
                ev_hidden_cell = hidden_fields_cell
            view_lines.append(
                f"{self._escape_csv_cell(ev_name)},{ev_layout},{ev_filters},{ev_sorts},{ev_hidden_cell}"
            )
        view_lines.append("</views>")

        header_cols = [f[0] for f in fields]
        data_lines = [
            "<data>",
            ",".join(self._escape_csv_cell(c) for c in header_cols),
        ]

        for child in db_node.children:
            row_cells = []
            child_link = str(page_link_map.get(child.id, "")).strip()
            safe_link_val = child_link if (child_link and (child_link.startswith("http://") or child_link.startswith("https://") or child_link.isdigit())) else ""

            if use_text_title:
                row_title_val = (child.title or "").strip()
                if not row_title_val:
                    title_prop = child.properties.get(key_col_name)
                    row_title_val = self._format_prop_for_csv(title_prop, key_col_name, child.title)
                if add_hidden_link_col and safe_link_val and not row_title_val.startswith("📄 "):
                    row_title_val = f"📄 {row_title_val}"
                row_cells.append(self._escape_csv_cell(row_title_val))
            else:
                row_cells.append(self._escape_csv_cell(safe_link_val))

            if hidden_link_col_name:
                row_cells.append(self._escape_csv_cell(safe_link_val))

            for clean_p_name, raw_p_name, col_role in prop_entries:
                prop = child.properties.get(raw_p_name)
                if prop is None and clean_p_name != raw_p_name:
                    prop = child.properties.get(clean_p_name)
                if col_role == "user":
                    val_str, _ = self._split_csv_users(prop)
                elif col_role == "user_unresolved":
                    _, val_str = self._split_csv_users(prop)
                else:
                    preserve_time = field_type_map.get(clean_p_name) == "text"
                    val_str = self._format_prop_for_csv(prop, clean_p_name, child.title, preserve_time=preserve_time)
                row_cells.append(self._escape_csv_cell(val_str))

            data_lines.append(",".join(row_cells))

        data_lines.append("</data>")

        return "\n".join(field_lines + view_lines + data_lines)

    def generate_database_static_table_html(
        self,
        db_node: PageNode,
        page_link_map: Optional[Dict[str, str]] = None,
    ) -> str:
        """
        Confluence Databases (type: database) を作らずに、通常ページ上の Confluence Storage Format
        標準 HTML テーブル (<table>) として描画する HTML を生成する (static_table モード用)。
        """
        link_map = page_link_map or {}
        db_props = getattr(db_node, "properties", None) or {}
        schema = db_props.get("schema") if isinstance(db_props, dict) else {}
        if not isinstance(schema, dict):
            schema = {}

        key_col_name = db_props.get("title_column") if isinstance(db_props, dict) else None
        if not key_col_name and schema:
            for p_name, p_info in schema.items():
                if isinstance(p_info, dict) and p_info.get("type") == "title":
                    key_col_name = p_name
                    break
        if not key_col_name and getattr(db_node, "children", None):
            for child in db_node.children:
                for p_name, p_val in (getattr(child, "properties", None) or {}).items():
                    if isinstance(p_val, dict) and p_val.get("type") == "title":
                        key_col_name = p_name
                        break
                if key_col_name:
                    break
        key_col_name = str(key_col_name or "タイトル").strip() or "タイトル"

        other_cols: List[Tuple[str, str]] = []  # (raw_name, prop_type)
        seen_cols: Set[str] = {key_col_name.lower()}
        if schema:
            for p_name, p_info in schema.items():
                if not isinstance(p_info, dict):
                    continue
                p_type = str(p_info.get("type") or "rich_text")
                clean_p = str(p_name or "").strip()
                if not clean_p or clean_p.lower() in seen_cols or p_type == "title":
                    continue
                seen_cols.add(clean_p.lower())
                other_cols.append((p_name, p_type))
        elif getattr(db_node, "children", None):
            for child in db_node.children:
                for p_name, p_val in (getattr(child, "properties", None) or {}).items():
                    clean_p = str(p_name or "").strip()
                    p_type = str(p_val.get("type") or "text") if isinstance(p_val, dict) else "text"
                    if not clean_p or clean_p == "schema" or clean_p.lower() in seen_cols or p_type == "title":
                        continue
                    seen_cols.add(clean_p.lower())
                    other_cols.append((p_name, p_type))

        views_cfg = db_props.get("views_config") or [] if isinstance(db_props, dict) else []
        default_vc = None
        if isinstance(views_cfg, list) and views_cfg:
            default_vc = next(
                (v for v in views_cfg if isinstance(v, dict) and (v.get("name") or "").strip() in ("", "Untitled", "Default view")),
                views_cfg[0] if isinstance(views_cfg[0], dict) else None,
            )
        if isinstance(default_vc, dict):
            cfg_props = (default_vc.get("configuration") or {}).get("properties") or []
            hidden_names = {
                str(cp.get("property_name") or "").strip().lower()
                for cp in cfg_props
                if isinstance(cp, dict) and cp.get("visible") is False and cp.get("property_name")
            }
            ordered_names = [
                str(cp.get("property_name") or "").strip()
                for cp in cfg_props
                if isinstance(cp, dict) and cp.get("property_name")
            ]
            if ordered_names:
                col_by_low = {c[0].strip().lower(): c for c in other_cols}
                reordered: List[Tuple[str, str]] = []
                used_low: Set[str] = set()
                for oname in ordered_names:
                    clow = oname.lower()
                    if clow in col_by_low and clow not in used_low:
                        reordered.append(col_by_low[clow])
                        used_low.add(clow)
                for col in other_cols:
                    if col[0].strip().lower() not in used_low:
                        reordered.append(col)
                other_cols = reordered
            if hidden_names:
                visible_only = [c for c in other_cols if c[0].strip().lower() not in hidden_names]
                if visible_only or not other_cols:
                    other_cols = visible_only

        schema_option_colors: Dict[str, Dict[str, str]] = {}
        for p_name, p_type in other_cols:
            p_info = schema.get(p_name) if isinstance(schema, dict) else None
            if isinstance(p_info, dict):
                type_meta = p_info.get(p_type) or {}
                if isinstance(type_meta, dict) and isinstance(type_meta.get("options"), list):
                    schema_option_colors[p_name] = {
                        str(opt.get("name") or ""): str(opt.get("color") or "default")
                        for opt in type_meta["options"]
                        if isinstance(opt, dict) and opt.get("name")
                    }

        def _render_status_badge(label: str, color_name: str = "default") -> str:
            conf_col = NOTION_TO_CONFLUENCE_COLOR_MAP.get(str(color_name or "default").lower(), "Grey")
            return (
                f'<ac:structured-macro ac:name="status">'
                f'<ac:parameter ac:name="colour">{html.escape(conf_col)}</ac:parameter>'
                f'<ac:parameter ac:name="title">{html.escape(label)}</ac:parameter>'
                f'</ac:structured-macro>'
            )

        def _render_prop_cell_html(prop: Any, raw_name: str, p_type: str, row_title: str) -> str:
            if prop is None:
                return "<p></p>"
            eff_type = str(prop.get("type") or p_type) if isinstance(prop, dict) else p_type
            opt_colors = schema_option_colors.get(raw_name, {})

            if eff_type in ("select", "status") and isinstance(prop, dict):
                sel_obj = prop.get(eff_type)
                if isinstance(sel_obj, dict) and sel_obj.get("name"):
                    lbl = str(sel_obj["name"])
                    col = str(sel_obj.get("color") or opt_colors.get(lbl) or "default")
                    return f"<p>{_render_status_badge(lbl, col)}</p>"
                val_s = str(prop.get("value") or "").strip()
                if val_s:
                    return f"<p>{_render_status_badge(val_s, opt_colors.get(val_s, 'default'))}</p>"
                return "<p></p>"

            if eff_type == "multi_select" and isinstance(prop, dict):
                items = prop.get("multi_select") or []
                badges: List[str] = []
                if isinstance(items, list) and items:
                    for it in items:
                        if isinstance(it, dict) and it.get("name"):
                            lbl = str(it["name"])
                            col = str(it.get("color") or opt_colors.get(lbl) or "default")
                            badges.append(_render_status_badge(lbl, col))
                elif prop.get("value"):
                    for part in str(prop["value"]).split(","):
                        lbl = part.strip()
                        if lbl:
                            badges.append(_render_status_badge(lbl, opt_colors.get(lbl, "default")))
                return f"<p>{' '.join(badges)}</p>" if badges else "<p></p>"

            if eff_type == "checkbox":
                chk_str = self._format_prop_for_csv(prop, raw_name, row_title)
                if chk_str == "true":
                    return "<p>✅</p>"
                if chk_str == "false":
                    return "<p>☐</p>"
                return "<p></p>"

            if eff_type == "url":
                url_str = self._format_prop_for_csv(prop, raw_name, row_title).strip()
                if url_str.startswith(("http://", "https://")):
                    esc_u = html.escape(url_str)
                    return f'<p><a href="{esc_u}">{esc_u}</a></p>'
                return f"<p>{html.escape(url_str)}</p>"

            if eff_type in ("people", "created_by", "last_edited_by") and isinstance(prop, dict):
                users = prop.get("users") or ([prop[eff_type]] if isinstance(prop.get(eff_type), dict) and prop[eff_type] else [])
                names: List[str] = []
                has_mapper = bool(self.user_mapper and getattr(self.user_mapper, "mappings", None))
                for u in users:
                    if not isinstance(u, dict):
                        continue
                    u_id = u.get("id")
                    u_name = u.get("name")
                    u_email = u.get("person", {}).get("email") if isinstance(u.get("person"), dict) else None
                    mapped_name = None
                    if has_mapper:
                        m = self.user_mapper.resolve_user(user_id=u_id, email=u_email, name=u_name)
                        if m:
                            mapped_name = m.confluence_name or m.notion_name
                    lbl = mapped_name or resolve_fallback_user_label(name=u_name, email=u_email, user_id=u_id)
                    if lbl:
                        names.append(lbl)
                if not names and prop.get("value"):
                    names.append(str(prop["value"]))
                return f"<p>{html.escape(', '.join(names))}</p>"

            if eff_type == "relation" and isinstance(prop, dict):
                rels = prop.get("relations") or prop.get("relation") or []
                rel_html: List[str] = []
                for r in rels:
                    if not isinstance(r, dict):
                        continue
                    t_id = r.get("id")
                    norm_id = t_id.replace("-", "").lower() if t_id else ""
                    m_entry = None
                    if self.migration_map:
                        m_entry = self.migration_map.get(t_id) or self.migration_map.get(norm_id)
                    if not m_entry and getattr(self, "external_migration_map", None):
                        m_entry = self.external_migration_map.get(t_id) or self.external_migration_map.get(norm_id)
                    t_title = (
                        (m_entry.get("title") if isinstance(m_entry, dict) else None)
                        or (self.id_to_title_map.get(t_id) or self.id_to_title_map.get(norm_id) if self.id_to_title_map else None)
                        or r.get("text")
                        or (t_id[:8] if t_id else "")
                    )
                    t_url = m_entry.get("url") if isinstance(m_entry, dict) else None
                    if t_url and t_title:
                        rel_html.append(f'<a href="{html.escape(str(t_url))}">{html.escape(str(t_title))}</a>')
                    elif t_title:
                        rel_html.append(html.escape(str(t_title)))
                return f"<p>{', '.join(rel_html)}</p>"

            txt_val = self._format_prop_for_csv(prop, raw_name, row_title, preserve_time=True)
            lines = html.escape(txt_val).replace("\r\n", "\n").replace("\r", "\n").split("\n")
            return f"<p>{'<br/>'.join(lines)}</p>"

        active_rows = [
            ch for ch in (getattr(db_node, "children", None) or [])
            if getattr(ch, "node_type", "") == "database_row" and not is_empty_database_row(ch)
        ]
        if not active_rows:
            return "<p>（レコードなし）</p>"

        header_titles = [key_col_name] + [c[0] for c in other_cols]
        ths = "".join(f"<th><p><strong>{html.escape(h)}</strong></p></th>" for h in header_titles)
        trs: List[str] = []
        for child in active_rows:
            row_title = (getattr(child, "title", None) or "").strip() or "(無題)"
            c_link = str(link_map.get(child.id, "")).strip()
            if c_link.startswith(("http://", "https://")):
                title_cell = f'<p><a href="{html.escape(c_link)}">{html.escape(row_title)}</a></p>'
            else:
                title_cell = f"<p>{html.escape(row_title)}</p>"

            tds = [f"<td>{title_cell}</td>"]
            c_props = getattr(child, "properties", None) or {}
            for raw_name, p_type in other_cols:
                prop = c_props.get(raw_name)
                tds.append(f"<td>{_render_prop_cell_html(prop, raw_name, p_type, row_title)}</td>")
            trs.append(f"<tr>{''.join(tds)}</tr>")

        return f"<table><thead><tr>{ths}</tr></thead><tbody>{''.join(trs)}</tbody></table>"

    @staticmethod
    def generate_database_view_embed(db_web_url: str, saved_view_id: Optional[str] = None) -> str:
        """Confluence Databases のビューを埋め込むためのネイティブマクロHTML (native-embed:database) を生成する。"""
        url = f"{db_web_url}?savedViewId={saved_view_id}" if saved_view_id else db_web_url
        escaped_url = html.escape(url)
        return (
            f'<ac:structured-macro ac:name="native-embed:database" ac:schema-version="1" data-layout="default">'
            f'<ac:parameter ac:name="isMaxWidth">false</ac:parameter>'
            f'<ac:parameter ac:name="alignment">center</ac:parameter>'
            f'<ac:parameter ac:name="url">{escaped_url}</ac:parameter>'
            f'<ac:parameter ac:name="alwaysShowTitle">true</ac:parameter>'
            f'<ac:parameter ac:name="height">600</ac:parameter>'
            f'</ac:structured-macro>'
        )

    @classmethod
    def generate_grouped_database_views_html(
        cls,
        db_web_url: str,
        group_field: str,
        group_views: List[Dict[str, str]],
        style: str = "expand",
    ) -> str:
        """
        NotionのGroup by（グループ化）を再現するため、複数のフィルタービューを配置したHTMLを生成する。
        - group_views: [{"label": "未着手", "saved_view_id": "...", "count": 2}, ...]
        - style: "expand" (折りたたみトグル) または "heading" (見出し区切り)
        """
        parts = []
        for g in group_views:
            label = g.get("label", "その他")
            view_id = g.get("saved_view_id")
            count = g.get("count")
            count_str = f" ({count}件)" if count is not None else ""
            embed_card = cls.generate_database_view_embed(db_web_url, view_id)

            if style == "expand":
                title_text = html.escape(f"📂 {group_field}: {label}{count_str}")
                parts.append(
                    f'<ac:structured-macro ac:name="expand">'
                    f'<ac:parameter ac:name="title">{title_text}</ac:parameter>'
                    f'<ac:rich-text-body>{embed_card}</ac:rich-text-body>'
                    f'</ac:structured-macro>'
                )
            else:
                title_text = html.escape(f"📌 {group_field}: {label}{count_str}")
                parts.append(f"<h4>{title_text}</h4>\n{embed_card}")

        return "\n".join(parts)

    def generate_page_content(
        self,
        node: PageNode,
        db_url: Optional[str] = None,
        entry_id: Optional[str] = None,
        incoming_links: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        """PageNodeのデータからConfluenceページ用の本文 (Storage Format) を生成する。"""
        self.current_node_id = getattr(node, "id", None)
        self.current_page_title = getattr(node, "title", None)
        self.current_page_headings = set()
        self.current_page_block_anchors = {}
        self.referenced_anchors = set()
        self._unresolved_seq = 0
        self._collect_page_anchors(getattr(node, "blocks", []))
        cover_html = ""
        if getattr(node, "_legacy_inline_cover", False) and not self.skip_attachments:
            cover_file = getattr(node, "_cover_filename", None) or (
                f"cover_{node.id.replace('-', '')[:8]}.jpg" if getattr(node, "cover", None) else None
            )
            if cover_file:
                cover_html = (
                    f'<div style="width: 100%; max-height: 250px; overflow: hidden; margin-bottom: 24px; border-radius: 8px;">'
                    f'<p style="text-align: center; margin: 0;">'
                    f'<ac:image ac:align="center" ac:layout="full-width" ac:width="1200">'
                    f'<ri:attachment ri:filename="{html.escape(cover_file)}" />'
                    f'</ac:image>'
                    f'</p>'
                    f'</div>\n'
                )

        metadata_header = self._render_metadata_header(node)

        if node.node_type == "database_row":
            main_body = cover_html + metadata_header + self._generate_database_row_content(node, db_url=db_url, entry_id=entry_id)
        else:
            main_body = cover_html + metadata_header + self.blocks_to_storage_format(node.blocks)

        # Task B.9: Confluence受信リンクマクロ・バックリンク一覧の自動配置
        backlinks_html = ""
        if incoming_links:
            items_html = []
            for lk in incoming_links:
                t = lk.get("title", "Untitled Page")
                u = lk.get("url")
                if u:
                    items_html.append(f'<li><a href="{html.escape(u)}">{html.escape(t)}</a></li>')
                else:
                    ri_page_xml = format_ri_page(
                        t,
                        target_info=lk,
                        current_space_key=getattr(self, "space_key", ""),
                    )
                    items_html.append(
                        f'<li><ac:link ac:card-appearance="inline">'
                        f'{ri_page_xml}'
                        f'</ac:link></li>'
                    )
            backlinks_html = (
                f'\n<hr />\n'
                f'<ac:structured-macro ac:name="expand">'
                f'<ac:parameter ac:name="title">🔗 このページへのリンク元 (受信リンク: {len(incoming_links)}件)</ac:parameter>'
                f'<ac:rich-text-body>'
                f'<p>このページは以下のページから参照されています:</p>'
                f'<ul>{"".join(items_html)}</ul>'
                f'</ac:rich-text-body>'
                f'</ac:structured-macro>'
            )

        return main_body + backlinks_html

    def _render_metadata_header(self, node: PageNode) -> str:
        """Notionの作成者・作成日時・最終更新日時を記録したヘッダHTMLを生成する。
        self.metadata_template が空または "none" の場合は空文字列を返す。
        """
        if not self.metadata_template or self.metadata_template.strip() == "" or self.metadata_template.strip().lower() == "none":
            return ""

        # 各種メタデータ変数の解決
        author_mention = ""
        author_name = ""
        if getattr(node, "created_by", None):
            cb = node.created_by
            u_id = cb.get("id") if isinstance(cb, dict) else None
            u_name = cb.get("name") if isinstance(cb, dict) else ""
            u_email = cb.get("person", {}).get("email") if isinstance(cb, dict) and isinstance(cb.get("person"), dict) else None
            author_name = u_name or ""
            if self.user_mapper:
                author_mention = self.user_mapper.format_mention(user_id=u_id, email=u_email, name=u_name)
            else:
                author_mention = f"@{html.escape(u_name or 'ユーザー')}"

        last_editor_mention = ""
        last_editor_name = ""
        if getattr(node, "last_edited_by", None):
            leb = node.last_edited_by
            le_id = leb.get("id") if isinstance(leb, dict) else None
            le_name = leb.get("name") if isinstance(leb, dict) else ""
            le_email = leb.get("person", {}).get("email") if isinstance(leb, dict) and isinstance(leb.get("person"), dict) else None
            last_editor_name = le_name or ""
            if self.user_mapper:
                last_editor_mention = self.user_mapper.format_mention(user_id=le_id, email=le_email, name=le_name)
            else:
                last_editor_mention = f"@{html.escape(le_name or 'ユーザー')}"

        from src.timezone_util import format_iso_datetime
        created_time_str = ""
        created_date_str = ""
        if getattr(node, "created_time", None):
            created_time_str = format_iso_datetime(node.created_time, tz=self.timezone, fmt="%Y-%m-%d %H:%M")
            created_date_str = format_iso_datetime(node.created_time, tz=self.timezone, fmt="%Y-%m-%d")

        last_edited_time_str = ""
        last_edited_date_str = ""
        if getattr(node, "last_edited_time", None):
            last_edited_time_str = format_iso_datetime(node.last_edited_time, tz=self.timezone, fmt="%Y-%m-%d %H:%M")
            last_edited_date_str = format_iso_datetime(node.last_edited_time, tz=self.timezone, fmt="%Y-%m-%d")

        # もし作成者も作成日時も存在しないノードの場合はヘッダ不要
        if not getattr(node, "created_by", None) and not getattr(node, "created_time", None):
            return ""

        context = {
            "author": author_mention or "-",
            "created_by": author_mention or "-",
            "author_name": html.escape(author_name) if author_name else "-",
            "created_time": created_time_str or "-",
            "created_date": created_date_str or "-",
            "last_edited_by": last_editor_mention or "-",
            "last_edited_name": html.escape(last_editor_name) if last_editor_name else "-",
            "last_edited_time": last_edited_time_str or "-",
            "last_edited_date": last_edited_date_str or "-",
            "title": html.escape(node.title or ""),
            "url": html.escape(node.url or ""),
            "notion_url": html.escape(node.url or ""),
        }

        try:
            rendered = self.metadata_template.format(**context)
        except Exception as e:
            logger.warning(f"Failed to render metadata template ({self.metadata_template}): {e}")
            rendered = f"📄 Notion元情報 — 作成者: {context['author']} | 🕒 作成日時: {context['created_time']}"

        rendered = rendered.strip()
        if not rendered:
            return ""

        if not (rendered.startswith("<p") or rendered.startswith("<div")):
            return (
                f'<p style="color: #6B778C; font-size: 12px; margin-bottom: 16px; padding: 4px 8px; '
                f'background-color: #F4F5F7; border-radius: 4px; display: inline-block;">'
                f'{rendered}'
                f'</p>\n'
            )
        return f"{rendered}\n"

    def _generate_database_row_content(
        self,
        row_node: PageNode,
        db_url: Optional[str] = None,
        entry_id: Optional[str] = None,
    ) -> str:
        """データベース行の詳細ページ用コンテンツ（折りたたみ行ビュー・プロパティ＋本文）を生成する。"""
        parts = []

        entry_embed_url = getattr(row_node, "_entry_embed_url", None)
        if not entry_embed_url and db_url and entry_id:
            entry_embed_url = f"{db_url}?entryId={entry_id}"

        # 1. 親データベースへのナビゲーションリンク
        parent_db_title = getattr(row_node, "parent_db_title", None)
        parent_db_url = getattr(row_node, "parent_db_url", None) or db_url
        if parent_db_title:
            escaped_db_title = html.escape(parent_db_title)
            if parent_db_url:
                db_link_html = f'<a href="{html.escape(parent_db_url)}">{escaped_db_title}</a>'
            else:
                db_link_html = (
                    f'<ac:link ac:card-appearance="inline">'
                    f'<ri:page ri:content-title="{escaped_db_title}" />'
                    f'<ac:link-body>{escaped_db_title}</ac:link-body>'
                    f'</ac:link>'
                )
            nav_panel = (
                f'<p style="color: #42526E; font-size: 13px; margin-bottom: 12px;">'
                f'📁 <strong>所属データベース</strong>: {db_link_html}'
                f'</p>'
            )
            parts.append(nav_panel)

        # 2. ネイティブ行ビュー（entry_embed_url）がある場合のみ折りたたみマクロを配置
        #    （非連動の静的プロパティ一覧テーブルは出力しない）
        if entry_embed_url:
            escaped_embed_url = html.escape(entry_embed_url)
            expand_body = (
                f'<p><a href="{escaped_embed_url}" data-layout="center" data-width="100.00" '
                f'data-card-appearance="embed">{escaped_embed_url}</a></p>'
            )
            expand_macro = (
                f'<ac:structured-macro ac:name="expand">'
                f'<ac:parameter ac:name="title">📋 レコードプロパティ・行編集 (クリックして展開)</ac:parameter>'
                f'<ac:rich-text-body>'
                f'{expand_body}'
                f'</ac:rich-text-body>'
                f'</ac:structured-macro>'
            )
            parts.append(expand_macro)

        # 4. 本文ブロック（ブロックが存在する場合のみ区切り線と本文を配置）
        if row_node.blocks:
            parts.append('<hr />')
            parts.append('<h2>📄 レコード詳細本文</h2>')
            parts.append(self.blocks_to_storage_format(row_node.blocks))
        subpages_link_title = getattr(row_node, "_subpages_agg_page_title", None)
        subpages_link_url = str(getattr(row_node, "_subpages_agg_page_url", None) or "").strip()
        if subpages_link_title or subpages_link_url:
            if not row_node.blocks:
                parts.append('<hr />')
            escaped_st = html.escape(subpages_link_title or "子ページまとめ")
            if subpages_link_url:
                sp_link_html = f'<a href="{html.escape(subpages_link_url)}">{escaped_st}</a>'
            else:
                sp_link_html = (
                    f'<ac:link ac:card-appearance="inline">'
                    f'<ri:page ri:content-title="{escaped_st}" />'
                    f'<ac:link-body>{escaped_st}</ac:link-body>'
                    f'</ac:link>'
                )
            parts.append(f'<h3>📂 子ページまとめ</h3><p>{sp_link_html}</p>')
        else:
            subpages_html = self._render_aggregated_row_subpages_html(row_node)
            if subpages_html:
                if not row_node.blocks:
                    parts.append('<hr />')
                parts.append('<h3>📂 子ページまとめ</h3>')
                parts.append(subpages_html)

        return "\n".join(parts)

    def _render_aggregated_row_subpages_html(self, row_node: PageNode) -> str:
        """レコード配下の集約対象小規模子ページ群をアンカー付き expand マクロとして描画する。"""
        subpages = getattr(row_node, "_aggregated_subpages", None) or []
        if not subpages:
            return ""
        out: List[str] = []

        def _render_sub_into(gp: PageNode, target_list: List[str]) -> None:
            saved_id = self.current_node_id
            saved_title = self.current_page_title
            try:
                self.current_node_id = getattr(gp, "id", None)
                self.current_page_title = getattr(gp, "title", None)
                g_anchor = make_aggregated_row_anchor_id(self.current_node_id, self.current_page_title)
                target_list.append(
                    f'<h4><ac:structured-macro ac:name="anchor">'
                    f'<ac:parameter ac:name="">{html.escape(g_anchor)}</ac:parameter>'
                    f'</ac:structured-macro>{html.escape(gp.title or "(無題)")}</h4>'
                )
                if gp.blocks:
                    target_list.append(self.blocks_to_storage_format(gp.blocks))
                for gg in (getattr(gp, "children", None) or []):
                    if getattr(gg, "node_type", "") == "page":
                        _render_sub_into(gg, target_list)
            finally:
                self.current_node_id = saved_id
                self.current_page_title = saved_title

        for sp in subpages:
            saved_id = self.current_node_id
            saved_title = self.current_page_title
            try:
                self.current_node_id = getattr(sp, "id", None)
                self.current_page_title = getattr(sp, "title", None)
                anchor_id = make_aggregated_row_anchor_id(self.current_node_id, self.current_page_title)
                anchor_macro = (
                    f'<ac:structured-macro ac:name="anchor">'
                    f'<ac:parameter ac:name="">{html.escape(anchor_id)}</ac:parameter>'
                    f'</ac:structured-macro>'
                )
                inner_parts: List[str] = [anchor_macro]
                if sp.blocks:
                    inner_parts.append(self.blocks_to_storage_format(sp.blocks))
                for grand in (getattr(sp, "children", None) or []):
                    if getattr(grand, "node_type", "") == "page":
                        _render_sub_into(grand, inner_parts)
                if len(inner_parts) == 1:
                    inner_parts.append("<p>（本文なし）</p>")
                sp_title = clean_parameter_text(f"📄 {sp.title or '(無題)'}")
                out.append(
                    f'<ac:structured-macro ac:name="expand">'
                    f'<ac:parameter ac:name="title">{sp_title}</ac:parameter>'
                    f'<ac:rich-text-body>{"".join(inner_parts)}</ac:rich-text-body>'
                    f'</ac:structured-macro>'
                )
            finally:
                self.current_node_id = saved_id
                self.current_page_title = saved_title
        return "\n".join(out)

    def generate_row_subpage_aggregation_html(
        self,
        row_node: PageNode,
        parent_title: Optional[str] = None,
        parent_url: Optional[str] = None,
        parent_anchor: Optional[str] = None,
    ) -> str:
        """DBレコード単位の独立した子ページ集約ページHTML（集約子ページ専用目次＋レコード戻りリンク＋各子ページ本文）を生成する。"""
        parts: List[str] = []
        row_label = row_node.title or "(無題)"
        back_links: List[str] = []
        if parent_url:
            eff_parent_url = str(parent_url).strip()
            if parent_anchor and "#" not in eff_parent_url:
                eff_parent_url = f"{eff_parent_url}#{urllib.parse.quote(str(parent_anchor), safe='')}"
            back_links.append(
                f'⬅️ <strong>レコードページへ戻る</strong>: '
                f'<a href="{html.escape(eff_parent_url)}">{html.escape(row_label)}</a>'
            )
        elif parent_title:
            esc_pt = html.escape(parent_title)
            esc_lbl = html.escape(row_label)
            if parent_anchor:
                anchor_attr = f' ac:anchor="{html.escape(parent_anchor)}"'
                back_links.append(
                    f'⬅️ <strong>レコードページへ戻る</strong>: '
                    f'<ac:link{anchor_attr}>'
                    f'<ri:page ri:content-title="{esc_pt}" />'
                    f'<ac:link-body>{esc_lbl}</ac:link-body>'
                    f'</ac:link>'
                )
            else:
                back_links.append(
                    f'⬅️ <strong>レコードページへ戻る</strong>: '
                    f'<ac:link ac:card-appearance="inline">'
                    f'<ri:page ri:content-title="{esc_pt}" />'
                    f'<ac:link-body>{esc_lbl}</ac:link-body>'
                    f'</ac:link>'
                )

        db_url = getattr(row_node, "parent_db_url", None)
        entry_id = getattr(row_node, "entry_id", None)
        if db_url and entry_id:
            pin_url = html.escape(f"{db_url}?entryId={entry_id}")
            back_links.append(f'📌 <a href="{pin_url}">DBの該当レコードを直接開く</a>')
        elif db_url:
            back_links.append(f'📊 <a href="{html.escape(db_url)}">DBトップを開く</a>')

        if back_links:
            parts.append(f'<p>{" ／ ".join(back_links)}</p>')

        top_anchor_id = "row-subpages-top"
        top_anchor_macro = (
            f'<ac:structured-macro ac:name="anchor">'
            f'<ac:parameter ac:name="">{top_anchor_id}</ac:parameter>'
            f'</ac:structured-macro>'
        )

        subpages = getattr(row_node, "_aggregated_subpages", None) or []
        if subpages:
            toc_items: List[str] = []
            for sp in subpages:
                sp_anchor = make_aggregated_row_anchor_id(getattr(sp, "id", None), getattr(sp, "title", None))
                sp_lbl = html.escape(sp.title or "(無題)")
                toc_items.append(
                    f'<li><ac:link ac:anchor="{html.escape(sp_anchor)}">'
                    f'<ac:link-body>📄 {sp_lbl}</ac:link-body></ac:link></li>'
                )
            parts.append(f'<p>{top_anchor_macro}<strong>📑 目次（集約子ページ一覧）</strong></p>')
            parts.append(f'<ul>{"".join(toc_items)}</ul>')
        else:
            parts.append(top_anchor_macro)
        parts.append("<hr />")

        section_nav_items = [
            f'⬆️ <ac:link ac:anchor="{top_anchor_id}"><ac:link-body>目次に戻る</ac:link-body></ac:link>'
        ]
        if back_links:
            section_nav_items.append(back_links[0])
        section_nav_html = f'<p style="color: #42526E; font-size: 13px;">{" ／ ".join(section_nav_items)}</p>'

        def _render_desc(gp: PageNode, target_list: List[str], level: int = 3) -> None:
            saved_id = self.current_node_id
            saved_title = self.current_page_title
            try:
                self.current_node_id = getattr(gp, "id", None)
                self.current_page_title = getattr(gp, "title", None)
                g_anchor = make_aggregated_row_anchor_id(self.current_node_id, self.current_page_title)
                h_tag = f"h{min(6, level)}"
                target_list.append(
                    f'<{h_tag}><ac:structured-macro ac:name="anchor">'
                    f'<ac:parameter ac:name="">{html.escape(g_anchor)}</ac:parameter>'
                    f'</ac:structured-macro>📄 {html.escape(gp.title or "(無題)")}</{h_tag}>'
                )
                if gp.blocks:
                    target_list.append(self.blocks_to_storage_format(gp.blocks))
                for gg in (getattr(gp, "children", None) or []):
                    if getattr(gg, "node_type", "") == "page":
                        _render_desc(gg, target_list, level=level + 1)
            finally:
                self.current_node_id = saved_id
                self.current_page_title = saved_title

        for sp in subpages:
            saved_id = self.current_node_id
            saved_title = self.current_page_title
            try:
                self.current_node_id = getattr(sp, "id", None)
                self.current_page_title = getattr(sp, "title", None)
                anchor_id = make_aggregated_row_anchor_id(self.current_node_id, self.current_page_title)
                anchor_macro = (
                    f'<ac:structured-macro ac:name="anchor">'
                    f'<ac:parameter ac:name="">{html.escape(anchor_id)}</ac:parameter>'
                    f'</ac:structured-macro>'
                )
                parts.append(f"<h2>{anchor_macro}📄 {html.escape(sp.title or '(無題)')}</h2>")
                parts.append(section_nav_html)
                has_body = False
                if sp.blocks:
                    parts.append(self.blocks_to_storage_format(sp.blocks))
                    has_body = True
                for grand in (getattr(sp, "children", None) or []):
                    if getattr(grand, "node_type", "") == "page":
                        _render_desc(grand, parts, level=3)
                        has_body = True
                if not has_body:
                    parts.append("<p>（本文なし）</p>")
                parts.append("<hr />")
            finally:
                self.current_node_id = saved_id
                self.current_page_title = saved_title
        return "\n".join(parts)

    def generate_aggregated_database_details_html(
        self,
        db_node: PageNode,
        db_web_url: str,
        row_entries: List[Tuple[PageNode, Optional[str]]],
    ) -> str:
        """1ページ集約方式用の詳細まとめページHTML（TOC＋各レコードH2見出し＋?entryId=戻りリンク＋本文）を生成する。"""
        escaped_db_title = html.escape(db_node.title or "")
        escaped_db_url = html.escape(db_web_url)
        parts: List[str] = [
            f'<p>📊 <strong>親データベース</strong>: <a href="{escaped_db_url}">{escaped_db_title}</a></p>',
        ]
        if row_entries:
            toc_items: List[str] = []
            for r_node, _eid in row_entries:
                r_anchor = make_aggregated_row_anchor_id(getattr(r_node, "id", None), getattr(r_node, "title", None))
                r_lbl = html.escape(r_node.title or "(無題)")
                toc_items.append(
                    f'<li><ac:link ac:anchor="{html.escape(r_anchor)}">'
                    f'<ac:link-body>{r_lbl}</ac:link-body></ac:link></li>'
                )
            parts.append('<p><strong>📑 目次（集約レコード一覧）</strong></p>')
            parts.append(f'<ul>{"".join(toc_items)}</ul>')
        parts.append("<hr />")
        for row_node, entry_id in row_entries:
            self.current_node_id = getattr(row_node, "id", None)
            self.current_page_title = getattr(row_node, "title", None)
            anchor_id = make_aggregated_row_anchor_id(self.current_node_id, self.current_page_title)
            anchor_macro = (
                f'<ac:structured-macro ac:name="anchor">'
                f'<ac:parameter ac:name="">{html.escape(anchor_id)}</ac:parameter>'
                f'</ac:structured-macro>'
            )
            heading = html.escape(row_node.title or "(無題)")
            parts.append(f"<h2>{anchor_macro}{heading}</h2>")
            if entry_id:
                pin_url = html.escape(f"{db_web_url}?entryId={entry_id}")
                parts.append(
                    f'<p style="color: #42526E; font-size: 13px;">'
                    f'📌 <a href="{pin_url}">DBの該当レコードを直接開く</a>'
                    f' ／ 📊 <a href="{escaped_db_url}">DBトップを開く</a>'
                    f'</p>'
                )
            else:
                parts.append(
                    f'<p style="color: #42526E; font-size: 13px;">'
                    f'📊 <a href="{escaped_db_url}">DBトップを開く</a>'
                    f'</p>'
                )
            if row_node.blocks:
                parts.append(self.blocks_to_storage_format(row_node.blocks))
            subpages_link_title = getattr(row_node, "_subpages_agg_page_title", None)
            subpages_link_url = str(getattr(row_node, "_subpages_agg_page_url", None) or "").strip()
            if subpages_link_title or subpages_link_url:
                escaped_st = html.escape(subpages_link_title or "子ページまとめ")
                if subpages_link_url:
                    sp_link_html = f'<a href="{html.escape(subpages_link_url)}">{escaped_st}</a>'
                else:
                    sp_link_html = (
                        f'<ac:link ac:card-appearance="inline">'
                        f'<ri:page ri:content-title="{escaped_st}" />'
                        f'<ac:link-body>{escaped_st}</ac:link-body>'
                        f'</ac:link>'
                    )
                parts.append(f'<p>📂 <strong>子ページまとめ</strong>: {sp_link_html}</p>')
            else:
                subpages_html = self._render_aggregated_row_subpages_html(row_node)
                if subpages_html:
                    parts.append(subpages_html)
            parts.append("<hr />")
        return "\n".join(parts)
