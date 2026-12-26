#!/usr/bin/env python3
"""
ソースDB確定機能（Views API data_source_id -> database_id）導入前に移行済みのグループについて、
エクスポートZIP内の Linked DB ビュー（child_database）のソースDBのズレを検出し、
Confluence ページ本文内の `native-embed:database` マクロURLを安全に差し替える補助スクリプト。

デフォルトは DRY-RUN（確認・レポート出力のみ）。
実際に Confluence ページを更新するには --apply を指定する。
"""

from __future__ import annotations

import argparse
import html as _html
import json
import os
import re
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Set, Tuple

from dotenv import load_dotenv

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.api_enricher import NotionApiEnricher
from src.atomic_io import atomic_write_text
from src.extractor import PageNode, normalize_notion_id
from src.html_extractor import HtmlZipExtractor, MultiZipExtractor
from src.importer import ConfluenceClient
from src.project_manager import (
    get_env_paths,
    load_groups,
    load_project_config,
    resolve_group_source,
    resolve_project_dir,
)
from src.registry import load_registry_file

_RE_EMBED_MACRO = re.compile(
    r'(<ac:structured-macro\b[^>]*ac:name="native-embed:database"[^>]*>.*?</ac:structured-macro>)',
    re.DOTALL | re.IGNORECASE,
)
_RE_URL_PARAM = re.compile(
    r'(<ac:parameter\b[^>]*ac:name="url"[^>]*>)(.*?)(</ac:parameter>)',
    re.DOTALL | re.IGNORECASE,
)


def _format_uuid36(raw_id: str) -> str:
    clean = normalize_notion_id(raw_id)
    if len(clean) == 32:
        return f"{clean[:8]}-{clean[8:12]}-{clean[12:16]}-{clean[16:20]}-{clean[20:]}"
    return raw_id


def _collect_zip_files_from_path(src_flag: str, src_path: str) -> List[str]:
    if src_flag == "--zip" or os.path.isfile(src_path):
        return [os.path.abspath(src_path)] if os.path.isfile(src_path) else []
    if not os.path.isdir(src_path):
        return []
    zips: List[str] = []
    for fn in sorted(os.listdir(src_path)):
        if fn.lower().endswith(".zip"):
            full_p = os.path.join(src_path, fn)
            if os.path.isfile(full_p):
                zips.append(os.path.abspath(full_p))
    return zips


def _load_tree_from_zips(zip_paths: List[str]) -> PageNode:
    if len(zip_paths) == 1:
        return HtmlZipExtractor(zip_paths[0]).extract_tree()
    return MultiZipExtractor(zip_paths).extract_tree()


def _collect_linked_db_blocks(
    root_node: PageNode,
) -> Tuple[List[Dict[str, Any]], Dict[str, PageNode]]:
    """ツリー内の Linked DB ビュー候補ブロックと、ツリー内 DB ノード辞書を収集する。"""
    linked_blocks: List[Dict[str, Any]] = []
    db_nodes_by_norm: Dict[str, PageNode] = {}

    def _walk_blocks(blocks: Any, page_node: PageNode) -> None:
        for b in blocks or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "child_database" and b.get("is_linked_database"):
                blk_id = str(b.get("id") or "").strip()
                guessed_id = str(
                    b.get("database_id")
                    or ((b.get("data_sources") or [{}])[0].get("id") if b.get("data_sources") else "")
                    or ""
                ).strip()
                norm_bid = normalize_notion_id(blk_id)
                norm_gid = normalize_notion_id(guessed_id)
                if norm_bid and norm_gid and norm_bid != norm_gid:
                    orig_views = b.get("views") or []
                    view_name_hint = ""
                    if orig_views and isinstance(orig_views[0], dict):
                        view_name_hint = str(orig_views[0].get("name") or "").strip()
                    linked_blocks.append({
                        "page_id": page_node.id,
                        "page_norm_id": normalize_notion_id(page_node.id),
                        "page_title": page_node.title or "",
                        "block_id": blk_id,
                        "block_norm_id": norm_bid,
                        "guessed_db_id": guessed_id,
                        "guessed_db_norm_id": norm_gid,
                        "guessed_db_title": str(b.get("database_title") or "").strip(),
                        "view_name_hint": view_name_hint,
                    })
            if b.get("children_blocks"):
                _walk_blocks(b["children_blocks"], page_node)

    def _walk_nodes(node: PageNode) -> None:
        if node.node_type == "database":
            nid = normalize_notion_id(node.id)
            if nid:
                db_nodes_by_norm[nid] = node
        if getattr(node, "blocks", None):
            _walk_blocks(node.blocks, node)
        for ch in getattr(node, "children", None) or []:
            _walk_nodes(ch)

    _walk_nodes(root_node)
    return linked_blocks, db_nodes_by_norm


