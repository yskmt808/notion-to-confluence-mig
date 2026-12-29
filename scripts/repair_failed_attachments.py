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


def patch_page_body_for_attachment(
    storage_body: str,
    *,
    block_type: str,
    target_filename: str,
    actual_filename: str,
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
    esc_target = html.escape(target_filename)
    needles = list(dict.fromkeys([esc_target, target_filename, urllib.parse.quote(target_filename)]))

    # 1. image: <ac:image><ri:url ri:value="...filename..." /></ac:image>
    if block_type == "image":
        def _rep_img(match: re.Match) -> str:
            frag = match.group(0)
            if any(n and n in frag for n in needles):
                return replacement
            return frag

        new_body, n_sub = re.subn(
            r'<ac:image\b[^>]*>\s*<ri:url\b[^>]*/>\s*</ac:image>',
            _rep_img,
            body,
            count=0,
            flags=re.IGNORECASE,
        )
        if n_sub > 0 and new_body != body:
            return new_body, "patched"

    # 2. note マクロ（未収録の画像 / 未収録のPDF / 未収録の添付ファイル 等）
    def _rep_note(match: re.Match) -> str:
        frag = match.group(0)
        if any(n and n in frag for n in needles) and any(
            kw in frag for kw in ("未収録", "取り込め", "表示できません", "展開できません", "添付")
        ):
            return f"<p>{replacement}</p>" if block_type in ("image", "file") and not actual_filename.lower().endswith((".ppt", ".pptx")) else replacement
        return frag

    new_body, _ = _NOTE_MACRO_RE.subn(_rep_note, body)
    if new_body != body:
        return new_body, "patched"

    # 3. 添付ファイルフォールバックリンク (<a href="...">添付ファイルを開く: filename</a>)
    def _rep_link(match: re.Match) -> str:
        frag = match.group(0)
        if any(n and n in frag for n in needles):
            return replacement
        return frag

    new_body, _ = re.subn(
        r'<a\b[^>]*>[^<]*(?:添付ファイルを開く|PDF|画像|動画|音声)[^<]*</a>',
        _rep_link,
        body,
        flags=re.IGNORECASE,
    )
    if new_body != body:
        return new_body, "patched"

    return body, "not_found"


def _index_backfill_nodes(backfill_dir: str) -> Dict[str, Dict[str, Any]]:
    """api_backfill/dbs/*/rows/*.json から norm_id -> node_dict（再帰子ページ・子DB行含む）の索引を作る。"""
    idx: Dict[str, Dict[str, Any]] = {}
    dbs_dir = os.path.join(backfill_dir, "dbs")
    if not os.path.isdir(dbs_dir):
        return idx

    def _walk_dict(d: Dict[str, Any]) -> None:
        nid = normalize_notion_id(d.get("id") or d.get("norm_id") or "")
        if nid:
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


def _resolve_existing_attachment_names(client: ConfluenceClient, page_id: str) -> Set[str]:
    names: Set[str] = set()
    try:
        atts = client.get_page_attachments(page_id) or []
        for a in atts:
            t = (a or {}).get("title")
            if t:
                names.add(unicodedata.normalize("NFC", str(t)))
    except Exception:
        pass
    return names


def _load_group_tree_index(proj_dir: str, group_row: Dict[str, str], phase: str) -> Dict[str, Any]:
    """グループの ZIP ツリーを step1_cache 再利用付きで読み込み、norm_id -> PageNode 辞書を返す。"""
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
        if nid:
            idx[nid] = node
        for ch in (getattr(node, "children", None) or []):
            _walk(ch)

    _walk(tree)
    return idx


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
                    return {"source": "api_block", "block_id": str(b["id"]), "block_type": str(b["type"])}

    # 2. 見つからなければローカル ZIP ツリーを遅延ロードして検索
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
                    return {"source": "zip_bytes", "bytes": b["_attachment_bytes"], "block_type": str(b["type"])}
                if b.get("id"):
                    return {"source": "api_block", "block_id": str(b["id"]), "block_type": str(b["type"])}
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
    parser.add_argument("--out-json", default="", help="実行結果 JSON 保存先パス")
    parser.add_argument("--apply", action="store_true", help="実際にアップロード・本文差し替えを実行する（省略時は DRY-RUN）")
    args = parser.parse_args(argv)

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

    backfill_dir = os.path.join(proj_dir, "api_backfill")
    backfill_idx = _index_backfill_nodes(backfill_dir)

    zip_idx_cache: Optional[Dict[str, Any]] = None

    def _get_zip_idx() -> Dict[str, Any]:
        nonlocal zip_idx_cache
        if args.no_zip:
            return {}
        if zip_idx_cache is not None:
            return zip_idx_cache
        merged: Dict[str, Any] = {}
        groups = load_groups(proj_dir)
        for g in groups:
            gid = str(g.get("group_id") or "").strip()
            if args.group and gid != args.group:
                continue
            try:
                sub_idx = _load_group_tree_index(proj_dir, g, phase=args.phase)
                merged.update(sub_idx)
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
        existing_names = _resolve_existing_attachment_names(client, page_id)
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
            if fn in existing_names:
                rec["status"] = "ALREADY_EXISTS"
                counts["ALREADY_EXISTS"] += 1
                results.append(rec)
                print(f"  ⏭️ [ALREADY_EXISTS] {page_label} | {fn}")
                continue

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
            if not args.apply:
                rec["status"] = "READY_TO_RECOVER"
                counts["READY_TO_RECOVER"] += 1
                results.append(rec)
                print(f"  🔍 [DRY-RUN READY] {page_label} | {fn} via {src['source']}")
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
                rec["status"] = "UPLOADED_NO_PLACEHOLDER"
                counts["UPLOADED_NO_PLACEHOLDER"] += 1
                print(f"  ⚠️ [UPLOADED_NO_PLACEHOLDER] {page_label} | {actual_fn} (添付完了・本文差し替え位置未検出)")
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
