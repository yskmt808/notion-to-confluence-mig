#!/usr/bin/env python3
"""
移行レポート (migration_issues_*.md) に記録された添付ファイル／カバー画像のアップロード失敗を
後からリカバリするスクリプト。

特徴:
- ページや子サブツリーを削除せず、不足している添付ファイルだけを再取得・アップロードし、
  ライブ本文の該当プレースホルダのみを <ri:attachment> へ差し替える（集約詳細ページ／子ページ集約ページ対応）。
- 取得元は (1) api_backfill キャッシュ → Notion API オンデマンド再取得（S3 SSL EOF リトライ付き）、
  (2) ローカル ZIP（step1_cache 再利用）の順で探索する。
- デフォルトは DRY-RUN。実際にアップロード・本文更新を行う場合は --apply を明示する。
- すでに Confluence ページ上に同名添付が存在する場合は自動スキップ (ALREADY_EXISTS)。
"""

from __future__ import annotations

import argparse
import gc
import glob
import html
import json
import os
import re
import sys
import unicodedata
import urllib.parse
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import requests
from dotenv import load_dotenv

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.atomic_io import atomic_write_text  # noqa: E402
from src.converter import NotionToConfluenceConverter  # noqa: E402
from src.html_extractor import MultiZipExtractor, expand_bundle_zips  # noqa: E402
from src.importer import ConfluenceClient, ConfluenceImporter  # noqa: E402
from src.project_manager import load_groups, resolve_group_source, resolve_project_dir  # noqa: E402
from src.registry import load_registry_file, normalize_notion_id  # noqa: E402
from src.step1_cache import default_step1_cache_path, load_step1_cache  # noqa: E402

load_dotenv()

_ATT_FAIL_RE = re.compile(
    r"Failed to upload attachment \[(?P<filename>.+?)\] to page (?P<page_id>[^:\s]+):\s*(?P<reason>.+)"
)
_ATTACHMENT_BLOCK_TYPES = ("image", "pdf", "file", "video", "audio")
_NOTE_MACRO_RE = re.compile(
    r'<ac:structured-macro\b[^>]*ac:name="note"[^>]*>.*?</ac:structured-macro>',
    re.DOTALL | re.IGNORECASE,
)


def parse_failed_attachments_from_reports(
    report_paths: List[str],
    only_page_ids: Optional[Set[str]] = None,
) -> List[Dict[str, str]]:
    """migration_issues_*.md 群から失敗添付 (page_id, filename, reason, report_path) を重複排除で抽出する。"""
    seen: Set[Tuple[str, str]] = set()
    items: List[Dict[str, str]] = []
    for path in sorted(report_paths):
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        for line in text.splitlines():
            m = _ATT_FAIL_RE.search(line)
            if not m:
                continue
            page_id = m.group("page_id").strip()
            if only_page_ids and page_id not in only_page_ids:
                continue
            filename = unicodedata.normalize("NFC", m.group("filename").strip())
            reason = m.group("reason").strip()
            key = (page_id, filename)
            if key in seen:
                continue
            seen.add(key)
            items.append({
                "page_id": page_id,
                "filename": filename,
                "reason": reason,
                "report_path": path,
            })
    return items


def _is_cover_failure(filename: str, reason: str) -> bool:
    return filename.lower().startswith("cover_") or "cover" in (reason or "").lower()


def _extract_block_candidate_filenames(block: Dict[str, Any], conv: NotionToConfluenceConverter) -> Set[str]:
    names: Set[str] = set()
    for raw in (
        block.get("_attachment_filename"),
        block.get("_display_name"),
        block.get("_missing_attachment_src"),
    ):
        if raw:
            s = unicodedata.normalize("NFC", str(raw).strip())
            names.add(s)
            names.add(unicodedata.normalize("NFC", conv._sanitize_attachment_filename(s)))

    b_type = str(block.get("type") or "")
    b_obj = block.get(b_type) if isinstance(block.get(b_type), dict) else {}
    if isinstance(b_obj, dict):
        b_name = b_obj.get("name")
        if b_name:
            s = unicodedata.normalize("NFC", str(b_name).strip())
            names.add(s)
            names.add(unicodedata.normalize("NFC", conv._sanitize_attachment_filename(s)))
        f_url = str(((b_obj.get("file") or {}).get("url") or (b_obj.get("external") or {}).get("url") or "")).strip()
        if f_url:
            try:
                base_n = os.path.basename(urllib.parse.unquote(urllib.parse.urlparse(f_url).path))
                if base_n:
                    s = unicodedata.normalize("NFC", base_n)
                    names.add(s)
                    names.add(unicodedata.normalize("NFC", conv._sanitize_attachment_filename(s)))
            except Exception:
                pass
    try:
        fn_conv = conv._get_attachment_filename(block)
        if fn_conv:
            names.add(unicodedata.normalize("NFC", fn_conv))
    except Exception:
        pass
    return {n for n in names if n}


def _match_filename_loose(target_filename: str, candidates: Set[str]) -> bool:
    """完全一致に加え、集約ページの重複回避プレフィックス (_r1_ 等 / row_id 接頭辞) 付きファイル名にもマッチさせる。"""
    t = unicodedata.normalize("NFC", (target_filename or "").strip())
    if not t:
        return False
    if t in candidates:
        return True
    t_cf = t.casefold()
    for c in candidates:
        if c.casefold() == t_cf:
            return True
    # 例: 集約ページで disambiguate された "Untitled.png" -> "1234abcd_Untitled.png" または "Untitled_1234abcd.png"
    m_pref = re.match(r"^(?:r\d+_|row\d+_|[0-9a-f]{6,12}_)(.+)$", t, re.IGNORECASE)
    if m_pref:
        stripped = m_pref.group(1).casefold()
        if any(c.casefold() == stripped for c in candidates):
            return True
    m_suf = re.match(r"^(.+?)_(?:r\d+|\d+|[0-9a-f]{6,12})(\.[^.]+)?$", t, re.IGNORECASE)
    if m_suf:
        stripped = ((m_suf.group(1) or "") + (m_suf.group(2) or "")).casefold()
        if any(c.casefold() == stripped for c in candidates):
            return True
    return False