def _lookup_registry_entry(reg_nodes: Dict[str, Any], raw_id: str) -> Optional[Dict[str, Any]]:
    norm = normalize_notion_id(raw_id)
    for k in (norm, raw_id, _format_uuid36(norm)):
        ent = reg_nodes.get(k)
        if isinstance(ent, dict) and ent.get("confluence_id"):
            return ent
    return None


def _url_points_to_db_id(url_str: str, db_cid: str) -> bool:
    if not url_str or not db_cid:
        return False
    pattern = rf"/(?:database|pages)/{re.escape(str(db_cid))}(?:[/?#&]|$)"
    return bool(re.search(pattern, url_str))


def _resolve_target_embed_url(
    base_url: str,
    target_view_names: List[str],
    remote_views: Optional[List[Dict[str, Any]]],
) -> str:
    clean_base = str(base_url or "").split("?", 1)[0].split("#", 1)[0]
    if not clean_base or not remote_views:
        return clean_base
    wanted_norm = {str(n or "").strip().lower() for n in target_view_names if str(n or "").strip()}
    if not wanted_norm:
        return clean_base
    for rv in remote_views:
        if not isinstance(rv, dict):
            continue
        rv_name = str(rv.get("name") or "").strip().lower()
        rv_id = str(rv.get("id") or "").strip()
        if rv_name and rv_id and rv_name in wanted_norm:
            return f"{clean_base}?savedViewId={urllib.parse.quote(rv_id)}"
    return clean_base


def replace_native_embed_db_urls(
    body_xhtml: str,
    old_db_cid: str,
    new_db_url: str,
    expected_count: int = 1,
) -> Tuple[str, int, str]:
    """
    ページ本文内の `native-embed:database` マクロのうち old_db_cid を指すものを new_db_url へ差し替える。
    戻り値: (更新後body, 置換件数, ステータス: "ok" | "not_found" | "ambiguous")
    """
    if not body_xhtml:
        return body_xhtml, 0, "not_found"

    matches: List[Tuple[int, int, str, str, str, str]] = []
    for m_macro in _RE_EMBED_MACRO.finditer(body_xhtml):
        macro_str = m_macro.group(1)
        m_url = _RE_URL_PARAM.search(macro_str)
        if not m_url:
            continue
        raw_url = _html.unescape(m_url.group(2).strip())
        if _url_points_to_db_id(raw_url, old_db_cid):
            matches.append((
                m_macro.start(),
                m_macro.end(),
                macro_str,
                m_url.group(1),
                raw_url,
                m_url.group(3),
            ))

    if not matches:
        return body_xhtml, 0, "not_found"
    if len(matches) != expected_count:
        return body_xhtml, len(matches), "ambiguous"

    escaped_new_url = _html.escape(new_db_url)
    pieces: List[str] = []
    cursor = 0
    replaced = 0
    for start, end, macro_str, open_tag, _old_url, close_tag in matches:
        pieces.append(body_xhtml[cursor:start])
        new_macro = _RE_URL_PARAM.sub(
            lambda _m: f"{open_tag}{escaped_new_url}{close_tag}",
            macro_str,
            count=1,
        )
        pieces.append(new_macro)
        cursor = end
        replaced += 1
    pieces.append(body_xhtml[cursor:])
    return "".join(pieces), replaced, "ok"