def _iter_blocks_recursive(blocks: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for b in (blocks or []):
        if not isinstance(b, dict):
            continue
        out.append(b)
        if b.get("children_blocks"):
            out.extend(_iter_blocks_recursive(b.get("children_blocks")))
    return out


def build_attachment_replacement_html(block_type: str, actual_filename: str) -> str:
    """アップロード成功後の添付ファイルを表示するための Confluence Storage Format HTML を返す。"""
    esc_fn = html.escape(actual_filename)
    low = actual_filename.lower()
    if block_type == "image":
        return f'<ac:image><ri:attachment ri:filename="{esc_fn}" /></ac:image>'
    if block_type == "pdf" or low.endswith(".pdf"):
        return (
            f'<ac:structured-macro ac:name="viewpdf">'
            f'<ac:parameter ac:name="name"><ri:attachment ri:filename="{esc_fn}" /></ac:parameter>'
            f'</ac:structured-macro>'
        )
    if block_type == "file":
        if low.endswith((".ppt", ".pptx")):
            return (
                f'<ac:structured-macro ac:name="viewppt">'
                f'<ac:parameter ac:name="name"><ri:attachment ri:filename="{esc_fn}" /></ac:parameter>'
                f'</ac:structured-macro>'
            )
        safe_cdata = actual_filename.replace("]]>", "]]]]><![CDATA[>")
        return (
            f'<ac:link>'
            f'<ri:attachment ri:filename="{esc_fn}" />'
            f'<ac:plain-text-link-body><![CDATA[📎 {safe_cdata} (添付ファイルをダウンロード)]]></ac:plain-text-link-body>'
            f'</ac:link>'
        )
    # video / audio
    return (
        f'<ac:structured-macro ac:name="view-file">'
        f'<ac:parameter ac:name="name"><ri:attachment ri:filename="{esc_fn}" /></ac:parameter>'
        f'</ac:structured-macro>'
    )


_UUID_SEGMENT_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_GENERIC_STEMS = {
    "image", "img", "file", "attachment", "pdf", "video", "audio",
    "untitled", "screenshot", "スクリーンショット", "picture", "photo", "doc", "document",
}
_SANITIZED_SUFFIX_RE = re.compile(r"^(.+?)_([0-9a-fA-F]{8})(\.[^.]+)?$")


def _normalize_match_text(s: str) -> str:
    return unicodedata.normalize("NFC", html.unescape(str(s or ""))).casefold()


def _extract_url_uuid_tokens(url: str) -> List[str]:
    """Notion S3 署名付き URL のパス部分に含まれる UUID（ファイル固有ID等）を抽出する。"""
    if not url:
        return []
    try:
        path = urllib.parse.unquote(urllib.parse.urlparse(url).path or "")
    except Exception:
        path = str(url)
    tokens: List[str] = []
    for seg in path.split("/"):
        if _UUID_SEGMENT_RE.fullmatch(seg.strip()):
            tok = seg.strip().casefold()
            if tok not in tokens:
                tokens.append(tok)
    return tokens


def _extract_url_basename(url: str) -> str:
    if not url:
        return ""
    try:
        base = os.path.basename(urllib.parse.unquote(urllib.parse.urlparse(url).path or ""))
        return unicodedata.normalize("NFC", base.strip())
    except Exception:
        return ""


def _is_generic_filename(name: str) -> bool:
    """'image.png' / 'untitled.png' / 'file.pdf' のように別ブロックと衝突しやすい汎用ファイル名かを判定する。"""
    n = unicodedata.normalize("NFC", str(name or "").strip())
    if not n:
        return True
    stem, _ext = os.path.splitext(n)
    return stem.strip("._- ").casefold() in _GENERIC_STEMS


def _build_sanitized_stem_candidates(names: Set[str]) -> List[str]:
    """converter._get_attachment_filename() が生成する '<stem30>_<id8>.<ext>' から、
    誤爆しない具体的な stem（10文字以上・汎用名除外）だけを抽出する。"""
    stems: List[str] = []
    for raw in names:
        n = unicodedata.normalize("NFC", str(raw or "").strip())
        if not n:
            continue
        m = _SANITIZED_SUFFIX_RE.match(n)
        if not m:
            continue
        stem = (m.group(1) or "").strip("._- ")
        if len(stem) < 10:
            continue
        if stem.casefold() in _GENERIC_STEMS:
            continue
        norm_stem = re.sub(r"[^\w\-_.]", "_", stem).casefold()
        if norm_stem not in stems:
            stems.append(norm_stem)
    return stems


def _fragment_matches_attachment(
    frag: str,
    *,
    exact_needles: List[str],
    url_uuid_tokens: List[str],
    sanitized_stems: List[str],
) -> Tuple[bool, bool]:
    """Returns (matched, is_fuzzy_stem_match)."""
    raw_unesc = html.unescape(frag)
    decoded = _normalize_match_text(urllib.parse.unquote(raw_unesc))
    decoded_plus = _normalize_match_text(urllib.parse.unquote_plus(raw_unesc))
    raw_norm = _normalize_match_text(raw_unesc)

    # 1. URL 中のファイル固有 UUID (Notion S3 URL で最優先・誤爆なし)
    # 先頭セグメントは workspace_id のことがあるため末尾側の file_uuid を優先して全体一致させる
    if url_uuid_tokens:
        file_tok = url_uuid_tokens[-1]
        if file_tok in decoded or file_tok in raw_norm:
            return True, False

    # 2. 完全一致候補（NFC / casefold / URLデコード済み）
    for needle in exact_needles:
        if not needle:
            continue
        if needle in decoded or needle in decoded_plus or needle in raw_norm:
            return True, False

    # 3. '<stem30>_<id8>.<ext>' の stem 部分一致（URL/ラベル上のスペース・記号差異吸収）
    if sanitized_stems:
        san_decoded = re.sub(r"[^\w\-_.]", "_", decoded)
        for stem in sanitized_stems:
            if stem and stem in san_decoded:
                return True, True

    return False, False


def _summarize_unmatched_body(
    cur_body: str,
    *,
    block_type: str,
    block_id: str,
    source_url: str,
    candidate_filenames: Set[str],
) -> str:
    """本文差し替え位置が未検出だった時の短い診断サマリを返す。"""
    body = cur_body or ""
    n_ri_url = len(re.findall(r"<ri:url\b", body, re.IGNORECASE))
    n_ac_img = len(re.findall(r"<ac:image\b", body, re.IGNORECASE))
    n_note = len(re.findall(r'ac:name="note"', body, re.IGNORECASE))
    n_links = len(re.findall(r"<a\b[^>]*href=", body, re.IGNORECASE))
    parts = [
        f"type={block_type}",
        f"block_id={block_id or '-'}",
        f"ri:url={n_ri_url}",
        f"ac:image={n_ac_img}",
        f"note={n_note}",
        f"a={n_links}",
    ]
    if source_url:
        bname = _extract_url_basename(source_url)
        if bname:
            parts.append(f"src_base={bname[:40]}")
    elif candidate_filenames:
        sample = sorted(candidate_filenames)[0]
        parts.append(f"cand={sample[:40]}")
    if n_ri_url > 0:
        m_u = re.search(r'<ri:url\b[^>]*ri:value="([^"]+)"', body, re.IGNORECASE)
        if m_u:
            u_base = _extract_url_basename(html.unescape(m_u.group(1)))
            if u_base:
                parts.append(f"body_ri_url_base={u_base[:40]}")
    return ", ".join(parts)


def patch_page_body_for_attachment(
    storage_body: str,
    *,
    block_type: str,
    target_filename: str,
    actual_filename: str,
    block_id: str = "",
    candidate_filenames: Optional[Set[str]] = None,
    source_url: str = "",
) -> Tuple[str, str]:
    """
    ライブページの Storage Format 本文から対象ファイルの失敗プレースホルダのみを
    <ri:attachment> へ安全に差し替える（集約ページの他レコード・アンカー・リンクを壊さない）。
    Returns: (new_body, status: 'already_linked' | 'patched' | 'not_found')
    """
    body = storage_body or ""
    esc_actual = html.escape(actual_filename)
    if f'ri:filename="{esc_actual}"' in body or f'ri:filename="{actual_filename}"' in body:
        return body, "already_linked"

    replacement = build_attachment_replacement_html(block_type, actual_filename)

    # 1. image: block_id のアンカーマクロ直後にある <ac:image><ri:url .../></ac:image> を最優先で置換
    norm_bid = normalize_notion_id(block_id) if block_id else ""
    if block_type == "image" and norm_bid:
        anchor_img_re = re.compile(
            r'(<ac:structured-macro\b[^>]*ac:name="anchor"[^>]*>\s*'
            r'<ac:parameter\b[^>]*>\s*' + re.escape(norm_bid) + r'\s*</ac:parameter>\s*'
            r'</ac:structured-macro>\s*)'
            r'<ac:image\b[^>]*>\s*<ri:url\b[^>]*/>\s*</ac:image>',
            re.IGNORECASE | re.DOTALL,
        )
        new_body, n_sub = anchor_img_re.subn(lambda m: m.group(1) + replacement, body, count=1)
        if n_sub > 0 and new_body != body:
            return new_body, "patched"

    # 候補名・URL由来トークンを構築
    all_names: Set[str] = set()
    for raw in (target_filename, actual_filename):
        if raw:
            all_names.add(unicodedata.normalize("NFC", str(raw).strip()))
    for c in (candidate_filenames or ()):
        if c:
            all_names.add(unicodedata.normalize("NFC", str(c).strip()))
    src_base = _extract_url_basename(source_url)
    if src_base and not _is_generic_filename(src_base):
        all_names.add(src_base)

    exact_needles: List[str] = []
    for n in sorted(all_names, key=len, reverse=True):
        if _is_generic_filename(n):
            continue
        norm_n = _normalize_match_text(n)
        if norm_n and norm_n not in exact_needles:
            exact_needles.append(norm_n)
        esc_n = _normalize_match_text(html.escape(n))
        if esc_n and esc_n not in exact_needles:
            exact_needles.append(esc_n)

    url_uuid_tokens = _extract_url_uuid_tokens(source_url)
    sanitized_stems = _build_sanitized_stem_candidates(all_names)

    def _apply_pattern(pattern: re.Pattern, repl_builder: Callable[[str], str], text: str) -> Tuple[str, bool]:
        # 優先順位を厳密に分離（すべて最大1件のみ置換して別ブロック誤爆を防ぐ）:
        # 1) URL中のファイル固有 UUID（誤爆なし）
        # 2) NFC/URLデコード済みの具体的な完全一致候補（汎用名 image.png 等は除外）
        # 3) '<stem30>_<id8>.<ext>' の stem 部分一致（10文字以上・非汎用のみ）
        tiers = [
            (url_uuid_tokens, [], [], True),
            ([], exact_needles, [], True),
            ([], [], sanitized_stems, True),
        ]
        for t_uuids, t_exact, t_stems, single_only in tiers:
            if not (t_uuids or t_exact or t_stems):
                continue
            replaced = False

            def _sub(match: re.Match) -> str:
                nonlocal replaced
                if single_only and replaced:
                    return match.group(0)
                frag = match.group(0)
                matched, _ = _fragment_matches_attachment(
                    frag,
                    exact_needles=t_exact,
                    url_uuid_tokens=t_uuids,
                    sanitized_stems=t_stems,
                )
                if matched:
                    replaced = True
                    return repl_builder(frag)
                return frag

            out = pattern.sub(_sub, text)
            if replaced and out != text:
                return out, True
        return text, False

    # 2. image: <ac:image><ri:url ri:value="..."/></ac:image>
    if block_type == "image":
        img_re = re.compile(r'<ac:image\b[^>]*>\s*<ri:url\b[^>]*/>\s*</ac:image>', re.IGNORECASE | re.DOTALL)
        new_body, ok = _apply_pattern(img_re, lambda _frag: replacement, body)
        if ok:
            return new_body, "patched"

    # 3. note マクロ（未収録の画像 / 未収録のPDF / 未収録の添付ファイル / 未対応ページ要素 等）
    def _rep_note_body(_frag: str) -> str:
        return (
            f"<p>{replacement}</p>"
            if block_type in ("image", "file") and not actual_filename.lower().endswith((".ppt", ".pptx"))
            else replacement
        )

    note_re = re.compile(
        r'<ac:structured-macro\b[^>]*ac:name="note"[^>]*>.*?</ac:structured-macro>',
        re.DOTALL | re.IGNORECASE,
    )
    def _apply_note(text: str) -> Tuple[str, bool]:
        tiers = [
            (url_uuid_tokens, [], [], True),
            ([], exact_needles, [], True),
            ([], [], sanitized_stems, True),
        ]
        for t_uuids, t_exact, t_stems, single_only in tiers:
            if not (t_uuids or t_exact or t_stems):
                continue
            changed = False

            def _sub(match: re.Match) -> str:
                nonlocal changed
                if single_only and changed:
                    return match.group(0)
                frag = match.group(0)
                if not any(kw in frag for kw in ("未収録", "取り込め", "表示できません", "展開できません", "添付", "未対応")):
                    return frag
                matched, _ = _fragment_matches_attachment(
                    frag,
                    exact_needles=t_exact,
                    url_uuid_tokens=t_uuids,
                    sanitized_stems=t_stems,
                )
                if matched:
                    changed = True
                    return _rep_note_body(frag)
                return frag

            out = note_re.sub(_sub, text)
            if changed and out != text:
                return out, True
        return text, False

    new_body, ok = _apply_note(body)
    if ok:
        return new_body, "patched"

    # 4. 添付ファイルフォールバックリンク (<a href="...">添付ファイルを開く / PDF文書を開く / 動画を再生 ...</a>)
    link_re = re.compile(
        r'<a\b[^>]*>[^<]*(?:添付ファイルを開く|PDF文書を開く|動画を再生|音声ファイルを再生|PDF|画像|動画|音声)[^<]*</a>',
        re.IGNORECASE | re.DOTALL,
    )
    new_body, ok = _apply_pattern(link_re, lambda _frag: replacement, body)
    if ok:
        return new_body, "patched"

    # 5. pdf: ローカル添付あり・URLなしフォールバック (<p>📄 filename</p>)
    if block_type == "pdf":
        p_pdf_re = re.compile(r'<p>\s*📄\s*[^<]+</p>', re.IGNORECASE | re.DOTALL)
        new_body, ok = _apply_pattern(p_pdf_re, lambda _frag: replacement, body)
        if ok:
            return new_body, "patched"

    return body, "not_found"


def _index_backfill_nodes(
    backfill_dir: str,
    needed_notion_ids: Optional[Set[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """api_backfill/dbs/*/rows/*.json から対象 norm_id -> node_dict の索引を作る（省メモリのため対象IDのみ保持）。"""
    idx: Dict[str, Dict[str, Any]] = {}
    dbs_dir = os.path.join(backfill_dir, "dbs")
    if not os.path.isdir(dbs_dir):
        return idx
    if needed_notion_ids is not None and not needed_notion_ids:
        return idx

    def _walk_dict(d: Dict[str, Any]) -> None:
        nid = normalize_notion_id(d.get("id") or d.get("norm_id") or "")
        if nid and (needed_notion_ids is None or nid in needed_notion_ids):
            idx[nid] = d
        for ch in (d.get("children") or []):
            if isinstance(ch, dict):
                _walk_dict(ch)

    for row_path in glob.glob(os.path.join(dbs_dir, "*", "rows", "*.json")):
        try:
            with open(row_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                _walk_dict(data)
        except Exception:
            continue
    return idx


def _build_confluence_clients() -> Tuple[ConfluenceClient, ConfluenceClient]:
    base_url = (os.getenv("CONFLUENCE_URL") or "").strip().rstrip("/")
    api_url = (os.getenv("CONFLUENCE_API_URL") or base_url).strip().rstrip("/")
    scoped_user = (os.getenv("CONFLUENCE_SCOPED_USERNAME") or "").strip()
    scoped_token = (os.getenv("CONFLUENCE_SCOPED_API_TOKEN") or "").strip()
    user = scoped_user or (os.getenv("CONFLUENCE_USERNAME") or "").strip()
    token = scoped_token or (os.getenv("CONFLUENCE_API_TOKEN") or "").strip()
    if not (base_url and user and token):
        raise RuntimeError("Confluence 認証情報が .env に不足しています (CONFLUENCE_URL / USERNAME / API_TOKEN)")
    client = ConfluenceClient(api_url, user, token, web_url=base_url)
    return client, client


def _resolve_existing_attachments_meta(client: ConfluenceClient, page_id: str) -> Dict[str, Dict[str, Any]]:
    meta: Dict[str, Dict[str, Any]] = {}
    try:
        atts = client.get_page_attachments(page_id) or []
        for a in atts:
            if not isinstance(a, dict):
                continue
            t = a.get("title")
            if not t:
                continue
            nt = unicodedata.normalize("NFC", str(t))
            ext = a.get("extensions") if isinstance(a.get("extensions"), dict) else {}
            raw_size = a.get("fileSize") if a.get("fileSize") is not None else ext.get("fileSize")
            file_size: Optional[int] = None
            if raw_size is not None:
                try:
                    file_size = int(raw_size)
                except (TypeError, ValueError):
                    file_size = None
            media_type = str(a.get("mediaType") or ext.get("mediaType") or "").strip()
            meta[nt] = {
                "id": str(a.get("id") or ""),
                "file_size": file_size,
                "media_type": media_type,
            }
    except Exception:
        pass
    return meta


def _resolve_existing_attachment_names(client: ConfluenceClient, page_id: str) -> Set[str]:
    return set(_resolve_existing_attachments_meta(client, page_id).keys())


def _load_group_tree_index(
    proj_dir: str,
    group_row: Dict[str, str],
    phase: str,
    needed_notion_ids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """グループの ZIP ツリーを step1_cache 再利用付きで読み込み、対象 norm_id -> PageNode 辞書を返す（読み込み後にツリー全体を解放）。"""
    if needed_notion_ids is not None and not needed_notion_ids:
        return {}
    src_flag, src_path = resolve_group_source(proj_dir, group_row, phase=phase)
    if src_flag == "--zip":
        zip_files = [src_path]
    else:
        zip_files = sorted(glob.glob(os.path.join(src_path, "*.zip")))
    if not zip_files:
        return {}
    zip_files = expand_bundle_zips(zip_files)
    cache_path = default_step1_cache_path(zip_files, enriched=False)
    tree = load_step1_cache(cache_path, zip_files)
    if tree is None:
        tree = MultiZipExtractor(zip_paths=zip_files).extract_tree()

    idx: Dict[str, Any] = {}

    def _walk(node: Any) -> None:
        if node is None:
            return
        nid = normalize_notion_id(getattr(node, "id", "") or "")
        if nid and (needed_notion_ids is None or nid in needed_notion_ids):
            idx[nid] = node
        for ch in (getattr(node, "children", None) or []):
            _walk(ch)

    _walk(tree)
    # 巨大ツリー全体を保持したまま次グループを読まないよう参照を切る
    for node in idx.values():
        if hasattr(node, "children") and isinstance(node.children, list):
            node.children = []
    del tree
    gc.collect()
    return idx


def _extract_block_source_url(block: Dict[str, Any]) -> str:
    b_type = str(block.get("type") or "")
    b_obj = block.get(b_type) if isinstance(block.get(b_type), dict) else {}
    if isinstance(b_obj, dict):
        return str(((b_obj.get("file") or {}).get("url") or (b_obj.get("external") or {}).get("url") or "")).strip()
    return ""


def _probe_remote_file_size(url: str, timeout: int = 15) -> Optional[int]:
    """署名付きURLに対して本体をダウンロードせず HEAD / Range: bytes=0-0 で総バイト数を取得する。"""
    if not url:
        return None
    try:
        r_head = requests.head(url, allow_redirects=True, timeout=timeout)
        if 200 <= r_head.status_code < 400:
            cl = str((r_head.headers or {}).get("Content-Length") or "").strip()
            if cl.isdigit():
                return int(cl)
    except Exception:
        pass
    try:
        with requests.get(
            url,
            headers={"Range": "bytes=0-0"},
            stream=True,
            allow_redirects=True,
            timeout=timeout,
        ) as r_rng:
            if r_rng.status_code == 206:
                cr = str((r_rng.headers or {}).get("Content-Range") or "").strip()
                m_cr = re.search(r"/(\d+)\s*$", cr)
                if m_cr:
                    return int(m_cr.group(1))
            elif r_rng.status_code == 200:
                cl = str((r_rng.headers or {}).get("Content-Length") or "").strip()
                if cl.isdigit():
                    return int(cl)
    except Exception:
        pass
    return None


def _probe_notion_api_file_size(importer: ConfluenceImporter, src: Dict[str, Any]) -> Optional[int]:
    """Notion API から最新署名付きURLのみ取得し、本体を落とさずにファイルサイズ(バイト)を確認する。"""
    token = getattr(importer, "notion_token", "") or ""
    if not token:
        return None
    is_cover = (src.get("source") == "api_cover")
    target_raw = str(src.get("node_id") if is_cover else src.get("block_id") or "")
    norm = re.sub(r"[^0-9a-fA-F]", "", target_raw)
    if len(norm) != 32:
        return None
    fmt_id = f"{norm[:8]}-{norm[8:12]}-{norm[12:16]}-{norm[16:20]}-{norm[20:]}"
    api_url = (
        f"https://api.notion.com/v1/pages/{fmt_id}"
        if is_cover
        else f"https://api.notion.com/v1/blocks/{fmt_id}"
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": "2022-06-28",
    }
    try:
        meta_resp = requests.get(api_url, headers=headers, timeout=20)
        if meta_resp.status_code != 200:
            return None
        meta = meta_resp.json() or {}
    except Exception:
        return None
    fresh_url = ""
    if is_cover:
        cov = meta.get("cover") or {}
        if isinstance(cov, dict) and cov.get("type") == "file":
            fresh_url = str((cov.get("file") or {}).get("url") or "").strip()
    else:
        bt = str(src.get("block_type") or meta.get("type") or "")
        bobj = meta.get(bt) or {}
        if isinstance(bobj, dict):
            fresh_url = str((bobj.get("file") or {}).get("url") or "").strip()
    return _probe_remote_file_size(fresh_url)


def _find_candidate_source_for_item(
    *,
    notion_ids: List[str],
    filename: str,
    reason: str,
    backfill_idx: Dict[str, Dict[str, Any]],
    zip_node_loader: Callable[[], Dict[str, Any]],
    conv: NotionToConfluenceConverter,
) -> Optional[Dict[str, Any]]:
    is_cover = _is_cover_failure(filename, reason)

    # 1. api_backfill キャッシュを優先検索（軽量・ZIP不要）
    for nid in notion_ids:
        nd = backfill_idx.get(nid)
        if not nd:
            continue
        if is_cover and isinstance(nd.get("cover"), dict) and nd["cover"].get("type") == "file":
            return {"source": "api_cover", "node_id": nd.get("id") or nid, "block_type": "cover"}
        if not is_cover:
            for b in _iter_blocks_recursive(nd.get("blocks")):
                if b.get("type") not in _ATTACHMENT_BLOCK_TYPES:
                    continue
                cands = _extract_block_candidate_filenames(b, conv)
                if _match_filename_loose(filename, cands) and b.get("id"):
                    return {
                        "source": "api_block",
                        "block_id": str(b["id"]),
                        "block_type": str(b["type"]),
                        "candidate_filenames": cands,
                        "source_url": _extract_block_source_url(b),
                    }

    # 2. 見つからなければローカル ZIP ツリーを遅延ロードして検索（対象 notion_ids が空ならロードしない）
    if not notion_ids:
        return None
    zip_idx = zip_node_loader()
    for nid in notion_ids:
        node = zip_idx.get(nid)
        if node is None:
            continue
        if is_cover and isinstance(getattr(node, "cover", None), dict):
            cov = node.cover
            if cov.get("_local_bytes"):
                return {"source": "zip_cover", "bytes": cov["_local_bytes"], "node": node, "block_type": "cover"}
            if cov.get("type") == "file":
                return {"source": "api_cover", "node_id": getattr(node, "id", nid), "block_type": "cover"}
        if not is_cover:
            for b in _iter_blocks_recursive(getattr(node, "blocks", None)):
                if b.get("type") not in _ATTACHMENT_BLOCK_TYPES:
                    continue
                cands = _extract_block_candidate_filenames(b, conv)
                if not _match_filename_loose(filename, cands):
                    continue
                if b.get("_attachment_bytes") is not None:
                    return {
                        "source": "zip_bytes",
                        "bytes": b["_attachment_bytes"],
                        "block_type": str(b["type"]),
                        "block_id": str(b.get("id") or ""),
                        "candidate_filenames": cands,
                        "source_url": _extract_block_source_url(b),
                    }
                if b.get("id"):
                    return {
                        "source": "api_block",
                        "block_id": str(b["id"]),
                        "block_type": str(b["type"]),
                        "candidate_filenames": cands,
                        "source_url": _extract_block_source_url(b),
                    }
    return None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="失敗した添付ファイル／カバー画像の非破壊リカバリ（集約ページ対応）")
    parser.add_argument("project_id", help="プロジェクトID")
    parser.add_argument("--env", choices=["test", "prod"], default="prod", help="対象環境（既定: prod）")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ（既定: projects）")
    parser.add_argument("--report", action="append", default=[], help="対象 migration_issues_*.md パス（複数指定可、省略時は <env>/runs/*_reports/ 全件）")
    parser.add_argument("--page-id", action="append", default=[], help="特定の Confluence page_id のみ対象（複数指定可）")
    parser.add_argument("--group", default="", help="ZIP フォールバック探索に使用するグループID（省略時は全グループを遅延ロード）")
    parser.add_argument("--phase", choices=["pre", "final"], default="pre", help="ZIP ソース参照フェーズ（既定: pre）")
    parser.add_argument("--no-zip", action="store_true", help="ローカル ZIP を参照せず api_backfill / Notion API のみでリカバリする")
    parser.add_argument("--force-reupload", action="store_true", help="すでに Confluence 上に同名添付が存在しても再取得・上書きアップロードする（プレビュー不可・破損添付の修復用）")
    parser.add_argument("--max-upload-mb", type=float, default=100.0, help="アップロード上限サイズ MB（既定: 100、0で無制限。超過時はダウンロード・アップロード前に SKIPPED_TOO_LARGE）")
    parser.add_argument("--out-json", default="", help="実行結果 JSON 保存先パス")
    parser.add_argument("--apply", action="store_true", help="実際にアップロード・本文差し替えを実行する（省略時は DRY-RUN）")
    args = parser.parse_args(argv)
    if args.max_upload_mb < 0:
        parser.error("--max-upload-mb must be >= 0")
    max_upload_bytes = int(args.max_upload_mb * 1024 * 1024) if args.max_upload_mb > 0 else 0

    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    if args.report:
        report_paths = list(args.report)
    else:
        report_paths = sorted(glob.glob(os.path.join(proj_dir, args.env, "runs", "*_reports", "migration_issues_*.md")))
    if not report_paths:
        print(f"ℹ️ 対象の migration_issues_*.md が見つかりません ({proj_dir}/{args.env}/runs/)。")
        return 0

    only_pids = {str(x).strip() for x in (args.page_id or []) if str(x).strip()} or None
    failed_items = parse_failed_attachments_from_reports(report_paths, only_page_ids=only_pids)
    if not failed_items:
        print("✅ 失敗した添付ファイル記録は見つかりませんでした。")
        return 0

    reg_path = os.path.join(proj_dir, args.env, "registry.json")
    reg_nodes = (load_registry_file(reg_path).get("nodes") or {}) if os.path.exists(reg_path) else {}
    # Confluence page_id -> 紐付く全 Notion ID（集約詳細ページ／子ページ集約ページに統合された複数行・子ページを網羅）
    cid_to_notion_ids: Dict[str, List[str]] = defaultdict(list)
    for k, info in reg_nodes.items():
        if not isinstance(info, dict):
            continue
        cid = str(info.get("confluence_id") or "").strip()
        if cid:
            nk = normalize_notion_id(info.get("notion_id") or k)
            if nk and nk not in cid_to_notion_ids[cid]:
                cid_to_notion_ids[cid].append(nk)

    needed_notion_ids: Set[str] = set()
    for it in failed_items:
        for nid in cid_to_notion_ids.get(it["page_id"], []):
            if nid:
                needed_notion_ids.add(nid)

    backfill_dir = os.path.join(proj_dir, "api_backfill")
    backfill_idx = _index_backfill_nodes(backfill_dir, needed_notion_ids=needed_notion_ids)

    zip_idx_cache: Optional[Dict[str, Any]] = None

    def _get_zip_idx() -> Dict[str, Any]:
        nonlocal zip_idx_cache
        if args.no_zip or not needed_notion_ids:
            return {}
        if zip_idx_cache is not None:
            return zip_idx_cache
        merged: Dict[str, Any] = {}
        remaining = set(needed_notion_ids)
        if not remaining:
            zip_idx_cache = merged
            return zip_idx_cache
        groups = [
            g for g in load_groups(proj_dir)
            if not args.group or str(g.get("group_id") or "").strip() == args.group
        ]
        print(
            f"📦 未解決ノード {len(remaining)} 件のためローカル ZIP を1グループずつ省メモリ走査します "
            f"(対象グループ={len(groups)}件)...",
            flush=True,
        )
        for g_idx, g in enumerate(groups, start=1):
            if not remaining:
                break
            gid = str(g.get("group_id") or "").strip()
            print(f"   [{g_idx}/{len(groups)}] {gid} 読込中 (残り未発見={len(remaining)}件)...", flush=True)
            try:
                sub_idx = _load_group_tree_index(proj_dir, g, phase=args.phase, needed_notion_ids=remaining)
                if sub_idx:
                    merged.update(sub_idx)
                    remaining -= set(sub_idx.keys())
            except Exception as exc:
                print(f"⚠️ グループ {gid} の ZIP 読み込みをスキップ: {exc}", file=sys.stderr)
        zip_idx_cache = merged
        return zip_idx_cache

    client, _ = _build_confluence_clients()
    notion_token = (os.getenv("NOTION_TOKEN") or "").strip()
    importer = ConfluenceImporter(
        url=(os.getenv("CONFLUENCE_URL") or "").strip(),
        username=(os.getenv("CONFLUENCE_SCOPED_USERNAME") or os.getenv("CONFLUENCE_USERNAME") or "").strip(),
        token=(os.getenv("CONFLUENCE_SCOPED_API_TOKEN") or os.getenv("CONFLUENCE_API_TOKEN") or "").strip(),
        space_key="",
        notion_token=notion_token,
    )
    importer.client = client
    conv = importer.converter

    by_page: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    for it in failed_items:
        by_page[it["page_id"]].append(it)

    print(
        f"📎 添付失敗リカバリ開始: mode={'APPLY' if args.apply else 'DRY-RUN'} | "
        f"env={args.env} | 対象={len(failed_items)}件 ({len(by_page)}ページ)"
    )

    results: List[Dict[str, Any]] = []
    counts: Dict[str, int] = defaultdict(int)

    for page_id, items in sorted(by_page.items()):
        existing_meta = _resolve_existing_attachments_meta(client, page_id)
        existing_names = set(existing_meta.keys())
        notion_ids = cid_to_notion_ids.get(page_id, [])
        is_agg_page = len(notion_ids) > 1
        page_label = f"page={page_id}" + (f" (集約ノード={len(notion_ids)}件)" if is_agg_page else "")
        body_cache: Optional[Dict[str, Any]] = None
        body_dirty = False

        for it in items:
            fn = it["filename"]
            reason = it["reason"]
            rec: Dict[str, Any] = {
                "page_id": page_id,
                "filename": fn,
                "reason": reason,
                "is_aggregated_page": is_agg_page,
            }
            ex_info = existing_meta.get(fn)
            ex_size = ex_info.get("file_size") if isinstance(ex_info, dict) else None
            ex_mime = ex_info.get("media_type") if isinstance(ex_info, dict) else ""
            is_empty_existing = (ex_size == 0)
            if fn in existing_names and not args.force_reupload and not is_empty_existing:
                size_disp = f"{ex_size}B" if ex_size is not None else "?"
                mime_disp = ex_mime or "?"
                meta_disp = f"size={size_disp}, mime={mime_disp}"
                rec["existing_file_size"] = ex_size
                rec["existing_media_type"] = ex_mime
                if _is_cover_failure(fn, reason):
                    rec["status"] = "ALREADY_EXISTS"
                    counts["ALREADY_EXISTS"] += 1
                    results.append(rec)
                    print(f"  ⏭️ [ALREADY_EXISTS] {page_label} | {fn} (cover, {meta_disp})")
                    continue
                if body_cache is None:
                    body_cache = client.get_page_by_id(page_id, expand="space,body.storage,version,title") or {}
                cur_body = (((body_cache.get("body") or {}).get("storage") or {}).get("value")) or ""
                esc_fn = html.escape(fn)
                if f'ri:filename="{esc_fn}"' in cur_body or f'ri:filename="{fn}"' in cur_body:
                    rec["status"] = "ALREADY_EXISTS"
                    rec["linked_in_body"] = True
                    counts["ALREADY_EXISTS"] += 1
                    results.append(rec)
                    print(f"  ⏭️ [ALREADY_EXISTS] {page_label} | {fn} (linked=yes, {meta_disp})")
                    continue
                src_exist = _find_candidate_source_for_item(
                    notion_ids=notion_ids,
                    filename=fn,
                    reason=reason,
                    backfill_idx=backfill_idx,
                    zip_node_loader=_get_zip_idx,
                    conv=conv,
                )
                if src_exist:
                    new_body, p_status = patch_page_body_for_attachment(
                        cur_body,
                        block_type=src_exist["block_type"],
                        target_filename=fn,
                        actual_filename=fn,
                        block_id=src_exist.get("block_id", ""),
                        candidate_filenames=src_exist.get("candidate_filenames"),
                        source_url=src_exist.get("source_url", ""),
                    )
                    if p_status == "patched":
                        if not args.apply:
                            rec["status"] = "READY_TO_PATCH_BODY"
                            counts["READY_TO_PATCH_BODY"] += 1
                            results.append(rec)
                            print(f"  🔍 [DRY-RUN READY_TO_PATCH_BODY] {page_label} | {fn} (添付済み・本文のみ差し替え予定)")
                        else:
                            body_cache.setdefault("body", {}).setdefault("storage", {})["value"] = new_body
                            body_dirty = True
                            rec["status"] = "RECOVERED_PATCHED"
                            counts["RECOVERED_PATCHED"] += 1
                            results.append(rec)
                            print(f"  ✅ [RECOVERED_PATCHED] {page_label} | {fn} (既存添付を再利用・本文差し替え)")
                        continue
                    diag = _summarize_unmatched_body(
                        cur_body,
                        block_type=src_exist["block_type"],
                        block_id=src_exist.get("block_id", ""),
                        source_url=src_exist.get("source_url", ""),
                        candidate_filenames=src_exist.get("candidate_filenames") or set(),
                    )
                    rec["status"] = "ALREADY_EXISTS_NO_PLACEHOLDER"
                    rec["diag"] = f"linked=no, {meta_disp}, {diag}"
                    counts["ALREADY_EXISTS_NO_PLACEHOLDER"] += 1
                    results.append(rec)
                    print(f"  ⚠️ [ALREADY_EXISTS_NO_PLACEHOLDER] {page_label} | {fn} ({rec['diag']})")
                    continue
                rec["status"] = "ALREADY_EXISTS_NO_PLACEHOLDER"
                rec["linked_in_body"] = False
                rec["diag"] = f"linked=no, src=none, {meta_disp}"
                counts["ALREADY_EXISTS_NO_PLACEHOLDER"] += 1
                results.append(rec)
                print(f"  ⚠️ [ALREADY_EXISTS_NO_PLACEHOLDER] {page_label} | {fn} ({rec['diag']})")
                continue
            elif is_empty_existing:
                print(f"  🩹 [EMPTY_EXISTING] {page_label} | {fn} (size=0B の破損添付を検出・再アップロード対象)")

            src = _find_candidate_source_for_item(
                notion_ids=notion_ids,
                filename=fn,
                reason=reason,
                backfill_idx=backfill_idx,
                zip_node_loader=_get_zip_idx,
                conv=conv,
            )
            if not src:
                rec["status"] = "SOURCE_NOT_FOUND"
                counts["SOURCE_NOT_FOUND"] += 1
                results.append(rec)
                print(f"  ⚠️ [SOURCE_NOT_FOUND] {page_label} | {fn} (nodes={len(notion_ids)})")
                continue

            rec["source_kind"] = src["source"]
            probed_size: Optional[int] = None
            if max_upload_bytes > 0:
                if src["source"] in ("zip_bytes", "zip_cover"):
                    probed_size = len(src["bytes"])
                elif src["source"] in ("api_block", "api_cover"):
                    probed_size = _probe_notion_api_file_size(importer, src)
            if probed_size is not None:
                rec["file_size"] = probed_size
            size_note = f", size={probed_size / (1024 * 1024):.1f}MB" if probed_size is not None else ""
            if max_upload_bytes > 0 and probed_size is not None and probed_size > max_upload_bytes:
                rec["status"] = "SKIPPED_TOO_LARGE"
                counts["SKIPPED_TOO_LARGE"] += 1
                results.append(rec)
                print(
                    f"  ⏭️ [SKIPPED_TOO_LARGE] {page_label} | {fn} "
                    f"({probed_size / (1024 * 1024):.1f}MB > {args.max_upload_mb:g}MB via {src['source']})"
                )
                continue

            if not args.apply:
                rec["status"] = "READY_TO_RECOVER"
                counts["READY_TO_RECOVER"] += 1
                results.append(rec)
                print(f"  🔍 [DRY-RUN READY] {page_label} | {fn} via {src['source']}{size_note}")
                continue

            raw_bytes: Optional[bytes] = None
            resolved_fn = fn
            fetch_err: Optional[str] = None
            if src["source"] in ("zip_bytes", "zip_cover"):
                raw_bytes = src["bytes"]
            elif src["source"] == "api_block":
                raw_bytes, resolved_fn, fetch_err = importer._fetch_notion_api_file_bytes(
                    block_id=src["block_id"],
                    block_type=src["block_type"],
                    fallback_filename=fn,
                )
            elif src["source"] == "api_cover":
                raw_bytes, resolved_fn, fetch_err = importer._fetch_notion_api_file_bytes(
                    block_id=src["node_id"],
                    block_type="cover",
                    fallback_filename=fn,
                    page_id_for_cover=src["node_id"],
                )

            if not raw_bytes:
                rec["status"] = "FETCH_FAILED"
                rec["error"] = fetch_err or "empty bytes"
                counts["FETCH_FAILED"] += 1
                results.append(rec)
                print(f"  ❌ [FETCH_FAILED] {page_label} | {fn}: {rec['error']}")
                continue
            if max_upload_bytes > 0 and len(raw_bytes) > max_upload_bytes:
                rec["file_size"] = len(raw_bytes)
                rec["status"] = "SKIPPED_TOO_LARGE"
                counts["SKIPPED_TOO_LARGE"] += 1
                results.append(rec)
                print(
                    f"  ⏭️ [SKIPPED_TOO_LARGE] {page_label} | {resolved_fn or fn} "
                    f"({len(raw_bytes) / (1024 * 1024):.1f}MB > {args.max_upload_mb:g}MB)"
                )
                continue

            upload_res = client.upload_attachment(page_id, resolved_fn or fn, raw_bytes)
            if not upload_res:
                rec["status"] = "UPLOAD_FAILED"
                counts["UPLOAD_FAILED"] += 1
                results.append(rec)
                print(f"  ❌ [UPLOAD_FAILED] {page_label} | {resolved_fn or fn}")
                continue

            actual_fn = resolved_fn or fn
            if isinstance(upload_res, dict) and isinstance(upload_res.get("results"), list) and upload_res["results"]:
                actual_fn = str((upload_res["results"][0] or {}).get("title") or actual_fn)
            existing_names.add(unicodedata.normalize("NFC", actual_fn))

            if src["block_type"] == "cover":
                att_id = importer._extract_attachment_file_id(upload_res)
                if att_id and hasattr(client, "set_page_cover"):
                    client.set_page_cover(page_id, att_id)
                rec["status"] = "RECOVERED_COVER"
                counts["RECOVERED_COVER"] += 1
                results.append(rec)
                print(f"  ✅ [RECOVERED_COVER] {page_label} | {actual_fn}")
                continue

            if body_cache is None:
                body_cache = client.get_page_by_id(page_id, expand="space,body.storage,version,title") or {}
            cur_body = (((body_cache.get("body") or {}).get("storage") or {}).get("value")) or ""
            new_body, p_status = patch_page_body_for_attachment(
                cur_body,
                block_type=src["block_type"],
                target_filename=fn,
                actual_filename=actual_fn,
                block_id=src.get("block_id", ""),
                candidate_filenames=src.get("candidate_filenames"),
                source_url=src.get("source_url", ""),
            )
            if p_status == "patched":
                body_cache.setdefault("body", {}).setdefault("storage", {})["value"] = new_body
                body_dirty = True
                rec["status"] = "RECOVERED_PATCHED"
                counts["RECOVERED_PATCHED"] += 1
                print(f"  ✅ [RECOVERED_PATCHED] {page_label} | {actual_fn}")
            elif p_status == "already_linked":
                rec["status"] = "RECOVERED_ALREADY_LINKED"
                counts["RECOVERED_ALREADY_LINKED"] += 1
                print(f"  ✅ [RECOVERED_ALREADY_LINKED] {page_label} | {actual_fn}")
            else:
                diag = _summarize_unmatched_body(
                    cur_body,
                    block_type=src["block_type"],
                    block_id=src.get("block_id", ""),
                    source_url=src.get("source_url", ""),
                    candidate_filenames=src.get("candidate_filenames") or set(),
                )
                rec["status"] = "UPLOADED_NO_PLACEHOLDER"
                rec["diag"] = diag
                counts["UPLOADED_NO_PLACEHOLDER"] += 1
                print(f"  ⚠️ [UPLOADED_NO_PLACEHOLDER] {page_label} | {actual_fn} (添付完了・本文差し替え位置未検出: {diag})")
            results.append(rec)

        if args.apply and body_dirty and body_cache:
            cur_ver = int(((body_cache.get("version") or {}).get("number")) or 1)
            cur_title = str(body_cache.get("title") or "")
            cur_space = str(((body_cache.get("space") or {}).get("key")) or "").strip()
            new_body = (((body_cache.get("body") or {}).get("storage") or {}).get("value")) or ""
            client.update_page(
                page_id=page_id,
                space_key=cur_space,
                title=cur_title,
                body=new_body,
                current_version=cur_ver,
            )
            print(f"  💾 本文更新完了: {page_label} (v{cur_ver + 1})")

    print("\n📊 リカバリ集計:")
    for k in sorted(counts.keys()):
        print(f"  - {k}: {counts[k]} 件")

    if args.out_json:
        atomic_write_text(
            args.out_json,
            json.dumps({"env": args.env, "apply": bool(args.apply), "counts": dict(counts), "results": results}, ensure_ascii=False, indent=2) + "\n",
        )
        print(f"💾 JSONレポート: {args.out_json}")

    has_err = (counts.get("FETCH_FAILED", 0) + counts.get("UPLOAD_FAILED", 0)) > 0
    return 1 if has_err else 0


if __name__ == "__main__":
    raise SystemExit(main())