def detect_linked_db_source_mismatches(
    linked_blocks: List[Dict[str, Any]],
    db_nodes_by_norm: Dict[str, PageNode],
    enricher: NotionApiEnricher,
    max_workers: int = 4,
) -> Dict[str, Any]:
    """Notion Views API / data_sources API を用いて Linked View のソースDBのズレを検出する。"""
    unique_block_ids: List[str] = []
    seen_bids: Set[str] = set()
    for lb in linked_blocks:
        nb = lb["block_norm_id"]
        if nb not in seen_bids:
            seen_bids.add(nb)
            unique_block_ids.append(lb["block_id"])

    # ツリー内DBの data_source_id -> database_id を先に登録して /v1/data_sources 呼び出しを最小化
    def _seed_db_ds(db_node: PageNode) -> None:
        formatted_db = _format_uuid36(db_node.id)
        views = enricher._fetch_views_for_database_id(
            formatted_db,
            label=f"database [{db_node.title}]",
            allow_direct_view_fallback=False,
            cache_scope="views_db",
        )
        for vc in views:
            if isinstance(vc, dict) and vc.get("data_source_id"):
                enricher._register_data_source_mapping(vc.get("data_source_id"), formatted_db)

    if db_nodes_by_norm:
        workers = min(max(1, max_workers), len(db_nodes_by_norm))
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(_seed_db_ds, n) for n in db_nodes_by_norm.values()]
                for f in as_completed(futs):
                    f.result()
        else:
            for n in db_nodes_by_norm.values():
                _seed_db_ds(n)

    # 各ユニーク Linked View ブロックのビュー＋data_source_id を並列取得
    block_views_map: Dict[str, List[Dict[str, Any]]] = {}
    if unique_block_ids:
        def _fetch_blk(bid: str) -> Tuple[str, List[Dict[str, Any]]]:
            views = enricher._fetch_views_for_database_id(bid, label=f"linked block {bid}")
            return normalize_notion_id(bid), views

        workers = min(max(1, max_workers), len(unique_block_ids))
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(_fetch_blk, bid) for bid in unique_block_ids]
                for f in as_completed(futs):
                    nb, vs = f.result()
                    block_views_map[nb] = vs
        else:
            for bid in unique_block_ids:
                nb, vs = _fetch_blk(bid)
                block_views_map[nb] = vs

    stats = {
        "total_linked": len(linked_blocks),
        "unique_blocks": len(unique_block_ids),
        "api_resolved": 0,
        "matched": 0,
        "mismatched": 0,
        "unresolved_api": 0,
    }
    mismatches: List[Dict[str, Any]] = []
    for lb in linked_blocks:
        vs = block_views_map.get(lb["block_norm_id"]) or []
        confirmed_db_id: Optional[str] = None
        api_view_names: List[str] = []
        seen_ds: Set[str] = set()
        for v in vs:
            if not isinstance(v, dict):
                continue
            v_name = str(v.get("name") or "").strip()
            if v_name:
                api_view_names.append(v_name)
            ds_id = str(v.get("data_source_id") or "").strip()
            norm_ds = normalize_notion_id(ds_id)
            if not confirmed_db_id and norm_ds and norm_ds not in seen_ds:
                seen_ds.add(norm_ds)
                confirmed_db_id = enricher._resolve_database_id_from_data_source(ds_id)

        if not confirmed_db_id:
            stats["unresolved_api"] += 1
            continue

        stats["api_resolved"] += 1
        norm_confirmed = normalize_notion_id(confirmed_db_id)
        if norm_confirmed == lb["guessed_db_norm_id"]:
            stats["matched"] += 1
            continue

        stats["mismatched"] += 1
        confirmed_node = db_nodes_by_norm.get(norm_confirmed)
        mismatches.append({
            **lb,
            "confirmed_db_id": confirmed_db_id,
            "confirmed_db_norm_id": norm_confirmed,
            "confirmed_db_title": confirmed_node.title if confirmed_node is not None else "",
            "api_view_names": api_view_names,
        })

    return {"stats": stats, "mismatches": mismatches}


def _build_markdown_report(
    *,
    project_id: str,
    group_id: str,
    env: str,
    apply_mode: bool,
    stats: Dict[str, Any],
    actions: List[Dict[str, Any]],
) -> str:
    mode_lbl = "APPLY (更新実行)" if apply_mode else "DRY-RUN (確認のみ)"
    manual_items = [a for a in actions if a.get("status") not in ("would_update", "updated")]
    auto_items = [a for a in actions if a.get("status") in ("would_update", "updated")]

    lines = [
        f"# Linked DB ビュー ソースDB ズレ確認・修正レポート ({mode_lbl})",
        "",
        f"- **Project / Group / Env**: `{project_id}` / `{group_id}` / `{env}`",
        f"- **生成日時**: {time.strftime('%Y-%m-%d %H:%M:%S%z')}",
        f"- **調査対象 Linked View**: {stats['total_linked']} 件（ユニークブロック {stats['unique_blocks']} 件）",
        f"- **API 確定**: {stats['api_resolved']} 件（一致={stats['matched']} 件, **不一致={stats['mismatched']} 件**, API未取得={stats['unresolved_api']} 件）",
        f"- **自動差し替え対象/完了**: {len(auto_items)} 件 / **要手動確認**: {len(manual_items)} 件",
        "",
    ]
    if manual_items:
        lines.extend([
            "## 要手動確認項目",
            "",
            "| 状態 | ページ | 誤ソースDB (推測) | 真のソースDB (API確定) | 理由 |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ])
        for it in manual_items:
            p_lbl = f"{it['page_title']} (`{it.get('page_cid') or it['page_id']}`)"
            old_lbl = f"{it.get('guessed_db_title') or '-'} (`{it.get('old_db_cid') or it['guessed_db_id']}`)"
            new_lbl = f"{it.get('confirmed_db_title') or '-'} (`{it.get('new_db_cid') or it['confirmed_db_id']}`)"
            lines.append(f"| `{it['status']}` | {p_lbl} | {old_lbl} | {new_lbl} | {it.get('reason') or ''} |")
        lines.append("")

    if auto_items:
        lines.extend([
            "## 自動差し替え対象（または更新完了）",
            "",
            "| 状態 | ページ | 旧DB -> 新DB | 新URL |",
            "| :--- | :--- | :--- | :--- |",
        ])
        for it in auto_items:
            p_lbl = f"{it['page_title']} (`{it.get('page_cid')}`)"
            swap = f"`{it.get('old_db_cid')}` → `{it.get('new_db_cid')}` ({it.get('confirmed_db_title') or '-'})"
            lines.append(f"| `{it['status']}` | {p_lbl} | {swap} | {it.get('new_db_url') or ''} |")
        lines.append("")
    return "\n".join(lines)


def run_repair(
    *,
    project_id: str,
    group_id: str,
    env: str,
    phase: str = "pre",
    base_dir: str = "projects",
    zip_paths_override: Optional[List[str]] = None,
    api_cache_path: Optional[str] = None,
    space_key_override: Optional[str] = None,
    report_path: Optional[str] = None,
    apply: bool = False,
    max_workers: int = 4,
    enricher: Optional[NotionApiEnricher] = None,
    confluence_client: Optional[ConfluenceClient] = None,
) -> Dict[str, Any]:
    proj_dir = resolve_project_dir(project_id, base_dir=base_dir)
    cfg = load_project_config(proj_dir)
    groups = load_groups(proj_dir)
    group = next((g for g in groups if g.get("group_id") == group_id), None)
    if group is None:
        raise KeyError(f"グループ '{group_id}' が見つかりません。")

    paths = get_env_paths(proj_dir, env, group_id)
    reg_nodes = load_registry_file(paths["registry"]).get("nodes") or {} if os.path.exists(paths["registry"]) else {}

    env_cfg = (cfg.get("environments") or {}).get(env) or {}
    space_key = (
        space_key_override
        or group.get(f"{env}_space_key")
        or env_cfg.get("confluence_space_key")
        or ""
    ).strip()

    if zip_paths_override:
        zip_paths = [os.path.abspath(z) for z in zip_paths_override if os.path.isfile(z)]
    else:
        src_flag, src_path = resolve_group_source(proj_dir, group, phase=phase)
        zip_paths = _collect_zip_files_from_path(src_flag, src_path)
    if not zip_paths:
        raise FileNotFoundError(f"グループ '{group_id}' のエクスポートZIPが見つかりません。")

    root_node = _load_tree_from_zips(zip_paths)
    linked_blocks, db_nodes_by_norm = _collect_linked_db_blocks(root_node)

    owns_enricher = enricher is None
    if enricher is None:
        notion_token = os.getenv("NOTION_TOKEN", "").strip()
        if not notion_token:
            raise RuntimeError("NOTION_TOKEN が未設定です。")
        eff_cache = api_cache_path
        if not eff_cache:
            cand_cache = os.path.join(proj_dir, "triage", f"{group_id}_api_enrich_cache.sqlite")
            if os.path.exists(cand_cache):
                eff_cache = cand_cache
        enricher = NotionApiEnricher(notion_token, max_workers=max_workers, cache_path=eff_cache)

    try:
        detect_res = detect_linked_db_source_mismatches(
            linked_blocks,
            db_nodes_by_norm,
            enricher,
            max_workers=max_workers,
        )
    finally:
        if owns_enricher:
            enricher.close()

    stats = detect_res["stats"]
    mismatches = detect_res["mismatches"]

    # 同一ページ × 同一(old_db_cid -> new_db_cid)単位にグループ化して安全に照合
    client = confluence_client
    if client is None and mismatches:
        conf_url = os.getenv("CONFLUENCE_URL", "").strip()
        conf_api_url = os.getenv("CONFLUENCE_API_URL", "").strip()
        conf_user = (os.getenv("CONFLUENCE_SCOPED_USERNAME") or os.getenv("CONFLUENCE_USERNAME") or "").strip()
        conf_token = (os.getenv("CONFLUENCE_SCOPED_API_TOKEN") or os.getenv("CONFLUENCE_API_TOKEN") or "").strip()
        if conf_url and conf_user and conf_token:
            client = ConfluenceClient(conf_url, conf_user, conf_token, api_url=conf_api_url or None)

    actions: List[Dict[str, Any]] = []
    grouped_by_page: Dict[str, List[Dict[str, Any]]] = {}
    for mm in mismatches:
        page_ent = _lookup_registry_entry(reg_nodes, mm["page_id"])
        old_ent = _lookup_registry_entry(reg_nodes, mm["guessed_db_id"])
        new_ent = _lookup_registry_entry(reg_nodes, mm["confirmed_db_id"])
        item: Dict[str, Any] = {
            **mm,
            "page_cid": str((page_ent or {}).get("confluence_id") or ""),
            "old_db_cid": str((old_ent or {}).get("confluence_id") or ""),
            "new_db_cid": str((new_ent or {}).get("confluence_id") or ""),
            "new_db_url": str((new_ent or {}).get("url") or ""),
            "new_db_node_type": str((new_ent or {}).get("node_type") or ""),
        }
        if not page_ent:
            item["status"] = "missing_page_in_registry"
            item["reason"] = "埋め込み先ページがレジストリに未登録"
            actions.append(item)
            continue
        if not old_ent:
            item["status"] = "missing_old_db_in_registry"
            item["reason"] = "旧DB(推測側)がレジストリに未登録"
            actions.append(item)
            continue
        if not new_ent or not item["new_db_url"]:
            item["status"] = "missing_target_db_in_registry"
            item["reason"] = "真のソースDBがレジストリに未登録（別グループ未移行等）"
            actions.append(item)
            continue
        if item["new_db_node_type"] != "database":
            item["status"] = "target_not_native_db"
            item["reason"] = f"真のソースDBがネイティブDBではない (node_type={item['new_db_node_type']})"
            actions.append(item)
            continue
        grouped_by_page.setdefault(item["page_cid"], []).append(item)

    target_views_cache: Dict[str, List[Dict[str, Any]]] = {}
    for page_cid, p_items in grouped_by_page.items():
        if client is None:
            for it in p_items:
                it["status"] = "manual_no_confluence_client"
                it["reason"] = "Confluence認証情報が未設定のため本文確認スキップ"
                actions.append(it)
            continue

        page_data = client.get_page_by_id(page_cid, expand="version,body.storage,space")
        if not isinstance(page_data, dict):
            for it in p_items:
                it["status"] = "page_fetch_failed"
                it["reason"] = f"Confluenceページ {page_cid} の取得に失敗"
                actions.append(it)
            continue

        cur_body = (((page_data.get("body") or {}).get("storage") or {}).get("value")) or ""
        cur_title = str(page_data.get("title") or p_items[0]["page_title"])
        cur_ver = int((page_data.get("version") or {}).get("number") or 1)
        eff_space = space_key or str((page_data.get("space") or {}).get("key") or "")

        # 同じ old_db_cid を持つ不一致が複数かつ別々の new_db_cid を指す場合は曖昧として手動送り
        by_old_cid: Dict[str, List[Dict[str, Any]]] = {}
        for it in p_items:
            by_old_cid.setdefault(it["old_db_cid"], []).append(it)

        updated_body = cur_body
        page_changed = False
        pending_ok_items: List[Dict[str, Any]] = []

        for old_cid, o_items in by_old_cid.items():
            unique_new_cids = {x["new_db_cid"] for x in o_items}
            if len(unique_new_cids) > 1:
                for it in o_items:
                    it["status"] = "ambiguous_multiple_targets"
                    it["reason"] = f"同一ページ上で旧DB {old_cid} が複数の真DB {sorted(unique_new_cids)} に対応"
                    actions.append(it)
                continue

            new_cid = o_items[0]["new_db_cid"]
            new_base_url = o_items[0]["new_db_url"]
            if new_cid not in target_views_cache:
                try:
                    target_views_cache[new_cid] = client.get_database_views(new_cid) or []
                except Exception:
                    target_views_cache[new_cid] = []

            hint_names = [
                n for x in o_items
                for n in ([x.get("view_name_hint")] + list(x.get("api_view_names") or []))
                if n
            ]
            resolved_new_url = _resolve_target_embed_url(new_base_url, hint_names, target_views_cache[new_cid])
            next_body, cnt, r_status = replace_native_embed_db_urls(
                updated_body,
                old_db_cid=old_cid,
                new_db_url=resolved_new_url,
                expected_count=len(o_items),
            )
            if r_status == "ok":
                updated_body = next_body
                page_changed = True
                for it in o_items:
                    it["new_db_url"] = resolved_new_url
                    it["status"] = "would_update"
                    pending_ok_items.append(it)
            elif r_status == "not_found":
                for it in o_items:
                    it["status"] = "embed_not_found"
                    it["reason"] = f"本文内に旧DB {old_cid} を指す native-embed:database が見つかりません"
                    actions.append(it)
            else:
                for it in o_items:
                    it["status"] = "ambiguous_embed_count"
                    it["reason"] = f"旧DB {old_cid} の埋め込み数({cnt})と不一致件数({len(o_items)})が異なるため手動確認"
                    actions.append(it)

        if page_changed and pending_ok_items:
            if apply:
                client.update_page(
                    page_id=page_cid,
                    space_key=eff_space,
                    title=cur_title,
                    body=updated_body,
                    current_version=cur_ver,
                )
                for it in pending_ok_items:
                    it["status"] = "updated"
                    actions.append(it)
            else:
                actions.extend(pending_ok_items)

    if not report_path:
        run_ts = time.strftime("%Y%m%d_%H%M%S")
        report_path = os.path.join(paths["runs_dir"], f"{run_ts}_{group_id}_linked_db_source_repair.md")
    os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
    md_text = _build_markdown_report(
        project_id=project_id,
        group_id=group_id,
        env=env,
        apply_mode=apply,
        stats=stats,
        actions=actions,
    )
    atomic_write_text(report_path, md_text, encoding="utf-8")

    return {
        "stats": stats,
        "actions": actions,
        "report_path": report_path,
    }


def main(argv: Optional[List[str]] = None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(
        description="移行済みグループの Linked DB ビューのソースDBズレを Views API (data_source_id) で確認・修正します（既定は DRY-RUN）。"
    )
    parser.add_argument("project_id", help="プロジェクトID")
    parser.add_argument("group_id", help="グループID")
    parser.add_argument("--env", choices=["test", "prod"], required=True, help="対象環境")
    parser.add_argument("--phase", choices=["pre", "final"], default="pre", help="ソースZIP参照フェーズ（既定: pre）")
    parser.add_argument("--base-dir", default="projects", help="projects ディレクトリのベースパス")
    parser.add_argument("--zip", dest="zips", action="append", default=None, help="対象エクスポートZIPの明示指定（複数指定可）")
    parser.add_argument("--api-cache", default=None, help="API-ENRICH SQLite キャッシュパス（任意）")
    parser.add_argument("--space-key", default=None, help="Confluence スペースキー（省略時は project.json から自動取得）")
    parser.add_argument("--workers", type=int, default=4, help="Notion API 並列ワーカー数（既定: 4）")
    parser.add_argument("--report", default=None, help="Markdown レポート出力先パス（省略時は runs_dir 配下）")
    parser.add_argument("--apply", action="store_true", help="実際に Confluence ページを更新する（省略時は DRY-RUN）")
    args = parser.parse_args(argv)

    res = run_repair(
        project_id=args.project_id,
        group_id=args.group_id,
        env=args.env,
        phase=args.phase,
        base_dir=args.base_dir,
        zip_paths_override=args.zips,
        api_cache_path=args.api_cache,
        space_key_override=args.space_key,
        report_path=args.report,
        apply=bool(args.apply),
        max_workers=max(1, int(args.workers)),
    )
    st = res["stats"]
    actions = res["actions"]
    updated_cnt = sum(1 for a in actions if a["status"] in ("would_update", "updated"))
    manual_cnt = len(actions) - updated_cnt
    mode_lbl = "APPLY" if args.apply else "DRY-RUN"
    print(
        f"🔍 Linked DB ビュー ソースDB ズレ確認 ({mode_lbl}): "
        f"対象={st['total_linked']}件 / API確定={st['api_resolved']}件 / "
        f"一致={st['matched']}件 / 不一致={st['mismatched']}件 / API未取得={st['unresolved_api']}件"
    )
    print(f"   自動差し替え{'完了' if args.apply else '予定'}: {updated_cnt} 件 / 要手動確認: {manual_cnt} 件")
    print(f"   レポート: {res['report_path']}")
    if not args.apply and updated_cnt > 0:
        print("💡 実際に Confluence ページを更新するには --apply を付けて再実行してください。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
