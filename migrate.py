#!/usr/bin/env python3
"""
Notion to Confluence 移行メインスクリプト。
Notion からページツリー・DBを取得し、Confluence 上へ同一階層で移行します。
"""

import os
import re
import sys
import json
import gc
import hashlib
import logging
import logging.handlers
import argparse
import warnings
import time
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional, Tuple
from dotenv import load_dotenv

warnings.filterwarnings("ignore", message=".*NotOpenSSLWarning.*")
warnings.filterwarnings("ignore", category=UserWarning)

import glob
import zipfile
from src.extractor import (
    NotionExtractor,
    PageNode,
    analyze_database_child_page_stats,
    count_migratable_nodes,
    extract_subtrees_container,
    find_subtree_node,
    find_subtree_with_parent,
    get_node_external_synced_blocks,
    get_node_missing_zip_attachments,
    get_node_unresolved_external_dbs,
    get_node_unresolved_external_pages,
    get_node_unsupported_page_elements,
    is_aggregatable_row_subpage,
    normalize_subtree_queries,
    subtree_contains_database,
)
from src.html_extractor import HtmlZipExtractor, MultiZipExtractor, expand_bundle_zips
from src.importer import ConfluenceImporter, is_dns_resolution_error
from src.verifier import MigrationVerifier
from src.checkpoint import MigrationCheckpoint, CheckpointWriteError
from src.db_triage import (
    DEFAULT_STATIC_TABLE_MAX_COLS,
    DEFAULT_STATIC_TABLE_MAX_ROWS,
    apply_db_consolidations,
    collect_db_triage_rows,
    collect_static_table_candidate_ids,
    export_db_triage_csv,
    format_db_triage_table,
    load_db_triage_cell_limits,
    load_db_triage_consolidations,
    load_db_triage_overrides,
    resolve_db_migration_mode,
)
from src.cancellation import CancellationManager, MigrationCancelledException
from src.telemetry import SanitizedTelemetry
from src.api_enricher import NotionApiEnricher
from src.worksheet import WorksheetManager
from src.dashboard import MigrationDashboard
from src.step1_cache import (
    default_step1_cache_path,
    load_step1_cache,
    load_step1_cache_payload,
    normalize_subtree_scope,
    save_step1_cache,
)
from src.user_mapper import UserMappingManager
from src.title_rules import (
    DEFAULT_DUPLICATE_TITLE_THRESHOLD,
    collect_tree_title_counts,
    extract_flagged_titles_for_space,
    extract_keep_unsuffixed_ids_for_space,
    load_title_rules,
    save_title_counts,
)
from src.logger_util import setup_notice_log_level, setup_uncaught_exception_handler
from src.timezone_util import get_local_timezone

setup_notice_log_level()
setup_uncaught_exception_handler()

load_dotenv()
if hasattr(time, "tzset"):
    try:
        time.tzset()
    except Exception:
        pass



def setup_logger(verbose: bool = False, dashboard_mode: bool = False, log_file: str = "migration.log"):
    """ログ設定。ダッシュボード有効時はコンソールへのINFOログ出力を抑制し、ファイルへ記録して端末の行乱れを防止する。"""
    level = logging.DEBUG if verbose else logging.INFO
    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    root_logger.handlers = []

    # 1. 常に migration.log に詳細なログを出力（UTF-8 / 20MB x 5世代ローテーション）
    file_handler = logging.handlers.RotatingFileHandler(
        log_file, mode="a", maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    try:
        if os.path.exists(log_file):
            os.chmod(log_file, 0o600)
    except Exception:
        pass
    file_handler.setLevel(level)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%H:%M:%S")
    )
    root_logger.addHandler(file_handler)

    # 2. コンソール出力ハンドラー
    if not dashboard_mode:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(level)
        console_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
        )
        root_logger.addHandler(console_handler)
    else:
        # ダッシュボード表示中は画面乱れ防止のためCRITICALのみコンソール出力
        console_handler = logging.StreamHandler(sys.stderr)
        console_handler.setLevel(logging.CRITICAL)
        root_logger.addHandler(console_handler)


def print_tree(node: PageNode, depth: int = 0, skip_notion_ids: Optional[Set[str]] = None):
    norm_skip = {str(x).replace("-", "").lower() for x in (skip_notion_ids or ()) if x}
    skipped_counter = [0]

    def _has_unmigrated(n: PageNode) -> bool:
        nid = str(getattr(n, "id", "") or "").replace("-", "").lower()
        if not norm_skip or nid not in norm_skip:
            return True
        if getattr(n, "node_type", "") == "database":
            # aggregated/skip DB配下のdatabase_row自体は未移行とみなさない
            return any(_has_unmigrated(sub) for c in (n.children or []) for sub in (getattr(c, "children", None) or []))
        return any(_has_unmigrated(c) for c in (n.children or []))

    def _walk_print(n: PageNode, d: int) -> None:
        nid = str(getattr(n, "id", "") or "").replace("-", "").lower()
        is_skipped = bool(norm_skip and nid in norm_skip)
        if is_skipped and not _has_unmigrated(n):
            skipped_counter[0] += 1
            return
        indent = "  " * d
        type_emoji = "📊" if n.node_type == "database" else ("📋" if n.node_type == "database_row" else "📄")
        skip_mark = " [親のみ移行済]" if is_skipped else ""
        print(f"{indent}{type_emoji} [{n.node_type}] {n.title} (Blocks: {len(n.blocks)}){skip_mark}")
        for child in n.children:
            _walk_print(child, d + 1)

    _walk_print(node, depth)
    if skipped_counter[0] > 0:
        print(f"  ⏭️ 移行済みのためスキップ・非表示: {skipped_counter[0]} 件のノード/サブツリー")


def collect_tree_stats(
    node: PageNode,
    individual_db_child_threshold: int = 0,
    db_mode_overrides: Optional[Dict[str, str]] = None,
    aggregate_row_subpages: bool = False,
    row_subpage_max_blocks: int = 50,
    skip_notion_ids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    stats = {
        "total": 0,
        "pages": 0,
        "databases": 0,
        "database_rows": 0,
        "aggregated_row_subpages": 0,
        "row_subpage_agg_pages": 0,
        "max_depth": 0,
    }

    def _count_subtree_pages(sub: PageNode) -> int:
        cnt = 1 if sub.node_type == "page" else 0
        for gc in (getattr(sub, "children", None) or []):
            cnt += _count_subtree_pages(gc)
        return cnt

    norm_skip_ids = {str(x).replace("-", "").lower() for x in (skip_notion_ids or ()) if x}

    def _traverse(n: PageNode, depth: int):
        nid_norm = str(getattr(n, "id", "") or "").replace("-", "").lower()
        is_skipped = bool(norm_skip_ids and nid_norm and nid_norm in norm_skip_ids)
        if not is_skipped:
            if n.node_type == "database":
                stats["databases"] += 1
            elif n.node_type == "database_row":
                stats["database_rows"] += 1
            else:
                stats["pages"] += 1
            if depth > stats["max_depth"]:
                stats["max_depth"] = depth
        has_row_agg = False
        if is_skipped and n.node_type == "database":
            db_mode = resolve_db_migration_mode(
                n,
                individual_db_child_threshold=individual_db_child_threshold,
                mode_overrides=db_mode_overrides,
            )
            db_stats = analyze_database_child_page_stats(n)
            if db_mode in ("skip", "consolidate") or db_stats["skip_child_pages"]:
                return
            if db_mode in ("aggregated", "csv_only"):
                for row_c in (n.children or []):
                    r_norm = str(getattr(row_c, "id", "") or "").replace("-", "").lower()
                    subpages_done = f"{r_norm}__subpages" in norm_skip_ids
                    row_has_unmigrated_agg = False
                    for sub in (getattr(row_c, "children", None) or []):
                        if aggregate_row_subpages and is_aggregatable_row_subpage(sub, max_blocks=row_subpage_max_blocks):
                            s_norm = str(getattr(sub, "id", "") or "").replace("-", "").lower()
                            if not subpages_done and s_norm not in norm_skip_ids:
                                stats["aggregated_row_subpages"] += _count_subtree_pages(sub)
                                row_has_unmigrated_agg = True
                        else:
                            _traverse(sub, depth + 2)
                    if row_has_unmigrated_agg:
                        stats["row_subpage_agg_pages"] += 1
                return
        for child in n.children:
            if (
                aggregate_row_subpages
                and n.node_type == "database_row"
                and is_aggregatable_row_subpage(child, max_blocks=row_subpage_max_blocks)
            ):
                c_norm = str(getattr(child, "id", "") or "").replace("-", "").lower()
                subpages_done = f"{nid_norm}__subpages" in norm_skip_ids
                if not is_skipped or (not subpages_done and c_norm not in norm_skip_ids):
                    stats["aggregated_row_subpages"] += _count_subtree_pages(child)
                    has_row_agg = True
                continue
            _traverse(child, depth + 1)
        if has_row_agg:
            stats["row_subpage_agg_pages"] += 1

    _traverse(node, 1)
    # total は実際に作成・移行されるページ数（ダッシュボード母数と完全一致）
    stats["total"] = count_migratable_nodes(
        node,
        individual_db_child_threshold=individual_db_child_threshold,
        db_mode_overrides=db_mode_overrides,
        aggregate_row_subpages=aggregate_row_subpages,
        row_subpage_max_blocks=row_subpage_max_blocks,
        skip_notion_ids=norm_skip_ids or None,
    )
    return stats


def print_tree_summary(
    root: PageNode,
    verbose: bool = False,
    show_all: bool = False,
    individual_db_child_threshold: int = 0,
    db_mode_overrides: Optional[Dict[str, str]] = None,
    aggregate_row_subpages: bool = False,
    row_subpage_max_blocks: int = 50,
    skip_notion_ids: Optional[Set[str]] = None,
):
    """
    Notionツリー構造の標準出力を表示する。
    ページ数が多数（25件超）の場合は、端末画面の圧迫を防ぐため
    主要セクションとノード種別内訳をサマライズして表示する。
    """
    stats = collect_tree_stats(
        root,
        individual_db_child_threshold=individual_db_child_threshold,
        db_mode_overrides=db_mode_overrides,
        aggregate_row_subpages=aggregate_row_subpages,
        row_subpage_max_blocks=row_subpage_max_blocks,
        skip_notion_ids=skip_notion_ids,
    )
    threshold = 25

    if stats["total"] <= threshold or verbose or show_all:
        print("🌲 抽出されたNotionツリー構造:")
        print_tree(root, skip_notion_ids={str(x).replace("-", "").lower() for x in (skip_notion_ids or ()) if x} or None)
        print("")
        return

    print(f"🌲 抽出されたNotionツリー概要 (合計: {stats['total']} ノード):")
    print(f"  • 📄 通常ページ      : {stats['pages']} 件")
    if stats.get("aggregated_row_subpages"):
        print(
            f"  • 📦 レコード子集約  : {stats['aggregated_row_subpages']} 件 "
            f"-> {stats.get('row_subpage_agg_pages', 0)} ページ (DBレコード単位の集約ページへ統合)"
        )
    if stats["databases"]:
        print(f"  • 📊 データベース    : {stats['databases']} 件")
    if stats["database_rows"]:
        creatable_rows = max(0, stats["total"] - stats["pages"] - stats["databases"])
        print(f"  • 📋 データベース行  : {stats['database_rows']} 件 (うち子ページ作成対象: {creatable_rows} 件)")
    print(f"  • 階層の最大深度    : {stats['max_depth']} 階層")
    print("")

    print("📂 主要セクション別内訳 (上位階層プレビュー):")
    type_emoji = "📊" if root.node_type == "database" else "📄"
    print(f"{type_emoji} [{root.node_type}] {root.title}")

    max_children_preview = 8
    norm_skip_set = {str(x).replace("-", "").lower() for x in (skip_notion_ids or ()) if x}
    visible_sections = []
    skipped_sections_count = 0
    for child in root.children:
        c_stats = collect_tree_stats(
            child,
            individual_db_child_threshold=individual_db_child_threshold,
            db_mode_overrides=db_mode_overrides,
            aggregate_row_subpages=aggregate_row_subpages,
            row_subpage_max_blocks=row_subpage_max_blocks,
            skip_notion_ids=skip_notion_ids,
        )
        norm_cid = str(getattr(child, "id", "") or "").replace("-", "").lower()
        is_c_skipped = bool(norm_skip_set and norm_cid in norm_skip_set)
        if c_stats["total"] == 0 and is_c_skipped:
            skipped_sections_count += 1
            continue
        visible_sections.append((child, c_stats, is_c_skipped))

    children_to_show = visible_sections[:max_children_preview]
    has_trailing = len(visible_sections) > max_children_preview or skipped_sections_count > 0
    for idx, (child, c_stats, is_c_skipped) in enumerate(children_to_show):
        is_last = (idx == len(children_to_show) - 1) and not has_trailing
        prefix = "└── " if is_last else "├── "
        c_type_emoji = "📊" if child.node_type == "database" else ("📋" if child.node_type == "database_row" else "📄")

        if c_stats["total"] > 1 or (is_c_skipped and c_stats["total"] >= 1):
            detail_parts = []
            if c_stats["pages"]:
                detail_parts.append(f"ページ: {c_stats['pages']}件")
            if c_stats["databases"]:
                detail_parts.append(f"DB: {c_stats['databases']}件")
            if c_stats["database_rows"]:
                detail_parts.append(f"DB行: {c_stats['database_rows']}件")
            prefix_skip = "本体移行済・残: " if is_c_skipped else ""
            detail_str = f" ({prefix_skip}{', '.join(detail_parts)})" if detail_parts else ""
        elif child.node_type == "database" and child.children:
            detail_str = f" ({len(child.children)} 行)"
        else:
            detail_str = ""

        print(f"  {prefix}{c_type_emoji} {child.title}{detail_str}")

        # 子ノード直下のデータベースをプレビュー表示
        sub_dbs = [sc for sc in child.children if sc.node_type == "database"]
        sub_prefix = "      " if is_last else "  │   "
        for sdb in sub_dbs:
            sdb_norm = str(getattr(sdb, "id", "") or "").replace("-", "").lower()
            if norm_skip_set and sdb_norm in norm_skip_set:
                continue
            print(f"{sub_prefix}📊 [database] {sdb.title} ({len(sdb.children)} 行)")

    if len(visible_sections) > max_children_preview:
        remaining_children = len(visible_sections) - max_children_preview
        print(f"  {'├──' if skipped_sections_count > 0 else '└──'} ... 他 {remaining_children} 件の主要ページ・セクション")
    if skipped_sections_count > 0:
        print(f"  └── ⏭️ 移行済みセクション（スキップ）: {skipped_sections_count} 件")

    print("")
    print(f"💡 ページ総数が多いため概要のみ表示しています。全 {stats['total']} 件の全階層ツリーを展開表示するには `--show-all-pages` または `--verbose` を指定してください。")
    print("")


def _collect_warning_pages(root: PageNode, getter) -> Tuple[int, List[Tuple[PageNode, List[Dict[str, Any]]]]]:
    """ツリー全体から指定の警告コレクタに該当するページ一覧と総件数を収集する。"""
    total_count = 0
    affected_pages: List[Tuple[PageNode, List[Dict[str, Any]]]] = []

    def _traverse(n: PageNode):
        nonlocal total_count
        items = getter(n)
        if items:
            total_count += len(items)
            affected_pages.append((n, items))
        for c in n.children:
            _traverse(c)

    _traverse(root)
    return total_count, affected_pages


def collect_external_synced_pages(root: PageNode) -> Tuple[int, List[Tuple[PageNode, List[Dict[str, Any]]]]]:
    """ツリー全体からHTML未収録の外部同期ブロックを含むページ一覧と総件数を収集する。"""
    return _collect_warning_pages(root, get_node_external_synced_blocks)


def collect_unresolved_external_db_pages(root: PageNode) -> Tuple[int, List[Tuple[PageNode, List[Dict[str, Any]]]]]:
    """ツリー全体から移行対象外（ZIP未収録）の外部データベース参照を含むページ一覧と総件数を収集する。"""
    return _collect_warning_pages(root, get_node_unresolved_external_dbs)


def collect_unresolved_external_page_refs(root: PageNode) -> Tuple[int, List[Tuple[PageNode, List[Dict[str, Any]]]]]:
    """ツリー全体から移行対象外（ZIP未収録）の外部ページ参照を含むページ一覧と総件数を収集する。"""
    return _collect_warning_pages(root, get_node_unresolved_external_pages)


def collect_missing_zip_attachment_pages(root: PageNode) -> Tuple[int, List[Tuple[PageNode, List[Dict[str, Any]]]]]:
    """ツリー全体からZIP未収録の添付ファイル・メディアを含むページ一覧と総件数を収集する。"""
    return _collect_warning_pages(root, get_node_missing_zip_attachments)


def collect_unsupported_element_pages(root: PageNode) -> Tuple[int, List[Tuple[PageNode, List[Dict[str, Any]]]]]:
    """ツリー全体から未対応要素・外部アプリ埋め込みを含むページ一覧と総件数を収集する。"""
    return _collect_warning_pages(root, get_node_unsupported_page_elements)


def _print_dry_run_warning_section(
    header_label: str,
    total_count: int,
    affected_pages: List[Tuple[PageNode, List[Dict[str, Any]]]],
    show_details: bool = True,
    detail_hint: Optional[str] = None,
):
    if total_count <= 0:
        return
    suffix = ":" if show_details else "（詳細はデフォルト非表示）"
    print(
        f"⚠️ {header_label}を {total_count} 件検出しました"
        f"（対象ページ: {len(affected_pages)} 件）{suffix}"
    )
    if not show_details:
        if detail_hint:
            print(f"   💡 {detail_hint}")
        return
    for node, items in affected_pages:
        print(f"  - [{node.node_type}] {node.title} (ID: {node.id}): {len(items)} 件")
        for item in items:
            msg = item.get("message")
            if msg:
                print(f"      ⚠️ {msg}")


def print_dry_run_summary(
    tree: PageNode,
    telemetry: SanitizedTelemetry,
    show_external_warnings: bool = False,
):
    """ドライラン結果サマリー（WARNING件数・各種警告検出ページ一覧）を表示する。"""
    ext_total, affected_pages = collect_external_synced_pages(tree)
    ext_db_total, affected_db_pages = collect_unresolved_external_db_pages(tree)
    ext_page_total, affected_page_refs = collect_unresolved_external_page_refs(tree)
    missing_att_total, affected_att_pages = collect_missing_zip_attachment_pages(tree)
    unsup_total, affected_unsup_pages = collect_unsupported_element_pages(tree)
    warning_count = telemetry.total_warnings_count

    print("--------------------------------------------------")
    print(f"ドライラン結果サマリー: WARNING {warning_count} 件")
    _print_dry_run_warning_section("HTMLエクスポート未収録の外部同期ブロック", ext_total, affected_pages)
    _print_dry_run_warning_section("移行対象外（ZIP未収録）の外部データベース参照", ext_db_total, affected_db_pages)
    _print_dry_run_warning_section(
        "移行対象外（ZIP未収録）の外部ページ参照",
        ext_page_total,
        affected_page_refs,
        show_details=show_external_warnings,
        detail_hint="詳細を表示するには `--show-external-warnings` を指定して `--dry-run` を実行してください。",
    )
    _print_dry_run_warning_section(
        "ZIP未収録の添付ファイル・メディア",
        missing_att_total,
        affected_att_pages,
        show_details=show_external_warnings,
        detail_hint="詳細を表示するには `--show-external-warnings` を指定して `--dry-run` を実行してください。",
    )
    _print_dry_run_warning_section("未対応要素・外部アプリ埋め込み（フォールバック注記対象）", unsup_total, affected_unsup_pages)


def _is_external_link_warning(warning_msg: str) -> bool:
    return (
        "移行対象外（ZIP未収録）の外部ページ参照を検出しました" in warning_msg
        or "移行対象外（ZIP未収録）の外部データベース参照を検出しました" in warning_msg
    )


def print_verification_results(verify_results: List[Dict[str, Any]], verbose: bool = False, show_all: bool = False):
    """整合性検証結果をサマライズ表示する。"""
    pass_count = sum(1 for r in verify_results if r["status"] == "PASS")
    warn_count = sum(1 for r in verify_results if r["status"] == "WARN")
    fail_count = sum(1 for r in verify_results if r["status"] == "FAIL")
    total_warning_items = sum(len(r.get("warnings", [])) for r in verify_results)

    ext_page_warn_pages = 0
    ext_page_warn_items = 0
    ext_db_warn_pages = 0
    ext_db_warn_items = 0
    for r in verify_results:
        for w in r.get("warnings", []):
            m_items = re.search(r"\((\d+)\s*件\)", w)
            cnt = int(m_items.group(1)) if m_items else 1
            if "移行対象外（ZIP未収録）の外部ページ参照を検出しました" in w:
                ext_page_warn_pages += 1
                ext_page_warn_items += cnt
            elif "移行対象外（ZIP未収録）の外部データベース参照を検出しました" in w:
                ext_db_warn_pages += 1
                ext_db_warn_items += cnt

    print("--------------------------------------------------")
    print(f"検証サマリー: 合計 {len(verify_results)} ページ | 正常: {pass_count} | 警告: {warn_count} | 失敗: {fail_count}")
    if total_warning_items > 0:
        print(f"  ⚠️ 検出された警告詳細: {total_warning_items} 件")
    if ext_page_warn_items > 0:
        print(f"  ⚠️ 移行対象外（ZIP未収録）の外部ページ参照警告: {ext_page_warn_items} 件 (対象ページ: {ext_page_warn_pages} 件)")
    if ext_db_warn_items > 0:
        print(f"  ⚠️ 移行対象外（ZIP未収録）の外部データベース参照警告: {ext_db_warn_items} 件 (対象ページ: {ext_db_warn_pages} 件)")

    if verbose or show_all:
        for r in verify_results:
            other_warnings = [w for w in r.get("warnings", []) if not _is_external_link_warning(w)]
            icon = "✅" if r["status"] == "PASS" else ("⚠️" if r["status"] == "WARN" else "❌")
            print(f"{icon} [{r['status']}] {r['title']} (ID: {r['page_id']})")
            for chk in r["checks_passed"]:
                if verbose:
                    print(f"     ✓ {chk}")
            for w in other_warnings:
                print(f"     ⚠️ {w}")
            for iss in r["issues"]:
                print(f"     ❌ {iss}")
    else:
        # デフォルトは問題（外部リンク警告以外の警告・失敗）のあるページのみを抽出して報告し、PASS個別行や外部リンク詳細は非表示
        abnormal_results = [
            r for r in verify_results
            if r.get("issues") or any(not _is_external_link_warning(w) for w in r.get("warnings", []))
        ]
        if abnormal_results:
            print(f"\n⚠️ 確認・対応が必要なページ ({len(abnormal_results)} 件):")
            for r in abnormal_results:
                other_warnings = [w for w in r.get("warnings", []) if not _is_external_link_warning(w)]
                icon = "❌" if r.get("issues") else "⚠️"
                print(f"{icon} [{r['status']}] {r['title']} (ID: {r['page_id']})")
                for w in other_warnings:
                    print(f"     ⚠️ {w}")
                for iss in r["issues"]:
                    print(f"     ❌ {iss}")
        else:
            if ext_page_warn_items > 0 or ext_db_warn_items > 0:
                print("✅ 外部リンク警告以外の重大な警告・エラーはありません。")
            else:
                print("✅ 全ページが整合性検証に完全合格しました（警告・エラーなし）。")
        print("💡 全ページの個別検証項目を表示するには `--verbose` または `--show-all-pages` を指定してください。")


def _sanitize_cli_args_for_report(argv: Optional[List[str]] = None) -> str:
    """レポート記録用にコマンドライン引数を整形し、トークン等の機密値をマスクする。"""
    tokens = list(sys.argv[1:] if argv is None else argv)
    if not tokens:
        return "(なし)"
    secret_flags = ("--notion-token", "--token", "--api-token", "--password", "--secret")
    masked: List[str] = []
    mask_next = False
    for tok in tokens:
        if mask_next:
            masked.append("***")
            mask_next = False
            continue
        matched_eq = False
        for sf in secret_flags:
            if tok == sf:
                masked.append(tok)
                mask_next = True
                matched_eq = True
                break
            if tok.startswith(sf + "="):
                masked.append(f"{sf}=***")
                matched_eq = True
                break
        if not matched_eq:
            masked.append(tok)
    return " ".join(masked)


def _filter_report_telemetry_warnings(telemetry_warnings: Optional[List[Any]]) -> List[Any]:
    """Step 3 の外部DB/ページ参照警告と重複するテレメトリ警告を除外する。"""
    return [
        w
        for w in (telemetry_warnings or [])
        if not str(w).startswith("Unresolved external database reference")
        and not str(w).startswith("Unresolved external page reference")
    ]


def write_failures_and_warnings_report(
    finished_at: datetime,
    pass2_errors: Optional[List[Dict[str, Any]]] = None,
    telemetry_errors: Optional[List[Any]] = None,
    telemetry_warnings: Optional[List[Any]] = None,
    verify_results: Optional[List[Dict[str, Any]]] = None,
    mapping: Optional[Dict[str, Dict[str, Any]]] = None,
    total_elapsed: Optional[float] = None,
    step1_elapsed: Optional[float] = None,
    step2_elapsed: Optional[float] = None,
    step3_elapsed: Optional[float] = None,
    output_dir: str = "reports",
    confluence_base_url: Optional[str] = None,
    space_key: Optional[str] = None,
    migrated_roots: Optional[List[Tuple[str, str, str]]] = None,
    subtree_ids: Optional[List[str]] = None,
    exclude_child_subtrees: bool = False,
    only_unmigrated: bool = False,
    cli_options: Optional[str] = None,
) -> str:
    """移行・検証の成功サマリーと全件の失敗・警告リストを日時付きファイル名で出力する（上書き防止）。"""
    os.makedirs(output_dir, exist_ok=True)
    ts_str = finished_at.strftime("%Y%m%d_%H%M%S")
    report_path = os.path.join(output_dir, f"migration_issues_{ts_str}.md")
    if os.path.exists(report_path):
        ms = finished_at.strftime("%f")[:3]
        candidate = os.path.join(output_dir, f"migration_issues_{ts_str}_{ms}.md")
        seq = 1
        while os.path.exists(candidate):
            candidate = os.path.join(output_dir, f"migration_issues_{ts_str}_{ms}_{seq}.md")
            seq += 1
        report_path = candidate

    p2_errs = list(pass2_errors or [])
    tel_errs = list(telemetry_errors or [])
    # 整合性検証 (Step 3) の外部DB/ページ参照警告と重複するため、テレメトリ側の同種警告はレポートから除外する
    tel_warns = _filter_report_telemetry_warnings(telemetry_warnings)
    v_results = list(verify_results or [])
    v_pass = sum(1 for r in v_results if r.get("status") == "PASS")
    v_warn = sum(1 for r in v_results if r.get("status") == "WARN")
    v_fail = sum(1 for r in v_results if r.get("status") == "FAIL")
    v_fails = [r for r in v_results if r.get("issues")]
    v_warns = [r for r in v_results if r.get("warnings")]

    map_items = list((mapping or {}).values())
    conf_id_to_url: Dict[str, str] = {}
    type_counts: Dict[str, int] = {}
    for item in map_items:
        nt = str(item.get("node_type") or "other")
        type_counts[nt] = type_counts.get(nt, 0) + 1
        cid = str(item.get("confluence_id") or "").strip()
        curl = str(item.get("url") or "").strip()
        if cid and curl and cid not in conf_id_to_url:
            conf_id_to_url[cid] = curl

    norm_base = str(confluence_base_url or "").strip().rstrip("/")
    if norm_base and not norm_base.endswith("/wiki"):
        norm_base = f"{norm_base}/wiki"
    norm_space = str(space_key or "").strip()

    def _format_conf_id_link(raw_id: Any) -> str:
        cid = str(raw_id or "").strip()
        if not cid:
            return "(ID: 不明)"
        url = conf_id_to_url.get(cid, "")
        if not url and norm_base and norm_space:
            url = f"{norm_base}/spaces/{norm_space}/pages/{cid}"
        if url:
            return f"([{cid}]({url}))"
        return f"(ID: {cid})"
    type_breakdown = ", ".join(f"{k}: {v}" for k, v in sorted(type_counts.items())) if type_counts else "なし"

    timing_parts: List[str] = []
    if total_elapsed is not None:
        timing_parts.append(f"合計 {total_elapsed:.2f}s")
    if step1_elapsed is not None:
        timing_parts.append(f"抽出 {step1_elapsed:.2f}s")
    if step2_elapsed is not None:
        timing_parts.append(f"移行 {step2_elapsed:.2f}s")
    if step3_elapsed is not None:
        timing_parts.append(f"検証 {step3_elapsed:.2f}s")

    lines: List[str] = [
        "# 移行サマリー・失敗/警告レポート",
        "",
        f"- **生成日時**: {finished_at.isoformat()}",
    ]
    if migrated_roots:
        roots_str = ", ".join(f"[{r_title}] (`{r_type}` / Notion ID: `{r_id}`)" for r_title, r_id, r_type in migrated_roots)
        lines.append(f"- **移行対象ルート**: {roots_str}")
    if subtree_ids:
        lines.append(f"- **サブツリー指定 (`--subtree-id`)**: {', '.join(f'`{s}`' for s in subtree_ids)}")
    scope_flags: List[str] = []
    if exclude_child_subtrees:
        scope_flags.append("`--exclude-child-subtrees`")
    if only_unmigrated:
        scope_flags.append("`--only-unmigrated`")
    if scope_flags:
        lines.append(f"- **範囲オプション**: {', '.join(scope_flags)}")
    if cli_options:
        lines.append(f"- **指定オプション**: `{cli_options}`")
    lines.extend([
        f"- **移行済み総数**: {len(map_items)} 件（{type_breakdown}）",
        f"- **整合性検証サマリー**: 合計 {len(v_results)} ページ | 正常(PASS): {v_pass} | 警告(WARN): {v_warn} | 失敗(FAIL): {v_fail}",
        f"- **所要時間**: {' / '.join(timing_parts) if timing_parts else '-'}",
        f"- **Step 2 Pass2 失敗**: {len(p2_errs)} 件",
        f"- **テレメトリ エラー**: {len(tel_errs)} 件",
        f"- **移行中の警告**: {len(tel_warns)} 件",
        "",
    ])

    lines.append(f"## 1. Step 2 失敗一覧 ({len(p2_errs) + len(tel_errs)} 件)")
    if p2_errs or tel_errs:
        for pe in p2_errs:
            lines.append(f"- [Pass2] [{pe.get('title')}] {_format_conf_id_link(pe.get('confluence_id'))}: {pe.get('error')}")
        for te in tel_errs:
            if isinstance(te, dict):
                ctx = te.get("context", "")
                msg = te.get("message") or te.get("error") or str(te)
                lines.append(f"- [Error]{f' ({ctx})' if ctx else ''}: {msg}")
            else:
                lines.append(f"- [Error]: {te}")
    else:
        lines.append("- なし")
    lines.append("")

    lines.append(f"## 2. 移行中の警告一覧 ({len(tel_warns)} 件)")
    if tel_warns:
        for tw in tel_warns:
            lines.append(f"- {tw}")
    else:
        lines.append("- なし")
    lines.append("")

    lines.append(f"## 3. 整合性検証 (Step 3) 失敗一覧 ({len(v_fails)} ページ)")
    if v_fails:
        for r in v_fails:
            lines.append(f"### ❌ [{r.get('status')}] {r.get('title')} {_format_conf_id_link(r.get('page_id'))}")
            for iss in r.get("issues", []):
                lines.append(f"- ❌ {iss}")
    else:
        lines.append("- なし")
    lines.append("")

    lines.append(f"## 4. 整合性検証 (Step 3) 警告一覧 ({len(v_warns)} ページ)")
    if v_warns:
        for r in v_warns:
            lines.append(f"### ⚠️ [{r.get('status')}] {r.get('title')} {_format_conf_id_link(r.get('page_id'))}")
            for w in r.get("warnings", []):
                lines.append(f"- ⚠️ {w}")
    else:
        lines.append("- なし")
    lines.append("")

    mapping_entries = list((mapping or {}).items())
    lines.append(f"## 5. 移行済みページ・DB 一覧 ({len(mapping_entries)} 件)")
    if mapping_entries:
        lines.extend([
            "",
            "| No. | 種別 | タイトル | Notion ID | Confluence |",
            "| ---: | :--- | :--- | :--- | :--- |",
        ])
        for idx, (nid, item) in enumerate(mapping_entries, 1):
            nt = str(item.get("node_type") or "page")
            t_str = str(item.get("title") or "").replace("|", "\\|").replace("\n", " ")
            cid = str(item.get("confluence_id") or "").strip()
            curl = str(item.get("url") or "").strip()
            if not curl and cid and norm_base and norm_space:
                path_seg = "database" if nt == "database" else "pages"
                curl = f"{norm_base}/spaces/{norm_space}/{path_seg}/{cid}"
            conf_cell = f"[{cid}]({curl})" if (cid and curl) else (cid or "-")
            lines.append(f"| {idx} | `{nt}` | {t_str} | `{nid}` | {conf_cell} |")
    else:
        lines.append("- なし")
    lines.append("")

    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    try:
        os.chmod(report_path, 0o600)
    except Exception:
        pass
    return report_path


def find_target_database_nodes(root: PageNode, query: str, title_prefix: Optional[str] = None) -> List[PageNode]:
    """ツリー全体からタイトルまたはNotion IDでデータベースノードを検索する。"""
    from src.converter import NotionToConfluenceConverter

    all_dbs: List[PageNode] = []

    def _walk(n: PageNode) -> None:
        if getattr(n, "node_type", None) == "database":
            all_dbs.append(n)
        for c in getattr(n, "children", []) or []:
            _walk(c)

    _walk(root)
    q = str(query or "").strip()
    if not q:
        return []
    q_hex = q.replace("-", "").lower()

    # 1. ID 完全一致 / ハイフン除去一致
    id_matches = [d for d in all_dbs if str(d.id or "").replace("-", "").lower() == q_hex]
    if id_matches:
        return id_matches

    # 2. タイトル完全一致（元タイトル / プレフィックス除去後）
    q_low = q.lower()
    prefix = str(title_prefix or "")

    def _candidate_titles(raw_title: str) -> List[str]:
        t = str(raw_title or "").strip()
        cands = [t.lower()]
        if prefix and t.startswith(prefix):
            cands.append(t[len(prefix):].strip().lower())
        return cands

    exact_matches = [
        d
        for d in all_dbs
        if q_low in _candidate_titles(d.title or "")
    ]
    if exact_matches:
        return exact_matches

    # 3. タイトル部分一致
    return [d for d in all_dbs if q_low in str(d.title or "").lower()]


def _split_database_csv_for_bisect(csv_body: str) -> Tuple[List[str], str, List[str], List[str]]:
    """構造化CSV (<fields>, <views>, <data>) をヘッダ部・データ行・フッタ部に分解する。"""
    lines = (csv_body or "").splitlines()
    try:
        data_start = lines.index("<data>")
        data_end = lines.index("</data>", data_start + 1)
    except ValueError:
        return lines, "", [], []
    if data_start + 1 >= data_end:
        return lines[: data_start + 1], "", [], lines[data_end:]
    prefix_lines = lines[: data_start + 1]
    header_line = lines[data_start + 1]
    data_lines = lines[data_start + 2 : data_end]
    suffix_lines = lines[data_end:]
    return prefix_lines, header_line, data_lines, suffix_lines


def _replace_views_with_minimal(prefix_lines: List[str]) -> List[str]:
    """<views>...</views> セクションをデフォルトの1テーブルビューのみに簡素化する。"""
    try:
        v_start = prefix_lines.index("<views>")
        v_end = prefix_lines.index("</views>", v_start + 1)
    except ValueError:
        return list(prefix_lines)
    minimal_views = [
        "<views>",
        "view_name,layout,filters,sorts,hidden_fields",
        'すべてのデータ,table,"","",""',
        "</views>",
    ]
    return prefix_lines[:v_start] + minimal_views + prefix_lines[v_end + 1 :]


def _build_bisect_csv(prefix_lines: List[str], header_line: str, subset_lines: List[str], suffix_lines: List[str]) -> str:
    out_lines = list(prefix_lines)
    if header_line:
        out_lines.append(header_line)
    out_lines.extend(subset_lines)
    out_lines.extend(suffix_lines)
    return "\n".join(out_lines) + "\n"


def run_debug_create_db_bisect(
    client: Any,
    space_id: str,
    base_title: str,
    parent_id: Optional[str],
    csv_body: str,
) -> int:
    """二分探索で DB 作成失敗の原因箇所（スキーマ/ビュー/特定レコード行）を自動特定する。"""
    import csv as _csv
    import io as _io

    prefix_lines, header_line, data_lines, suffix_lines = _split_database_csv_for_bisect(csv_body)
    if not header_line:
        print("❌ <data> ヘッダ行が見つからないため二分探索できません。")
        return 1

    ts_tag = datetime.now().strftime("%H%M%S")
    attempt_counter = [0]

    def _try_create(label: str, body: str) -> Tuple[bool, str]:
        attempt_counter[0] += 1
        trial_title = f"{base_title[:200]} [bisect-{ts_tag}-{attempt_counter[0]}]"
        try:
            res = client.create_database(
                space_id=space_id,
                title=trial_title,
                parent_id=parent_id,
                csv_body=body,
            )
            created_id = res.get("id")
            if created_id:
                client.delete_database(created_id)
            print(f"   ✅ [{label}] 成功 (作成後即削除)")
            return True, ""
        except Exception as e:
            err_str = str(e)
            print(f"   ❌ [{label}] 失敗: {err_str[:220]}")
            return False, err_str

    print("\n🔎 [BISECT] 原因切り分けを開始します（成功したテストDBは都度自動削除します）")

    # Step 1: レコード 0 件テスト
    zero_csv = _build_bisect_csv(prefix_lines, header_line, [], suffix_lines)
    ok_zero, err_zero = _try_create("0件 (スキーマ+ビューのみ)", zero_csv)
    if not ok_zero:
        print("👉 レコード 0 件でも失敗したため、原因は <fields> または <views> にあります。")
        min_prefix = _replace_views_with_minimal(prefix_lines)
        min_zero_csv = _build_bisect_csv(min_prefix, header_line, [], suffix_lines)
        ok_min, _ = _try_create("0件 + デフォルトViewのみ", min_zero_csv)
        if ok_min:
            print("🎯 [原因特定] <views> 定義（ビュー/フィルタ/ソート/非表示列等）に原因があります！")
            return 1
        print("🎯 [原因特定] <fields> 定義（カラム名/型/設定）またはタイトル等に原因があります。")
        print(f"   エラー詳細: {err_zero}")
        return 1

    if not data_lines:
        print("ℹ️ レコードは 0 件であり、0件テストは成功しました。")
        return 0

    # Step 2: 全件テスト（本当にレコードありで失敗するか確認）
    full_csv = _build_bisect_csv(prefix_lines, header_line, data_lines, suffix_lines)
    ok_full, _ = _try_create(f"全件 ({len(data_lines)} 行)", full_csv)
    if ok_full:
        print("ℹ️ 全件でも成功しました（再現しませんでした）。")
        return 0

    # Step 3: 先頭 k 行で失敗する最小の k (1 <= k <= len(data_lines)) を二分探索
    lo, hi = 1, len(data_lines)
    last_err = ""
    while lo < hi:
        mid = (lo + hi) // 2
        sub_csv = _build_bisect_csv(prefix_lines, header_line, data_lines[:mid], suffix_lines)
        ok_mid, err_mid = _try_create(f"先頭 {mid}/{len(data_lines)} 行", sub_csv)
        if ok_mid:
            lo = mid + 1
        else:
            hi = mid
            last_err = err_mid

    suspect_idx = lo - 1
    suspect_line = data_lines[suspect_idx]
    print("\n" + "=" * 60)
    print(f"🎯 [BISECT 境界特定] 先頭 {lo - 1} 行は成功し、{lo} 行目を追加した時点で失敗しました！")
    print(f"   対象行 (1-based data row #{lo}): {suspect_line}")
    try:
        headers = next(_csv.reader(_io.StringIO(header_line)))
        vals = next(_csv.reader(_io.StringIO(suspect_line)))
        for col_name, col_val in zip(headers, vals):
            print(f"   - {col_name}: {col_val!r}")
    except Exception:
        pass

    # Step 4: 境界行 1 行単体で失敗するか検証
    single_csv = _build_bisect_csv(prefix_lines, header_line, [suspect_line], suffix_lines)
    ok_single, err_single = _try_create(f"行 #{lo} 単体 (1行のみ)", single_csv)
    if not ok_single:
        print(f"🚨 [原因確定] 行 #{lo} は単体でも失敗するため、この行の内容自体が原因です。")
        print(f"   エラー詳細: {err_single}")
    else:
        print(f"🚨 [原因確定] 行 #{lo} 単体では成功するため、先行行との重複・組み合わせ、または行数/容量上限が原因です。")
        if last_err:
            print(f"   失敗時エラー: {last_err}")
    print("=" * 60)
    return 1


def run_debug_create_db(
    tree: PageNode,
    target_query: str,
    conf_url: str,
    conf_user: str,
    conf_token: str,
    conf_space: str,
    conf_parent_id: Optional[str] = None,
    dry_run: bool = False,
    cleanup: bool = False,
    individual_db_child_threshold: int = 20,
    db_mode_overrides: Optional[Dict[str, str]] = None,
    output_dir: str = "reports",
    title_prefix: Optional[str] = None,
    bisect: bool = False,
    conf_api_url: Optional[str] = None,
) -> int:
    """指定した単一DBのCSV生成とConfluence DB作成APIを実行し、詳細を出力するデバッグ用ランナー。"""
    from src.converter import NotionToConfluenceConverter
    from src.db_triage import resolve_db_migration_mode
    from src.importer import ConfluenceClient

    matches = find_target_database_nodes(tree, target_query, title_prefix=title_prefix)
    if not matches:
        all_dbs: List[PageNode] = []

        def _collect(n: PageNode) -> None:
            if getattr(n, "node_type", None) == "database":
                all_dbs.append(n)
            for c in getattr(n, "children", []) or []:
                _collect(c)

        _collect(tree)
        print(f"❌ 指定されたDBが見つかりません: {target_query!r}")
        print(f"   ツリー内のDB一覧 ({len(all_dbs)} 件):")
        for idx, d in enumerate(all_dbs[:30], 1):
            print(f"   {idx:2d}. {d.title!r} (ID: {d.id}, rows={len(getattr(d, 'children', []) or [])})")
        if len(all_dbs) > 30:
            print(f"   ... 他 {len(all_dbs) - 30} 件")
        return 1

    if len(matches) > 1:
        print(f"⚠️ 複数のDBが一致しました ({len(matches)} 件)。先頭の1件を対象にします（厳密にはIDを指定してください）:")
        for idx, d in enumerate(matches, 1):
            print(f"   {idx}. {d.title!r} (ID: {d.id}, rows={len(getattr(d, 'children', []) or [])})")

    db_node = matches[0]
    conv = NotionToConfluenceConverter()
    sanitized_title = db_node.title or "Untitled Database"
    schema = (db_node.properties or {}).get("schema", {})
    views = (db_node.properties or {}).get("views", [])
    rows = getattr(db_node, "children", []) or []
    db_mode = resolve_db_migration_mode(
        db_node,
        individual_db_child_threshold=individual_db_child_threshold,
        mode_overrides=db_mode_overrides,
    )
    is_aggregated = db_mode == "aggregated_page"

    csv_body = conv.generate_database_csv(
        db_node,
        page_link_map={},
        use_text_title=True,
        add_hidden_link_col=is_aggregated,
    )

    os.makedirs(output_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_id = str(db_node.id or "unknown").replace("-", "")[:12]
    csv_dump_path = os.path.join(output_dir, f"debug_db_{safe_id}_{ts}.csv")
    with open(csv_dump_path, "w", encoding="utf-8") as f:
        f.write(csv_body)

    print("\n" + "=" * 60)
    print("🧪 [DEBUG CREATE DB] 対象データベース詳細")
    print("=" * 60)
    print(f"- Notion ID         : {db_node.id}")
    print(f"- 元タイトル        : {db_node.title!r}")
    print(f"- サニタイズ後      : {sanitized_title!r}")
    print(f"- DBモード判定      : {db_mode}")
    print(f"- 行数 / 列数 / View: {len(rows)} 行 / {len(schema)} 列 / {len(views)} ビュー")
    print(f"- CSVサイズ         : {len(csv_body.encode('utf-8'))} bytes ({len(csv_body.splitlines())} 行)")
    print(f"- CSVダンプ保存先   : {csv_dump_path}")
    print("-" * 60)
    csv_lines = csv_body.splitlines()
    preview_limit = 60
    for ln in csv_lines[:preview_limit]:
        print(ln)
    if len(csv_lines) > preview_limit:
        print(f"... (以下 {len(csv_lines) - preview_limit} 行省略。全内容は {csv_dump_path} を参照)")
    print("=" * 60)

    if dry_run:
        print("💡 --dry-run が指定されているため、Confluence API 呼び出しはスキップしました。")
        return 0

    client = ConfluenceClient(conf_api_url or conf_url, conf_user, conf_token, web_url=conf_url)
    space_id = client.get_space_id(conf_space)
    if not space_id:
        print(f"❌ Space ID の取得に失敗しました (space_key={conf_space!r})")
        return 1

    if bisect:
        return run_debug_create_db_bisect(
            client=client,
            space_id=space_id,
            base_title=sanitized_title,
            parent_id=conf_parent_id,
            csv_body=csv_body,
        )

    print(f"🚀 Confluence Database 作成APIを実行中 (space_id={space_id}, parent_id={conf_parent_id})...")
    try:
        res = client.create_database(
            space_id=space_id,
            title=db_node.title,
            parent_id=conf_parent_id,
            csv_body=csv_body,
        )
    except Exception as e:
        print(f"❌ DB作成失敗: {e}")
        return 1

    created_id = res.get("id")
    webui = res.get("_links", {}).get("webui", f"/spaces/{conf_space}/database/{created_id}")
    print(f"✅ DB作成成功! ID={created_id}, Title={res.get('title')!r}")
    print(f"   URL: {getattr(client, 'web_url', None) or client.base_url}{webui}")
    if cleanup and created_id:
        ok = client.delete_database(created_id)
        print(f"🧹 クリーンアップ (--debug-create-db-cleanup): delete_database({created_id}) -> {ok}")
    return 0


def _find_parent_node(root: PageNode, target_id: str) -> Optional[PageNode]:
    """ツリー全体から target_id を直下の子に持つ親ノードを検索する。"""
    for child in getattr(root, "children", []) or []:
        if getattr(child, "id", None) == target_id:
            return root
        found = _find_parent_node(child, target_id)
        if found is not None:
            return found
    return None


def run_recover_db(
    tree: PageNode,
    target_query: str,
    checkpoint: MigrationCheckpoint,
    telemetry: SanitizedTelemetry,
    conf_url: str,
    conf_user: str,
    conf_token: str,
    conf_space: str,
    conf_parent_id: Optional[str] = None,
    dry_run: bool = False,
    title_prefix: Optional[str] = None,
    individual_db_child_threshold: int = 20,
    db_mode_overrides: Optional[Dict[str, str]] = None,
    timezone: Optional[Any] = None,
    user_mapper: Optional[Any] = None,
    metadata_template: Optional[str] = None,
    private_mode: bool = False,
    conf_api_url: Optional[str] = None,
) -> int:
    """指定した単一DBのみをリカバリ（既存DB削除→チェックポイントの子ページ再利用→再作成→後処理）する。"""
    from src.importer import ConfluenceImporter, is_dns_resolution_error
    from src.verifier import MigrationVerifier

    matches = find_target_database_nodes(tree, target_query, title_prefix=title_prefix)
    if not matches:
        print(f"❌ リカバリ対象のDBが見つかりません: {target_query!r}")
        return 1
    if len(matches) > 1:
        print(f"⚠️ 複数のDBが一致しました ({len(matches)} 件)。先頭の1件を対象にします（厳密にはIDを指定してください）:")
        for idx, d in enumerate(matches, 1):
            print(f"   {idx}. {d.title!r} (ID: {d.id})")

    db_node = matches[0]
    parent_node = _find_parent_node(tree, db_node.id)
    target_parent_id = conf_parent_id
    if parent_node is not None:
        p_info = checkpoint.get_node_info(parent_node.id)
        if p_info and p_info.get("confluence_id"):
            target_parent_id = str(p_info["confluence_id"])

    old_info = checkpoint.get_node_info(db_node.id)
    old_conf_id = str(old_info["confluence_id"]) if old_info and old_info.get("confluence_id") else None

    print("\n" + "=" * 60)
    print("🛠️ [RECOVER DB] 対象データベース リカバリ計画")
    print("=" * 60)
    print(f"- Notion ID         : {db_node.id}")
    print(f"- タイトル          : {db_node.title!r}")
    print(f"- 親ページID        : {target_parent_id}")
    print(f"- 既存Confluence DB : {old_conf_id or 'なし (新規作成)'}")
    print("=" * 60)

    if dry_run:
        print("💡 --dry-run が指定されているため、削除・再作成はスキップしました。")
        return 0

    importer = ConfluenceImporter(
        url=conf_url,
        username=conf_user,
        token=conf_token,
        space_key=conf_space,
        checkpoint=checkpoint,
        telemetry=telemetry,
        timezone=timezone,
        user_mapper=user_mapper,
        metadata_template=metadata_template,
        private_mode=private_mode,
        individual_db_child_threshold=individual_db_child_threshold,
        db_mode_overrides=db_mode_overrides or None,
        api_url=conf_api_url,
    )

    if old_conf_id:
        deleted = importer.client.delete_database(old_conf_id)
        print(f"🗑️ 旧 Confluence DB 削除試行 (ID: {old_conf_id}) -> {'成功' if deleted else '未存在/スキップ'}")
    checkpoint.remove_node(db_node.id)

    try:
        new_conf_id = importer._import_node_recursive(db_node, parent_id=target_parent_id, overwrite=True)
        importer.converter.migration_map = importer.migration_map

        # 1. 集約詳細ページ (__details) の DB 戻りリンク・相互リンクを更新
        if importer._is_aggregated_db(db_node):
            importer._update_aggregated_detail_page_pass2(db_node)

        # 2. 個別子ページ (database_row) の DB 戻りリンクを更新
        if new_conf_id and not importer._is_aggregated_db(db_node):
            db_web_url = f"{importer._web_base_url()}/spaces/{importer.space_key}/database/{new_conf_id}"
            for child in getattr(db_node, "children", []) or []:
                if child.id in importer.migration_map:
                    child.parent_db_title = db_node.title
                    child.parent_db_url = db_web_url
                    if child.id in checkpoint.nodes:
                        checkpoint.nodes[child.id]["pass2_done"] = False
                    importer._resolve_and_update_single_node(child)

        # 3. 親ページおよび対象DBを参照している他ページの埋め込み/リンクを更新
        db_id_hex = str(db_node.id or "").replace("-", "").lower()
        affected_pages: List[PageNode] = []
        seen_aff_ids: Set[str] = set()
        if parent_node is not None and parent_node.id in importer.migration_map:
            affected_pages.append(parent_node)
            seen_aff_ids.add(parent_node.id)

        def _collect_ref_pages(n: PageNode) -> None:
            if n.id not in seen_aff_ids and n.node_type in ("page", "database_row") and n.id in importer.migration_map:
                if n.blocks:
                    ref_ids = importer._extract_referenced_node_ids(n.blocks)
                    if db_id_hex in ref_ids:
                        affected_pages.append(n)
                        seen_aff_ids.add(n.id)
            for c in getattr(n, "children", []) or []:
                _collect_ref_pages(c)

        _collect_ref_pages(tree)
        for p_node in affected_pages:
            if p_node.id in checkpoint.nodes:
                checkpoint.nodes[p_node.id]["pass2_done"] = False
            importer._resolve_and_update_single_node(p_node)

        # 4. 親ページPass2更新後に、600件超DBのCSVダウンロード案内パネルを先頭追記
        importer._flush_pending_db_csv_notices()
        importer.resolve_pending_database_row_views(tree)
        checkpoint.save(force=True)
    except Exception as e:
        print(f"❌ DBリカバリ失敗: {e}")
        return 1

    new_info = importer.migration_map.get(db_node.id, {})
    print(f"✅ DBリカバリ完了! ID={new_conf_id}, URL={new_info.get('url', '')}")

    if new_conf_id:
        verifier = MigrationVerifier(
            importer.client,
            db_mode_overrides=db_mode_overrides or None,
            individual_db_child_threshold=individual_db_child_threshold,
        )
        vres = verifier.verify_database_node(db_node, str(new_conf_id), expected_parent_id=target_parent_id)
        print(f"🔍 検証結果: [{vres.get('status')}] issues={len(vres.get('issues', []))}, warnings={len(vres.get('warnings', []))}")
        for w in vres.get("warnings", []):
            print(f"   ⚠️ {w}")
        for iss in vres.get("issues", []):
            print(f"   ❌ {iss}")
    return 0


def print_result_summary(mapping: Dict[str, Dict[str, Any]], result_path: str, show_all: bool = False, verbose: bool = False):
    """移行完了時のページURL一覧をサマライズ表示する。"""
    total = len(mapping)
    threshold = 25

    if total <= threshold or show_all or verbose:
        print("--------------------------------------------------")
        for nid, item in mapping.items():
            print(f" - [{item['node_type']}] {item['title']}")
            print(f"   URL: {item['url']}")
        return

    # 大規模向けサマリー表示
    pages = [m for m in mapping.values() if m.get("node_type") == "page"]
    dbs = [m for m in mapping.values() if m.get("node_type") == "database"]
    rows = [m for m in mapping.values() if m.get("node_type") == "database_row"]

    print("--------------------------------------------------")
    print(f"📊 移行成果サマリー (合計: {total} 件):")
    print(f"  • 📄 通常ページ      : {len(pages)} 件 (Confluenceページ作成・更新完了)")
    if dbs:
        print(f"  • 📊 データベース    : {len(dbs)} 件 (Confluence Databases作成・ビュー設定完了)")
    if rows:
        print(f"  • 📋 データベース行  : {len(rows)} 件 (キーカラムリンク紐付け完了)")

    print("\n🔗 主要ConfluenceアクセスURL:")
    preview_count = 0
    for nid, item in mapping.items():
        if item.get("node_type") in ("page", "database") and preview_count < 6:
            print(f"  • [{item['node_type']}] {item['title']}")
            print(f"    URL: {item['url']}")
            preview_count += 1

    remaining = total - preview_count
    if remaining > 0:
        print(f"  ... 他 {remaining} 件の全ページURLは '{result_path}' に完全記録されています。")

    print(f"\n💡 全 {total} 件のURLを端末に出力するには `--show-all-pages` または `--verbose` を指定してください。")


def print_homonym_warnings(homonym_warnings: List[Dict[str, Any]]):
    """同姓同名ユーザー検知時の WARNING メッセージを標準出力およびログへ出力する。"""
    if not homonym_warnings:
        return
    header = f"⚠️ WARNING: 同姓同名ユーザーを {len(homonym_warnings)} 件検知しました（名前のみ参照の自動確定をスキップ）:"
    print(header)
    logging.warning(header)
    for w in homonym_warnings:
        disp_name = w.get("name", "")
        cands = w.get("candidates", [])
        locs = w.get("affected_locations", [])
        cand_strs = [
            f"id={c.get('id') or '(未取得)'} / email={c.get('email') or '(未取得)'}"
            for c in cands
        ]
        msg_line = f"  • 表示名: {disp_name} ({len(cands)} 名) | 候補: {'; '.join(cand_strs)}"
        print(msg_line)
        logging.warning(msg_line)
        if locs:
            loc_line = f"    影響箇所 ({len(locs)} 件): {', '.join(locs)}"
            print(loc_line)
            logging.warning(loc_line)
        else:
            loc_line = "    影響箇所 (0 件): 名前のみの未解決参照は検出されませんでした"
            print(loc_line)
            logging.warning(loc_line)
    print("")


_RESUMABLE_CLI_OPTIONS = (
    "notion_page_id",
    "zip_paths",
    "zip_dir",
    "title_prefix",
    "new_tree",
    "confluence_parent_id",
    "no_overwrite",
    "no_verify",
    "page_workers",
    "generate_debug_report",
    "debug_report_dir",
    "enrich_via_api",
    "enrich_skip_row_query",
    "enrich_workers",
    "enrich_rate_limit",
    "import_worksheet",
    "external_mapping",
    "timezone",
    "no_dashboard",
    "job_index",
    "job_total",
    "job_root_name",
    "user_mapping",
    "metadata_template",
    "show_all_pages",
    "show_external_warnings",
    "private",
    "visibility",
    "repair_inpage_links",
    "repair_inpage_links_only",
    "individual_db_child_threshold",
    "max_db_create_cells",
    "import_db_triage",
    "auto_static_table",
    "static_table_max_rows",
    "static_table_max_cols",
    "subtree_id",
    "exclude_child_subtrees",
    "only_unmigrated",
    "duplicate_title_threshold",
    "title_rules_file",
    "step1_cache",
    "no_step1_cache",
    "refresh_step1_cache",
    "aggregate_row_subpages",
    "row_subpage_max_blocks",
    "registry",
    "link_registry",
    "fallback_db_view_table",
    "backward_resolve_scope",
    "skip_attachments",
    "api_backfill_dir",
    "backfill_in_step2",
    "backfill_workers",
    "backfill_rate_limit",
    "backfill_max_full_scan_rows",
    "verbose",
)


def _get_explicit_cli_dests(parser: argparse.ArgumentParser, argv: Optional[List[str]] = None) -> set:
    """コマンドライン引数 (argv) で明示的に指定されたオプションの dest 名集合を返す。"""
    tokens = sys.argv[1:] if argv is None else argv
    option_to_dest: Dict[str, str] = {}
    for action in parser._actions:
        for opt in action.option_strings:
            option_to_dest[opt] = action.dest

    explicit: set = set()
    for token in tokens:
        if token == "--":
            break
        if not token.startswith("-") or token == "-":
            continue
        opt_name = token.split("=", 1)[0]
        if opt_name in option_to_dest:
            explicit.add(option_to_dest[opt_name])
        elif not opt_name.startswith("--") and len(opt_name) > 2:
            # 短縮オプションの結合 (-vp など) にも対応
            for ch in opt_name[1:]:
                short_opt = f"-{ch}"
                if short_opt in option_to_dest:
                    explicit.add(option_to_dest[short_opt])
    return explicit


def restore_cli_options_from_checkpoint(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    saved_source: Dict[str, Any],
    argv: Optional[List[str]] = None,
) -> List[str]:
    """チェックポイントの source_info から前回の CLI オプションを args に復元する（明示指定された引数は上書きしない）。"""
    if not isinstance(saved_source, dict):
        return []

    explicit_dests = _get_explicit_cli_dests(parser, argv=argv)
    for dest in _RESUMABLE_CLI_OPTIONS:
        if hasattr(args, dest) and getattr(args, dest) != parser.get_default(dest):
            explicit_dests.add(dest)

    # --zip / --zip-dir のいずれかが明示指定された場合は、もう片方をチェックポイントから復元しない
    zip_explicit = bool({"zip_paths", "zip_dir"} & explicit_dests)
    # --private / --visibility のいずれかが明示指定された場合は、公開範囲の上書きを防ぐ
    visibility_explicit = bool({"private", "visibility"} & explicit_dests)

    saved_cli = saved_source.get("cli_options")
    saved_cli_dict = saved_cli if isinstance(saved_cli, dict) else {}

    restored: List[str] = []
    for dest in _RESUMABLE_CLI_OPTIONS:
        if dest in explicit_dests:
            continue
        if dest in ("zip_paths", "zip_dir") and zip_explicit:
            continue
        if dest in ("private", "visibility") and visibility_explicit:
            continue

        if dest in saved_cli_dict:
            val = saved_cli_dict[dest]
        elif dest in saved_source:
            val = saved_source[dest]
        else:
            continue

        if val is None and getattr(args, dest, None) is None:
            continue
        if getattr(args, dest, None) != val:
            setattr(args, dest, val)
            restored.append(dest)

    # 旧形式チェックポイント（cli_options 未保存、private_mode のみ保存）への後方互換フォールバック
    if not visibility_explicit and "private" not in saved_cli_dict and "visibility" not in saved_cli_dict:
        if saved_source.get("private_mode") and not getattr(args, "private", False):
            args.private = True
            args.visibility = "private"
            restored.append("private_mode")

    return restored


def build_checkpoint_source_info(
    args: argparse.Namespace,
    *,
    use_zip: bool,
    zip_files: List[str],
    title_prefix: Optional[str],
    notion_page_id: Optional[str],
    conf_parent_id: Optional[str],
    conf_space: Optional[str],
    private_mode: bool,
) -> Dict[str, Any]:
    """チェックポイントに保存する source_info（全再開可能 CLI オプションを含む）を構築する。"""
    cli_options: Dict[str, Any] = {}
    for dest in _RESUMABLE_CLI_OPTIONS:
        if hasattr(args, dest):
            cli_options[dest] = getattr(args, dest)

    # 解決済みの識別子・プレフィックスも反映しておく
    cli_options["title_prefix"] = title_prefix
    cli_options["notion_page_id"] = notion_page_id
    cli_options["confluence_parent_id"] = conf_parent_id

    return {
        "use_zip": use_zip,
        "zip_paths": zip_files,
        "zip_dir": args.zip_dir,
        "title_prefix": title_prefix,
        "notion_page_id": notion_page_id,
        "confluence_parent_id": conf_parent_id,
        "space_key": conf_space,
        "page_workers": args.page_workers,
        "private_mode": private_mode,
        "cli_options": cli_options,
    }


def validate_api_credentials(
    notion_token: Optional[str] = None,
    conf_url: Optional[str] = None,
    conf_user: Optional[str] = None,
    conf_token: Optional[str] = None,
    conf_space: Optional[str] = None,
    allow_v2_only: bool = False,
) -> None:
    """移行開始前に Notion / Confluence API キーの有効性を検証し、無効時はエラー終了する。"""
    if notion_token:
        import requests
        from src.network_retry import execute_with_dns_recovery
        try:
            res = execute_with_dns_recovery(
                lambda: requests.get(
                    "https://api.notion.com/v1/users/me",
                    headers={
                        "Authorization": f"Bearer {notion_token}",
                        "Notion-Version": "2022-06-28",
                    },
                    timeout=15,
                ),
                action_desc="Notion API token check (/v1/users/me)",
                sleep_fn=time.sleep,
                monotonic_fn=time.monotonic,
            )
            if res.status_code in (401, 403):
                # Personal Access Token / ユーザートークン等でユーザー情報取得が 401/403 の場合は /v1/search でトークン有効性を確認
                res_search = execute_with_dns_recovery(
                    lambda: requests.post(
                        "https://api.notion.com/v1/search",
                        headers={
                            "Authorization": f"Bearer {notion_token}",
                            "Notion-Version": "2022-06-28",
                            "Content-Type": "application/json",
                        },
                        json={"page_size": 1},
                        timeout=15,
                    ),
                    action_desc="Notion API token check (/v1/search)",
                    sleep_fn=time.sleep,
                    monotonic_fn=time.monotonic,
                )
                if not res_search.ok:
                    print(
                        f"❌ エラー: NOTION_TOKEN が無効または権限不足です "
                        f"(HTTP {res_search.status_code}: {res_search.text[:200]})。"
                    )
                    sys.exit(1)
            elif not res.ok:
                print(
                    f"❌ エラー: NOTION_TOKEN が無効または権限不足です "
                    f"(HTTP {res.status_code}: {res.text[:200]})。"
                )
                sys.exit(1)
        except SystemExit:
            raise
        except Exception as e:
            print(f"❌ エラー: Notion API キーの有効性確認に失敗しました: {e}")
            sys.exit(1)

    if conf_url and conf_user and conf_token:
        import requests
        from src.importer import ConfluenceClient
        try:
            client = ConfluenceClient(conf_url, conf_user, conf_token)
            user_info = client.get_current_user()
            if user_info:
                if conf_space and not allow_v2_only and not client.get_space_id(conf_space):
                    print(
                        f"❌ エラー: Confluence スペース '{conf_space}' の Space ID を取得できませんでした "
                        "(スペースキーまたは閲覧権限を確認してください)。"
                    )
                    sys.exit(1)
            else:
                # スコープ付きAPIトークンで read:user:confluence が未付与の場合、スペースまたはコンテンツ参照で検証する
                verified = False
                if conf_space and client.get_space_id(conf_space):
                    verified = True
                if not verified:
                    res_c = requests.get(
                        f"{client.base_url}/rest/api/content",
                        params={"limit": 1},
                        auth=client.auth,
                        timeout=15,
                    )
                    if res_c.ok:
                        verified = True
                    else:
                        res_v2 = requests.get(
                            f"{client.base_url}/api/v2/spaces",
                            params={"limit": 1},
                            auth=client.auth,
                            timeout=15,
                        )
                        if res_v2.ok and res_c.status_code in (401, 403):
                            if allow_v2_only:
                                verified = True
                            else:
                                print(
                                    "❌ エラー: Confluence v2 API には接続できましたが、本ツールが必須で使用する "
                                    f"v1 REST API (/rest/api/content) が HTTP {res_c.status_code} で拒否されました。\n"
                                    "   スコープ付き API トークンをご利用の場合、Granular スコープに加えて "
                                    "Classic スコープ（read:confluence-content.all, write:confluence-content, "
                                    "read:confluence-space.summary, read:confluence-user 等）の付与が必要です。"
                                )
                                sys.exit(1)
                        else:
                            detail = res_v2.text[:200] if isinstance(getattr(res_v2, "text", None), str) else ""
                            print(
                                "❌ エラー: Confluence API キー (CONFLUENCE_USERNAME / CONFLUENCE_API_TOKEN) "
                                f"が無効または接続できません (v1 HTTP {res_c.status_code}, v2 HTTP {res_v2.status_code}: {detail})。"
                            )
                            sys.exit(1)
        except SystemExit:
            raise
        except Exception as e:
            print(f"❌ エラー: Confluence API キーの有効性確認に失敗しました: {e}")
            sys.exit(1)


def _resolve_enrich_api_cache_path(
    token: str,
    zip_files: Optional[List[str]] = None,
    explicit_step1_cache: Optional[str] = None,
    use_cache: bool = True,
) -> Optional[str]:
    """--enrich-via-api の中間 SQLite キャッシュファイルパスを返す。"""
    if not use_cache:
        return None
    base_dir = ""
    if explicit_step1_cache:
        base_dir = os.path.dirname(os.path.abspath(explicit_step1_cache))
    elif zip_files:
        first_dir = os.path.dirname(os.path.abspath(zip_files[0]))
        if first_dir and os.path.isdir(first_dir) and os.access(first_dir, os.W_OK):
            base_dir = first_dir
    if not base_dir:
        base_dir = "reports"
    tok_digest = hashlib.sha1((token or "").encode("utf-8")).hexdigest()[:10]
    return os.path.join(base_dir, f".notion_mig_enrich_api_cache_{tok_digest}.sqlite")


def _build_api_enricher(
    token: str,
    args: argparse.Namespace,
    *,
    zip_files: Optional[List[str]] = None,
    explicit_step1_cache: Optional[str] = None,
    use_cache: bool = True,
    refresh_cache: bool = False,
) -> NotionApiEnricher:
    """CLI オプションを反映した NotionApiEnricher インスタンスを構築する。"""
    enricher = NotionApiEnricher(token=token)
    api_cache_path = _resolve_enrich_api_cache_path(
        token,
        zip_files=zip_files,
        explicit_step1_cache=explicit_step1_cache,
        use_cache=use_cache,
    )
    if hasattr(enricher, "configure"):
        enricher.configure(
            rate_limit=getattr(args, "enrich_rate_limit", None),
            max_workers=getattr(args, "enrich_workers", None),
            skip_row_query=bool(getattr(args, "enrich_skip_row_query", False)),
            cache_path=api_cache_path,
            force_refresh_cache=bool(refresh_cache),
        )
    return enricher


def main():
    from src.registry import RegistryLock

    try:
        _main_cli()
    finally:
        RegistryLock.release_all_held()


def _main_cli():
    parser = argparse.ArgumentParser(description="Notion to Confluence Migration Tool")
    parser.add_argument(
        "--notion-page-id",
        type=str,
        default=None,
        help="Notionの移行対象ページID (未指定時は notion_sample_info.json または .env から検出)",
    )
    parser.add_argument(
        "--zip", "--html-zip",
        dest="zip_paths",
        nargs="+",
        default=None,
        help="Notion HTMLエクスポートのZIPファイルパス（複数指定可、ワイルドカード可）",
    )
    parser.add_argument(
        "--zip-dir",
        type=str,
        default=None,
        help="Notion HTMLエクスポートZIPファイルが格納されたディレクトリ（例: 100pages）",
    )
    parser.add_argument(
        "--title-prefix",
        type=str,
        default=None,
        help="移行先Confluenceページのタイトルに付与するプレフィックス (デフォルト: なし)",
    )
    parser.add_argument(
        "--new-tree",
        action="store_true",
        help="既存のツリーに依存せず、Confluenceスペース直下に完全に新しい親ツリーを作成して移行する",
    )
    parser.add_argument(
        "--confluence-space", "--space",
        dest="confluence_space",
        type=str,
        default=None,
        help="Confluence移行先のスペースキー (未指定時は .env の CONFLUENCE_SPACE_KEY)",
    )
    parser.add_argument(
        "--confluence-parent-id",
        type=str,
        default=None,
        help="Confluence移行先の親ページID (未指定時は .env の CONFLUENCE_PARENT_PAGE_ID またはスペース直下)",
    )
    parser.add_argument(
        "--confluence-api-url",
        type=str,
        default=None,
        help="API呼び出し専用のConfluenceベースURL (例: https://api.atlassian.com/ex/confluence/<cloudId>/wiki, 未指定時は環境変数 CONFLUENCE_API_URL または CONFLUENCE_URL)",
    )
    parser.add_argument(
        "--no-overwrite",
        action="store_true",
        help="Confluence上に同名ページが存在する場合に上書きせず、連番を付与して新規作成する",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Confluenceへの送信を行わず、抽出と変換のプレビューのみ実行する",
    )
    parser.add_argument(
        "--show-external-warnings",
        action="store_true",
        help="--dry-run 時に外部参照（ZIP未収録ページ/DBリンク）警告のページ別詳細を表示する（デフォルトは件数のみ）",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="移行後のテキストベース自動整合性検証をスキップする",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="移行処理（Step 2）を実行せず、チェックポイントに基づいてStep 3の整合性検証のみを実行する",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="中断された移行処理をチェックポイントから再開する (Task B.6)",
    )
    parser.add_argument(
        "--page-workers",
        type=int,
        default=8,
        help="子ページ並行作成時のワーカースレッド数 (Task B.2, デフォルト: 8)",
    )
    parser.add_argument(
        "--checkpoint",
        type=str,
        default="migration_checkpoint.json",
        help="チェックポイントファイルの保存/読込先パス (デフォルト: migration_checkpoint.json)",
    )
    parser.add_argument(
        "--generate-debug-report",
        action="store_true",
        help="機密情報をマスキングした開発者報告用診断レポート (debug_report.json / debug_report.md) を生成する (Task B.5)",
    )
    parser.add_argument(
        "--debug-report-dir",
        type=str,
        default=".",
        help="診断レポートの出力先ディレクトリ (デフォルト: .)",
    )
    parser.add_argument(
        "--enrich-via-api",
        action="store_true",
        help="Notion APIを併用してDBのプロパティ型スキーマとビュー属性をピンポイントで補完する (Task B.3)",
    )
    parser.add_argument(
        "--enrich-skip-row-query",
        action="store_true",
        help="--enrich-via-api 併用時: 各DBのレコード全件再取得 (/databases/{id}/query) をスキップし、HTML/CSVと/v1/usersの結合のみで補完してAPI呼び出しと実行時間を大幅に削減する",
    )
    parser.add_argument(
        "--enrich-workers",
        type=int,
        default=None,
        help="--enrich-via-api の並列ワーカー数 (未指定時は環境変数 NOTION_MIG_ENRICH_WORKERS またはデフォルト 4)",
    )
    parser.add_argument(
        "--enrich-rate-limit",
        type=float,
        default=None,
        help="--enrich-via-api の1秒あたりの最大APIリクエスト数 (未指定時は環境変数 NOTION_MIG_ENRICH_RATE_LIMIT またはデフォルト 3.0)",
    )
    parser.add_argument(
        "--dump-api-enrichment",
        type=str,
        nargs="?",
        const="reports/api_enrichment_dump.json",
        default=None,
        help="デバッグ用: --enrich-via-api で取得したDBプロパティ・View定義の詳細をJSONファイルにダンプする (デフォルト: reports/api_enrichment_dump.json)",
    )
    parser.add_argument(
        "--debug-create-db",
        type=str,
        default=None,
        help="デバッグ用: 指定したDB(タイトルまたはNotion ID)のCSV生成とConfluence DB作成APIのみを単発実行して詳細を表示する（チェックポイント非更新・フォールバックなし）",
    )
    parser.add_argument(
        "--debug-create-db-cleanup",
        action="store_true",
        help="--debug-create-db で作成したテスト用Confluence DBを確認後に自動削除する",
    )
    parser.add_argument(
        "--debug-create-db-bisect",
        action="store_true",
        help="--debug-create-db 併用時: レコード0件→ビュー最小化→レコード行の二分探索で失敗原因箇所を自動特定する（作成成功DBは都度自動削除）",
    )
    parser.add_argument(
        "--recover-db",
        type=str,
        default=None,
        help="特定のDB(タイトルまたはNotion ID)のみを再作成・リカバリする（チェックポイントから子ページを再利用し、対象DBのみ削除→再作成）",
    )
    parser.add_argument(
        "--export-worksheet",
        type=str,
        nargs="?",
        const="db_worksheet.csv",
        default=None,
        help="データベース属性・ビューの人間確認用チェックシート (CSV/JSON) を出力して終了する (Task B.4, デフォルト: db_worksheet.csv)",
    )
    parser.add_argument(
        "--import-worksheet",
        type=str,
        default=None,
        help="人間が確認・修正したDB属性・ビューチェックシート (CSV/JSON) を読み込んで移行に適用する (Task B.4)",
    )
    parser.add_argument(
        "--external-mapping", "--import-mapping",
        dest="external_mapping",
        type=str,
        nargs="+",
        default=None,
        help="先行移行の実行結果マッピングファイル (migration_result.json 等) のパス。未収録の外部DB/ページ参照を解決するために事前ロードします (複数指定可、カンマ区切り可)",
    )
    parser.add_argument(
        "--registry",
        type=str,
        default=None,
        help="双方向移行レジストリJSONのパス。既存ノード・未解決参照を読み込み、完了時に今回の結果と事後解決結果をマージ保存します (SPECIFICATION.md 7.2)",
    )
    parser.add_argument(
        "--link-registry",
        dest="link_registry",
        type=str,
        nargs="+",
        default=None,
        help="リンク・DBビュー名前解決専用の参照レジストリ/migration_result.json のパス (複数指定可)",
    )
    parser.add_argument(
        "--fallback-db-view-table",
        action="store_true",
        help="未移行・未解決の外部DBビューについて、プレースホルダーではなくHTML内のテーブルをConfluence標準テーブルとしてフォールバック展開する",
    )
    parser.add_argument(
        "--timezone", "--tz",
        type=str,
        default=None,
        dest="timezone",
        help="時刻表示に使用するタイムゾーン (例: Asia/Tokyo, JST, UTC)。未指定時はローカル実行環境から自動判定",
    )
    parser.add_argument(
        "--no-dashboard",
        action="store_true",
        help="Richインタラクティブ進捗ダッシュボードを無効化し、プレーンテキストログで出力する (Task B.10)",
    )
    parser.add_argument(
        "--job-index",
        type=int,
        default=None,
        help="自動分割実行時の現在ジョブ番号 (1始まり。ダッシュボード表示用)",
    )
    parser.add_argument(
        "--job-total",
        type=int,
        default=None,
        help="自動分割実行時の総ジョブ数 (ダッシュボード表示用)",
    )
    parser.add_argument(
        "--job-root-name",
        type=str,
        default="",
        help="ダッシュボードに表示する対象ルートツリー名 (未指定時は抽出ツリー名を使用)",
    )
    parser.add_argument(
        "--user-mapping",
        type=str,
        default=None,
        help="NotionユーザーとConfluenceアカウントIDの対応表 (CSV/JSON) のパス (Task B.11)",
    )
    parser.add_argument(
        "--export-user-mapping",
        type=str,
        nargs="?",
        const="user_mapping.csv",
        default=None,
        help="移行ツリー内のNotionユーザーを抽出し、Confluence APIによる自動候補検索付きのマッピングCSVを出力して終了する (Task B.11, デフォルト: user_mapping.csv)",
    )
    parser.add_argument(
        "--metadata-template",
        type=str,
        default="",
        help="ページ最上部に記載するNotion元情報（作成者、作成日時等）のテンプレート文字列またはファイルパス。デフォルトは非表示（標準テンプレートを使う場合は default を指定）。(変数: {author}, {created_time}, {last_edited_time}, {last_edited_by}, {title}, {url})",
    )
    parser.add_argument(
        "--show-all-pages",
        action="store_true",
        help="ページ数が多数の場合でもサマライズせず、全ページリスト・全階層ツリーを標準出力に展開表示する",
    )
    parser.add_argument(
        "--private",
        action="store_true",
        help="移行先ページの権限を実行者本人のみのプライベート設定（閲覧・編集制限）にする",
    )
    parser.add_argument(
        "--visibility",
        type=str,
        choices=["space", "private"],
        default=None,
        help="移行先ページの公開範囲 ('space' または 'private', デフォルト: 'space')",
    )
    parser.add_argument(
        "--repair-inpage-links",
        action="store_true",
        help="Notion API を呼び出して、エクスポート時にアンカー (#) が欠落した自ページリンクを正確に特定・修復する追加PASSを実行する",
    )
    parser.add_argument(
        "--repair-inpage-links-only",
        action="store_true",
        help="Step 2（ページ作成・更新）をスキップし、Step 1ツリー/キャッシュとレジストリまたはConfluenceタイトル検索からアンカー欠落ページ内リンクを再検出して事後修復のみを実行する（--subtree-id 対応）",
    )
    parser.add_argument(
        "--notion-token",
        type=str,
        default=os.environ.get("NOTION_TOKEN") or os.environ.get("NOTION_API_KEY") or "",
        help="ページ内リンク修復用の Notion インテグレーション・トークン (環境変数 NOTION_TOKEN または NOTION_API_KEY も利用可能)",
    )
    parser.add_argument(
        "--individual-db-child-threshold",
        type=int,
        default=0,
        help="本文ありレコード数がこの件数以下のDBのみ個別子ページ（従来pageLink方式）で作成する閾値 (デフォルト: 0=全DBで1ページ集約方式)",
    )
    parser.add_argument(
        "--max-db-create-cells",
        type=int,
        default=7500,
        help="Confluence Databases 新規作成時の総セル数 (行数×列数) 上限。超過分はWebUI追記用CSVとして添付・保存する (デフォルト: 7500, 0=無制限)",
    )
    parser.add_argument(
        "--db-triage",
        nargs="?",
        const="reports/db_triage.csv",
        default=None,
        help="--dry-run 時に全DBの規模・移行方式トリアージ一覧を表示し、CSV出力する (デフォルト出力先: reports/db_triage.csv)",
    )
    parser.add_argument(
        "--import-db-triage",
        type=str,
        default=None,
        help="編集済みDBトリアージCSVを読み込み、DB単位の移行方式 (aggregated / individual / static_table / csv_only / skip) を上書き適用する",
    )
    parser.add_argument(
        "--auto-static-table",
        action="store_true",
        help="小規模かつ他ページ・他DBから参照されていない独立DBを、ネイティブDBを作成せず固定HTMLテーブル(static_table)として自動移行する",
    )
    parser.add_argument(
        "--static-table-max-rows",
        type=int,
        default=DEFAULT_STATIC_TABLE_MAX_ROWS,
        help=f"--auto-static-table 適用時の最大レコード行数上限 (デフォルト: {DEFAULT_STATIC_TABLE_MAX_ROWS})",
    )
    parser.add_argument(
        "--static-table-max-cols",
        type=int,
        default=DEFAULT_STATIC_TABLE_MAX_COLS,
        help=f"--auto-static-table 適用時の最大カラム列数上限 (デフォルト: {DEFAULT_STATIC_TABLE_MAX_COLS})",
    )
    parser.add_argument(
        "--export-title-counts",
        type=str,
        default=None,
        help="--dry-run 時にページ・DBのタイトル出現回数JSONを出力する（project横断の重複ID付与ルール確定用）",
    )
    parser.add_argument(
        "--title-rules-file",
        type=str,
        default=None,
        help="project横断で確定した重複タイトルIDサフィックス適用ルールJSONのパス",
    )
    parser.add_argument(
        "--duplicate-title-threshold",
        type=int,
        default=DEFAULT_DUPLICATE_TITLE_THRESHOLD,
        help=f"同一タイトルがこの件数以上ある場合に最初から8桁Notion IDサフィックスを付与する閾値 (デフォルト: {DEFAULT_DUPLICATE_TITLE_THRESHOLD}, 0=無効)",
    )
    parser.add_argument(
        "--subtree-id",
        action="extend",
        nargs="+",
        type=str,
        default=None,
        help="ZIPモードでエクスポートZIP内の特定ノード（Notionページ/DB IDまたは一意なタイトル）をルートとしてサブツリーのみを抽出・移行します（複数指定可: スペース区切り・カンマ区切り・複数回指定に対応）",
    )
    parser.add_argument(
        "--exclude-child-subtrees", "--root-and-leaves",
        dest="exclude_child_subtrees",
        action="store_true",
        help="ルートノード本体と直下の末端ページ（子を持たずDBでもないページ）のみを移行し、配下の子サブツリーおよびDBを除外します（段階的分割移行の初回実行用）",
    )
    parser.add_argument(
        "--rollback-subtree",
        type=str,
        default=None,
        help="指定したサブツリー（Notion IDまたは一意なタイトル）の移行を取り消し、nonscopeトークンでConfluence上の作成済みページ/DBを削除して残存ページの参照を未展開ブロックへ戻します（--registry必須）",
    )
    parser.add_argument(
        "--only-unmigrated", "--skip-migrated",
        dest="only_unmigrated",
        action="store_true",
        help="--registry 等に既に登録されている移行済みノードをスキップし、未移行の残りノード／サブツリーのみを一括移行します",
    )
    parser.add_argument(
        "--skip-notion-ids-file",
        type=str,
        default=None,
        help="最終差分移行等でスキップする未変更 Notion ID 一覧ファイル (JSON配列または改行区切り) のパス",
    )
    parser.add_argument(
        "--api-backfill-dir",
        type=str,
        default=None,
        help="scripts/backfill_missing_db_rows.py が生成した api_backfill 共有キャッシュディレクトリ（API呼び出しゼロで仮ID・欠落本文をオーバーレイ）",
    )
    parser.add_argument(
        "--backfill-in-step2",
        action="store_true",
        help="Step 2 Pass 1 開始時に Notion API 補完 (api_backfill) をバックグラウンド並列実行し、完了済みDBから順に Pass 1 へ投入する（--api-backfill-dir と NOTION_TOKEN が必要）",
    )
    parser.add_argument(
        "--backfill-workers",
        type=int,
        default=4,
        help="--backfill-in-step2 時の並列ワーカー数（既定: 4）",
    )
    parser.add_argument(
        "--backfill-rate-limit",
        type=float,
        default=3.0,
        help="--backfill-in-step2 時の Notion API レート上限 req/s（既定: 3.0）",
    )
    parser.add_argument(
        "--backfill-max-full-scan-rows",
        type=int,
        default=1000,
        help="--backfill-in-step2 時の全件スキャン上限行数（既定: 1000）",
    )
    parser.add_argument(
        "--skip-attachments",
        action="store_true",
        help="軽量移行試験モード: 添付ファイル・画像・動画・音声・カバー画像・数式画像のアップロードを省略し、安全なプレースホルダで出力する（DBのCSV添付は維持、--hydrate-missing-attachments-via-api は自動無効化）",
    )
    parser.add_argument(
        "--hydrate-missing-attachments-via-api",
        action="store_true",
        help="添付ファイルなしZIPで不足している画像・添付バイナリを、移行対象ページのみ Notion API から補完取得する",
    )
    parser.add_argument(
        "--allow-external-download",
        action="store_true",
        help="カバー画像以外の外部URL（外部画像・PDF・添付ファイル等）もツール側からダウンロードしてConfluenceへ添付アップロードする（既定: 外部URLへアクセスせずURL参照・外部リンクとして移行）",
    )
    parser.add_argument(
        "--backward-resolve-scope",
        choices=["all", "current_run", "none"],
        default="all",
        help="移行末尾の未解決参照バックリンク自動解決の対象範囲 (all=全レジストリ対象[既定], current_run=今回移行ノード宛てのみ, none=スキップ)",
    )
    parser.add_argument(
        "--step1-cache",
        type=str,
        default=None,
        help="Step 1（ZIP解析結果）のキャッシュファイルパス。未指定時はZIPと同じディレクトリに自動保存して次回以降再利用します",
    )
    parser.add_argument(
        "--no-step1-cache",
        action="store_true",
        help="Step 1（ZIP解析結果）のキャッシュ読込・保存を無効化し、毎回ZIPから再解析します",
    )
    parser.add_argument(
        "--refresh-step1-cache",
        action="store_true",
        help="既存のStep 1キャッシュを無視してZIPを再解析し、キャッシュを上書き更新します",
    )
    parser.add_argument(
        "--aggregate-row-subpages",
        action="store_true",
        help="DBレコード（database_row）直下の小規模な子ページを親レコード/集約詳細ページの折りたたみに集約し、ページ数を削減します（配下にDB定義を含む子ページは独立ページとして維持）",
    )
    parser.add_argument(
        "--row-subpage-max-blocks",
        type=int,
        default=50,
        help="--aggregate-row-subpages 有効時に親へ集約する子ページサブツリーの最大ブロック数（デフォルト: 50）",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="詳細ログを出力する",
    )

    args = parser.parse_args()
    setup_logger(args.verbose)

    # 診断テレメトリとチェックポイント・シグナルマネージャーの初期化 (Task B.5, B.6, B.7)
    telemetry = SanitizedTelemetry()
    checkpoint = MigrationCheckpoint(checkpoint_path=args.checkpoint, save_interval_sec=2.0, max_pending_changes=50)

    if args.resume or args.verify_only:
        loaded = checkpoint.load()
        if not loaded:
            print(f"❌ エラー: チェックポイントファイル '{args.checkpoint}' が見つからないか読み込めません。")
            sys.exit(1)
        if args.verify_only:
            print(f"🔍 チェックポイントから整合性検証（Step 3）のみを実行します: {len(checkpoint.nodes)} 件のノードが記録済み (状態: {checkpoint.status})")
        else:
            print(f"🔄 チェックポイントから移行を再開します: {len(checkpoint.nodes)} 件のノードが記録済み (前回の状態: {checkpoint.status})")

        # 前回の実行パラメータ（全CLIオプション）をチェックポイントから自動復元
        saved_source = checkpoint.source_info or {}
        restored_opts = restore_cli_options_from_checkpoint(args, parser, saved_source)
        if args.verify_only:
            args.no_verify = False
        if restored_opts:
            if "verbose" in restored_opts and args.verbose:
                setup_logger(args.verbose)
            logging.info(f"[Resume] チェックポイントから前回のオプションを自動復元しました: {', '.join(restored_opts)}")
            print(f"   復元された前回オプション: {', '.join(restored_opts)}")
        if saved_source.get("skip_attachments") and not getattr(args, "skip_attachments", False):
            print("⚠️ 警告: このチェックポイントは --skip-attachments で作成されました。添付ファイルありで本移行する場合は別チェックポイントで実行してください。")
    elif args.recover_db and os.path.exists(args.checkpoint):
        if checkpoint.load():
            print(f"🛠️ チェックポイントを読み込みました (--recover-db): {len(checkpoint.nodes)} 件のノードが記録済み")

    # SIGINT/SIGTERM 安全中断ハンドラーの登録 (Task B.7)
    def _on_cancel_checkpoint():
        if not getattr(checkpoint, "write_failed", False):
            checkpoint.mark_interrupted()

    cancel_manager = CancellationManager(on_cancel_callback=_on_cancel_checkpoint)
    cancel_manager.install()

    # ZIPファイルの収集と厳格検証 (--zip / --zip-dir)
    zip_mode_requested = bool(args.zip_paths or args.zip_dir)
    zip_files = []
    if zip_mode_requested:
        try:
            if args.zip_paths:
                for p in args.zip_paths:
                    if os.path.exists(p):
                        zip_files.append(p)
                    else:
                        matched = sorted(glob.glob(p))
                        if matched:
                            zip_files.extend(matched)
                        else:
                            raise FileNotFoundError(f"指定されたZIPファイルが見つかりません: {p}")

            if args.zip_dir:
                if not os.path.exists(args.zip_dir):
                    raise FileNotFoundError(f"指定されたZIPディレクトリが見つかりません: {args.zip_dir}")
                if not os.path.isdir(args.zip_dir):
                    raise NotADirectoryError(f"指定された --zip-dir パスはディレクトリではありません: {args.zip_dir}")
                dir_zips = sorted(glob.glob(os.path.join(args.zip_dir, "*.zip")))
                if not dir_zips:
                    raise FileNotFoundError(f"指定されたディレクトリ内にZIPファイル (*.zip) が見つかりません: {args.zip_dir}")
                zip_files.extend(dir_zips)

            zip_files = sorted(list(dict.fromkeys(zip_files)))
            if not zip_files:
                raise FileNotFoundError("有効なZIPファイルが指定されていません。")

            for zp in zip_files:
                if not os.path.exists(zp):
                    raise FileNotFoundError(f"指定されたZIPファイルが見つかりません: {zp}")
                if not os.path.isfile(zp):
                    raise IsADirectoryError(f"指定されたZIPパスはファイルではありません: {zp}")
                with zipfile.ZipFile(zp, "r") as zf:
                    zf.namelist()
            zip_files = expand_bundle_zips(zip_files)
        except Exception as e:
            err_msg = f"指定されたZIPファイルを開けません: {e}"
            logging.error(err_msg, exc_info=args.verbose)
            print(f"❌ [ERROR] {err_msg}")
            sys.exit(1)

    use_zip = zip_mode_requested

    # 1. Notion設定の確認 (ZIP利用時はNOTION_TOKEN不要、ただし--enrich-via-api指定時は必要)
    is_rollback_mode = bool(getattr(args, "rollback_subtree", None))
    notion_token = os.getenv("NOTION_TOKEN")
    if not use_zip and not notion_token:
        print("エラー: NOTION_TOKEN が設定されていません。")
        sys.exit(1)
    if args.enrich_via_api and not is_rollback_mode and not notion_token:
        print("エラー: --enrich-via-api を使用するには NOTION_TOKEN が設定されている必要があります。")
        sys.exit(1)

    notion_page_id = args.notion_page_id
    if not use_zip and not notion_page_id:
        # notion_sample_info.json があればそこから取得
        if os.path.exists("notion_sample_info.json"):
            with open("notion_sample_info.json", "r", encoding="utf-8") as f:
                info = json.load(f)
                root_page_info = info.get("resources", {}).get("root_page", {})
                notion_page_id = root_page_info.get("id")
        if not notion_page_id:
            notion_page_id = os.getenv("NOTION_PARENT_PAGE_ID")

    if not use_zip and not notion_page_id:
        print("エラー: 移行対象のNotionページIDが見つかりません。--notion-page-id または --zip で指定してください。")
        sys.exit(1)

    # 2. Confluence設定の確認
    conf_url = os.getenv("CONFLUENCE_URL")
    conf_api_url = (args.confluence_api_url or os.getenv("CONFLUENCE_API_URL") or conf_url or "").strip() or None
    conf_url = (conf_url or conf_api_url or "").strip() or None
    non_scoped_user = (os.getenv("CONFLUENCE_USERNAME") or "").strip() or None
    non_scoped_token = (os.getenv("CONFLUENCE_API_TOKEN") or "").strip() or None
    scoped_user = (os.getenv("CONFLUENCE_SCOPED_USERNAME") or "").strip() or None
    scoped_token = (os.getenv("CONFLUENCE_SCOPED_API_TOKEN") or "").strip() or None

    db_put_url: Optional[str] = None
    db_put_user: Optional[str] = None
    db_put_token: Optional[str] = None
    if scoped_token:
        conf_user = scoped_user or non_scoped_user
        conf_token = scoped_token
        if non_scoped_user and non_scoped_token:
            db_put_url = conf_url
            db_put_user = non_scoped_user
            db_put_token = non_scoped_token
    else:
        conf_user = non_scoped_user
        conf_token = non_scoped_token
    conf_space = (getattr(args, "confluence_space", None) or "").strip() or os.getenv("CONFLUENCE_SPACE_KEY")

    # Confluence移行先の親ページIDの決定
    # 優先順位: 1. CLI引数 (--confluence-parent-id) -> 2. .env (CONFLUENCE_PARENT_PAGE_ID) ※--new-tree 指定時を除く
    conf_parent_id = args.confluence_parent_id
    if not conf_parent_id and not args.new_tree:
        env_parent = os.getenv("CONFLUENCE_PARENT_PAGE_ID")
        if env_parent and env_parent.strip():
            conf_parent_id = env_parent.strip()

    if not args.dry_run and (not conf_api_url or not conf_user or not conf_token or not conf_space):
        print("エラー: Confluence の設定 (.env) が不足しています。")
        sys.exit(1)

    if getattr(args, "rollback_subtree", None):
        if not use_zip:
            print("❌ エラー: --rollback-subtree は ZIP モード (--zip / --zip-dir) でのみ利用できます。")
            sys.exit(1)
        if not getattr(args, "registry", None):
            print("❌ エラー: --rollback-subtree には --registry <PATH> の指定が必要です。")
            sys.exit(1)
        if not args.dry_run and (not non_scoped_user or not non_scoped_token or not conf_url):
            print("❌ エラー: --rollback-subtree の削除実行には nonscope トークン (CONFLUENCE_USERNAME / CONFLUENCE_API_TOKEN) と CONFLUENCE_URL が必要です。")
            sys.exit(1)

    effective_repair_notion_token = (getattr(args, "notion_token", "") or notion_token or "").strip()
    if getattr(args, "repair_inpage_links_only", False) and not effective_repair_notion_token:
        print("❌ エラー: --repair-inpage-links-only には --notion-token または環境変数 NOTION_TOKEN の指定が必要です。")
        sys.exit(1)

    is_registry_write_mode = bool(
        getattr(args, "registry", None)
        and not args.dry_run
        and not args.verify_only
        and not getattr(args, "repair_inpage_links_only", False)
        and not getattr(args, "export_worksheet", False)
        and not getattr(args, "export_user_mapping", False)
        and not getattr(args, "debug_create_db", None)
        and not getattr(args, "debug_create_db_bisect", None)
    )
    if is_registry_write_mode:
        from src.registry import RegistryLock, RegistryLockError

        try:
            RegistryLock(args.registry).acquire()
        except RegistryLockError as rle:
            print(f"❌ エラー: {rle}")
            sys.exit(1)

    if getattr(args, "backfill_in_step2", False) and not args.dry_run:
        if not effective_repair_notion_token:
            print("⚠️ 警告: --backfill-in-step2 が指定されていますが NOTION_TOKEN が未設定のため、Step 2 バックグラウンド補完をスキップします。")
        if not (getattr(args, "api_backfill_dir", None) or "").strip():
            print("⚠️ 警告: --backfill-in-step2 が指定されていますが --api-backfill-dir が未設定のため、Step 2 バックグラウンド補完をスキップします。")

    need_notion_check = (not is_rollback_mode) and ((not use_zip) or bool(args.enrich_via_api) or bool((args.repair_inpage_links or getattr(args, "repair_inpage_links_only", False)) and effective_repair_notion_token))
    need_conf_check = not args.dry_run
    validate_api_credentials(
        notion_token=effective_repair_notion_token if need_notion_check else None,
        conf_url=conf_api_url if need_conf_check else None,
        conf_user=conf_user if need_conf_check else None,
        conf_token=conf_token if need_conf_check else None,
        conf_space=conf_space if need_conf_check else None,
        allow_v2_only=bool(args.verify_only),
    )

    # タイトルプレフィックスの決定 (明示指定時のみ付与)
    title_prefix = args.title_prefix

    # 公開範囲（プライベートモード）の決定
    private_mode = bool(args.private or args.visibility == "private")

    # タイムゾーンの解決（CLI引数指定 or ローカル環境自動判定）
    from src.timezone_util import resolve_timezone, get_local_timezone_name
    resolved_tz = resolve_timezone(args.timezone)
    tz_display = args.timezone if args.timezone else f"{get_local_timezone_name()} (ローカル実行環境から自動判定)"

    print("==================================================")
    print("🚀 Notion to Confluence Migration Start")
    start_time = datetime.now(resolved_tz)
    print(f"Start Timestamp      : {start_time.isoformat()}")
    print(f"Timezone             : {tz_display}")
    if use_zip:
        print(f"Source               : Notion HTML Export ZIP x {len(zip_files)} ({', '.join(os.path.basename(z) for z in zip_files[:2])}...)")
    else:
        print(f"Notion Target Page ID : {notion_page_id}")
    if title_prefix:
        print(f"Title Prefix         : '{title_prefix}'")
    if not args.dry_run:
        print(f"Confluence Space     : {conf_space}")
        print(f"Confluence Parent ID : {conf_parent_id or '(Space Root - New Tree)'}")
        print(f"Overwrite Mode       : {not args.no_overwrite}")
    else:
        print("Mode                 : DRY RUN (Preview only)")
    print("==================================================\n")

    # Step 1: Notionデータ抽出 (ZIP or REST API)
    step1_start = datetime.now(resolved_tz)
    subtree_parent_node = None
    workspace_users: Optional[List[Dict[str, Any]]] = None
    api_enriched_done = False
    api_enriched_from_cache = False
    cached_enrich_summary: Optional[Dict[str, Any]] = None
    use_cache = not getattr(args, "no_step1_cache", False)
    refresh_cache = bool(getattr(args, "refresh_step1_cache", False))
    explicit_cache = getattr(args, "step1_cache", None)
    early_skip_notion_ids: set = set()
    if args.enrich_via_api and not is_rollback_mode:
        if getattr(args, "skip_notion_ids_file", None) and os.path.exists(args.skip_notion_ids_file):
            try:
                from src.registry import normalize_notion_id as _norm_nid_early
                with open(args.skip_notion_ids_file, "r", encoding="utf-8") as _sf:
                    _raw_txt = _sf.read().strip()
                if _raw_txt:
                    try:
                        _parsed = json.loads(_raw_txt)
                        if isinstance(_parsed, dict):
                            _raw_ids = _parsed.get("skip_ids") or _parsed.get("unchanged_ids") or []
                        elif isinstance(_parsed, list):
                            _raw_ids = _parsed
                        else:
                            _raw_ids = []
                    except json.JSONDecodeError:
                        _raw_ids = [_ln.strip() for _ln in _raw_txt.splitlines() if _ln.strip()]
                    for _rid in _raw_ids:
                        _nk = _norm_nid_early(str(_rid))
                        if _nk:
                            early_skip_notion_ids.add(_nk)
            except Exception:
                pass
        if getattr(args, "only_unmigrated", False):
            try:
                from src.registry import load_external_registry_maps as _load_ext_early, normalize_notion_id as _norm_nid_early
                _early_reg_paths = []
                if getattr(args, "registry", None):
                    _early_reg_paths.append(args.registry)
                if getattr(args, "link_registry", None):
                    _early_reg_paths.extend(args.link_registry)
                if getattr(args, "external_mapping", None):
                    _ext_m = args.external_mapping
                    if isinstance(_ext_m, str):
                        _early_reg_paths.extend([p.strip() for p in _ext_m.split(",") if p.strip()])
                    elif isinstance(_ext_m, list):
                        _early_reg_paths.extend(_ext_m)
                if _early_reg_paths:
                    _loaded_early_map, _ = _load_ext_early(_early_reg_paths, default_space_key=conf_space or "")
                    for _ek, _ev in _loaded_early_map.items():
                        if isinstance(_ev, dict) and _ev.get("confluence_id"):
                            _nk = _norm_nid_early(_ek)
                            if _nk:
                                early_skip_notion_ids.add(_nk)
            except Exception:
                pass
    if use_zip:
        print(f"📥 [Step 1/3] Notion HTMLエクスポートZIP（{len(zip_files)}ファイル）から並行解析中... (開始: {step1_start.strftime('%H:%M:%S')})")
        try:
            subtree_queries = normalize_subtree_queries(getattr(args, "subtree_id", None))
            subtree_scope = normalize_subtree_scope(subtree_queries)
            exclude_child_subtrees_flag = bool(getattr(args, "exclude_child_subtrees", False))
            skip_row_query_flag = bool(getattr(args, "enrich_skip_row_query", False))
            raw_cache_path = (explicit_cache or default_step1_cache_path(zip_files, enriched=False)) if use_cache else None
            full_enriched_cache_path = (
                (explicit_cache or default_step1_cache_path(zip_files, enriched=True, subtree_scope=None, exclude_child_subtrees=False, skip_row_query=False))
                if use_cache
                else None
            )
            full_skiprow_enriched_cache_path = (
                (explicit_cache or default_step1_cache_path(zip_files, enriched=True, subtree_scope=None, exclude_child_subtrees=False, skip_row_query=True))
                if (use_cache and skip_row_query_flag)
                else None
            )
            unpruned_scoped_full_cache_path = (
                (explicit_cache or default_step1_cache_path(zip_files, enriched=True, subtree_scope=subtree_scope, exclude_child_subtrees=False, skip_row_query=False))
                if (use_cache and subtree_scope and exclude_child_subtrees_flag and skip_row_query_flag)
                else None
            )
            unpruned_scoped_enriched_cache_path = (
                (explicit_cache or default_step1_cache_path(zip_files, enriched=True, subtree_scope=subtree_scope, exclude_child_subtrees=False, skip_row_query=skip_row_query_flag))
                if (use_cache and subtree_scope and exclude_child_subtrees_flag)
                else None
            )
            scoped_full_cache_path = (
                (explicit_cache or default_step1_cache_path(zip_files, enriched=True, subtree_scope=subtree_scope, exclude_child_subtrees=exclude_child_subtrees_flag, skip_row_query=False))
                if (use_cache and skip_row_query_flag and (subtree_scope or exclude_child_subtrees_flag))
                else None
            )
            enriched_cache_path = (
                (explicit_cache or default_step1_cache_path(
                    zip_files,
                    enriched=True,
                    subtree_scope=subtree_scope,
                    exclude_child_subtrees=exclude_child_subtrees_flag,
                    skip_row_query=skip_row_query_flag,
                ))
                if use_cache
                else None
            )
            tree = None
            already_extracted_subtree = False
            already_pruned_child_subtrees = False
            backfill_dir_arg = (getattr(args, "api_backfill_dir", None) or "").strip()
            backfill_overlaid = False

            def _maybe_overlay_backfill(target_tree: Any) -> None:
                nonlocal backfill_overlaid
                if backfill_overlaid or target_tree is None:
                    return
                if not (backfill_dir_arg and os.path.isdir(backfill_dir_arg)):
                    return
                from src.api_backfill import overlay_backfill_onto_tree
                ov_stats = overlay_backfill_onto_tree(target_tree, backfill_dir_arg)
                backfill_overlaid = True
                if ov_stats["dbs_applied"] > 0 or ov_stats["rows_replaced_id"] > 0 or ov_stats.get("children_restored", 0) > 0:
                    print(
                        f"🩹 api_backfill オーバーレイ適用 ({backfill_dir_arg}): "
                        f"DB={ov_stats['dbs_applied']}件, 実UUID置換={ov_stats['rows_replaced_id']}行, "
                        f"本文補完={ov_stats['rows_hydrated_body']}行, "
                        f"子ノード復元={ov_stats.get('children_restored', 0)}件"
                    )

            def _apply_exclude_child_subtrees(target_tree: PageNode) -> None:
                target_roots = list(target_tree.children) if getattr(target_tree, "_is_virtual_container", False) else [target_tree]
                total_kept = 0
                total_pruned = 0
                for t_root in target_roots:
                    pruned_ids = set()
                    def _collect_pruned(n: PageNode) -> None:
                        nid = str(getattr(n, "id", "") or "").replace("-", "").lower()
                        if nid:
                            pruned_ids.add(nid)
                        for ch in (getattr(n, "children", None) or []):
                            _collect_pruned(ch)
                    kept_children: List[PageNode] = []
                    pruned_count = 0
                    for ch in (getattr(t_root, "children", None) or []):
                        is_leaf_page = (
                            getattr(ch, "node_type", "") == "page"
                            and not getattr(ch, "children", None)
                            and not subtree_contains_database(ch)
                        )
                        if is_leaf_page:
                            kept_children.append(ch)
                        else:
                            pruned_count += 1
                            _collect_pruned(ch)
                    t_root.children = kept_children
                    def _mark_pruned_blocks(blks: List[Dict[str, Any]]) -> None:
                        for b in blks or []:
                            bt = b.get("type", "")
                            if bt == "child_page":
                                bid = str(b.get("id") or "").replace("-", "").lower()
                                if bid in pruned_ids:
                                    b["_is_unresolved_external_page"] = True
                            elif bt == "child_database":
                                cands = [b.get("database_id"), b.get("id")] + [
                                    ds.get("id") for ds in (b.get("data_sources") or []) if isinstance(ds, dict)
                                ]
                                if any(str(c or "").replace("-", "").lower() in pruned_ids for c in cands if c):
                                    b["_is_unresolved_external_db"] = True
                            elif bt == "link_to_page":
                                lp = b.get("link_to_page") or {}
                                if str(lp.get("database_id") or "").replace("-", "").lower() in pruned_ids:
                                    b["_is_unresolved_external_db"] = True
                                elif str(lp.get("page_id") or "").replace("-", "").lower() in pruned_ids:
                                    b["_is_unresolved_external_page"] = True
                            data = b.get(bt)
                            if isinstance(data, dict) and isinstance(data.get("rich_text"), list):
                                for rt in data["rich_text"]:
                                    if not isinstance(rt, dict):
                                        continue
                                    pid = str(rt.get("page_id") or "").replace("-", "").lower()
                                    href = (rt.get("href") or ((rt.get("text") or {}).get("link") or {}).get("url") or "")
                                    if (pid and pid in pruned_ids) or any(
                                        u.replace("-", "").lower() in pruned_ids
                                        for u in re.findall(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", str(href))
                                    ):
                                        rt["_is_unresolved_external_page"] = True
                            if b.get("children_blocks"):
                                _mark_pruned_blocks(b["children_blocks"])
                    _mark_pruned_blocks(getattr(t_root, "blocks", []) or [])
                    for kept_ch in kept_children:
                        _mark_pruned_blocks(getattr(kept_ch, "blocks", []) or [])
                    total_kept += len(kept_children)
                    total_pruned += pruned_count
                print(
                    f"🌿 ルート＋末端ページ抽出 (--exclude-child-subtrees): "
                    f"直下の末端ページ {total_kept} 件を含め、子サブツリー/DB {total_pruned} 件を除外しました"
                )

            if args.enrich_via_api and not is_rollback_mode:
                if use_cache and not refresh_cache:
                    cache_candidates = []
                    for cp in (
                        full_enriched_cache_path,
                        full_skiprow_enriched_cache_path,
                        unpruned_scoped_full_cache_path,
                        unpruned_scoped_enriched_cache_path,
                        scoped_full_cache_path,
                        enriched_cache_path,
                    ):
                        if cp and cp not in cache_candidates:
                            cache_candidates.append(cp)
                    for cand_path in cache_candidates:
                        payload = load_step1_cache_payload(
                            cand_path,
                            zip_files,
                            expected_subtree_scope=subtree_scope,
                            expected_exclude_child_subtrees=exclude_child_subtrees_flag,
                            check_subtree_scope=True,
                            expected_skip_row_query=skip_row_query_flag,
                        )
                        if payload and payload.get("enriched"):
                            tree = payload["tree"]
                            cached_enrich_summary = payload.get("enrich_summary")
                            ws_u = payload.get("workspace_users")
                            if isinstance(ws_u, list):
                                workspace_users = ws_u
                            api_enriched_done = True
                            api_enriched_from_cache = True
                            if payload.get("subtree_scope") is not None:
                                already_extracted_subtree = True
                                if not getattr(tree, "_is_virtual_container", False):
                                    subtree_parent_node = getattr(tree, "_subtree_parent_node", None)
                            already_pruned_child_subtrees = bool(payload.get("exclude_child_subtrees", False))
                            print(f"⚡ Step 1 + API補完キャッシュから高速復元しました: {cand_path}")
                            break
                if tree is None:
                    if raw_cache_path and raw_cache_path != enriched_cache_path and not refresh_cache:
                        tree = load_step1_cache(raw_cache_path, zip_files)
                        if tree is not None:
                            print(f"⚡ Step 1 キャッシュから解析済みツリーを高速復元しました: {raw_cache_path}")
                    if tree is None:
                        extractor = MultiZipExtractor(zip_paths=zip_files)
                        tree = extractor.extract_tree()
                        if raw_cache_path and raw_cache_path != enriched_cache_path and save_step1_cache(raw_cache_path, zip_files, tree):
                            print(f"💾 Step 1 解析結果をキャッシュに保存しました: {raw_cache_path}")
                    if subtree_queries:
                        _maybe_overlay_backfill(tree)
                        tree, subtree_parent_node = extract_subtrees_container(tree, subtree_queries)
                        if subtree_parent_node is not None and not getattr(tree, "_is_virtual_container", False):
                            setattr(tree, "_subtree_parent_node", subtree_parent_node)
                        already_extracted_subtree = True
                        if getattr(tree, "_is_virtual_container", False):
                            roots_desc = ", ".join(f"[{c.title}] (ID: {c.id}, type: {c.node_type})" for c in tree.children)
                            print(f"🌿 複数サブツリー抽出 (--subtree-id={','.join(subtree_queries)}): {len(tree.children)}件 -> {roots_desc}")
                        else:
                            print(f"🌿 サブツリー抽出 (--subtree-id={subtree_queries[0]}): ルート=[{tree.title}] (ID: {tree.id}, type: {tree.node_type})")
                    if exclude_child_subtrees_flag:
                        _apply_exclude_child_subtrees(tree)
                        already_pruned_child_subtrees = True
                    skip_note = " (--enrich-skip-row-query)" if skip_row_query_flag else ""
                    if early_skip_notion_ids:
                        print(
                            f"⚡ [Task B.3] 差分/未移行スキップ最適化: {len(early_skip_notion_ids)} ノードを除外し、"
                            f"変更・追加ノードのみ Notion API から補完中{skip_note}..."
                        )
                    else:
                        print(f"⚡ [Task B.3] Notion APIからDBプロパティスキーマ・ビュー属性をピンポイント取得中{skip_note}...")
                    enricher = _build_api_enricher(
                        notion_token,
                        args,
                        zip_files=zip_files,
                        explicit_step1_cache=explicit_cache,
                        use_cache=use_cache,
                        refresh_cache=refresh_cache,
                    )
                    if args.dump_api_enrichment:
                        cached_enrich_summary = enricher.enrich_tree(
                            tree,
                            dump_path=args.dump_api_enrichment,
                            skip_notion_ids=(early_skip_notion_ids or None),
                        )
                    else:
                        cached_enrich_summary = enricher.enrich_tree(
                            tree,
                            skip_notion_ids=(early_skip_notion_ids or None),
                        )
                    ws_u = getattr(enricher, "workspace_users", None)
                    if isinstance(ws_u, list):
                        workspace_users = ws_u
                    api_enriched_done = True
                    if early_skip_notion_ids:
                        print("⏭️ 差分/未移行スキップ実行のため、Step 1 + API補完キャッシュの保存をスキップしました。")
                    elif enriched_cache_path and save_step1_cache(
                        enriched_cache_path,
                        zip_files,
                        tree,
                        enriched=True,
                        enrich_summary=cached_enrich_summary,
                        workspace_users=workspace_users,
                        subtree_scope=subtree_scope,
                        exclude_child_subtrees=exclude_child_subtrees_flag,
                        skip_row_query=skip_row_query_flag,
                    ):
                        print(f"💾 Step 1 + API補完結果をキャッシュに保存しました: {enriched_cache_path}")
            else:
                if raw_cache_path and not refresh_cache:
                    tree = load_step1_cache(raw_cache_path, zip_files)
                    if tree is not None:
                        print(f"⚡ Step 1 キャッシュから解析済みツリーを高速復元しました: {raw_cache_path}")
                if tree is None:
                    extractor = MultiZipExtractor(zip_paths=zip_files)
                    tree = extractor.extract_tree()
                    if raw_cache_path and save_step1_cache(raw_cache_path, zip_files, tree):
                        print(f"💾 Step 1 解析結果をキャッシュに保存しました: {raw_cache_path}")
            if subtree_queries and not already_extracted_subtree:
                _maybe_overlay_backfill(tree)
                tree, subtree_parent_node = extract_subtrees_container(tree, subtree_queries)
                if getattr(tree, "_is_virtual_container", False):
                    roots_desc = ", ".join(f"[{c.title}] (ID: {c.id}, type: {c.node_type})" for c in tree.children)
                    print(f"🌿 複数サブツリー抽出 (--subtree-id={','.join(subtree_queries)}): {len(tree.children)}件 -> {roots_desc}")
                else:
                    print(f"🌿 サブツリー抽出 (--subtree-id={subtree_queries[0]}): ルート=[{tree.title}] (ID: {tree.id}, type: {tree.node_type})")
            if exclude_child_subtrees_flag and not already_pruned_child_subtrees:
                _apply_exclude_child_subtrees(tree)
            _maybe_overlay_backfill(tree)
        except Exception as e:
            logging.error(f"HTMLエクスポート解析エラー: {e}", exc_info=args.verbose)
            print(f"❌ [ERROR] HTMLエクスポート解析エラー: {e}")
            sys.exit(1)
    else:
        print(f"📥 [Step 1/3] Notion APIからページ・ブロック・DBツリーを抽出中... (開始: {step1_start.strftime('%H:%M:%S')})")
        extractor = NotionExtractor(token=notion_token)
        try:
            tree = extractor.extract_tree(root_page_id=notion_page_id)
        except Exception as e:
            logging.error(f"Notionデータ抽出エラー: {e}", exc_info=args.verbose)
            sys.exit(1)

    # タイトルプレフィックスの再帰的適用
    if title_prefix:
        def _apply_prefix(node: PageNode):
            if not getattr(node, "_is_virtual_container", False):
                node.title = f"{title_prefix}{node.title}"
            for child in node.children:
                _apply_prefix(child)
        _apply_prefix(tree)

    step1_end = datetime.now(resolved_tz)
    step1_elapsed = (step1_end - step1_start).total_seconds()
    print(f"✓ Step 1 完了: 所要時間 {step1_elapsed:.2f} 秒\n")

    # Task B.3: Notion APIによるハイブリッド補完モード
    if args.enrich_via_api and not is_rollback_mode:
        if api_enriched_done:
            enrich_summary = cached_enrich_summary or {"databases_enriched": 0, "properties_mapped": 0}
            cache_note = " (キャッシュ利用)" if api_enriched_from_cache else ""
        else:
            skip_note = " (--enrich-skip-row-query)" if getattr(args, "enrich_skip_row_query", False) else ""
            print(f"⚡ [Task B.3] Notion APIからDBプロパティスキーマ・ビュー属性をピンポイント取得中{skip_note}...")
            enricher = _build_api_enricher(
                notion_token,
                args,
                zip_files=zip_files if use_zip else None,
                explicit_step1_cache=explicit_cache,
                use_cache=use_cache,
                refresh_cache=refresh_cache,
            )
            if args.dump_api_enrichment:
                enrich_summary = enricher.enrich_tree(tree, dump_path=args.dump_api_enrichment)
            else:
                enrich_summary = enricher.enrich_tree(tree)
            ws_u = getattr(enricher, "workspace_users", None)
            if isinstance(ws_u, list):
                workspace_users = ws_u
            cache_note = ""
        user_msg = ""
        if enrich_summary.get("users_fetched") or enrich_summary.get("users_enriched"):
            user_msg = f", {enrich_summary.get('users_fetched', 0)} 名のユーザーキャッシュ ({enrich_summary.get('users_enriched', 0)} 箇所補完)"
        print(f"✓ API補完完了{cache_note}: {enrich_summary['databases_enriched']} 件のデータベース, {enrich_summary['properties_mapped']} 件の正確なカラム型をマージしました{user_msg}")
        if args.dump_api_enrichment and not api_enriched_from_cache:
            print(f"📝 API補完詳細ダンプを出力しました: {args.dump_api_enrichment}")
        print()
    elif is_rollback_mode:
        if args.enrich_via_api:
            print("ℹ️ --rollback-subtree 指定時は Notion API 補完 (--enrich-via-api) をスキップします。\n")
    elif args.dump_api_enrichment:
        print("ℹ️ --dump-api-enrichment は --enrich-via-api 指定時のみ出力されます。")
    elif use_zip and notion_token and collect_external_synced_pages(tree)[0] > 0:
        _build_api_enricher(
            notion_token,
            args,
            zip_files=zip_files,
            explicit_step1_cache=explicit_cache,
            use_cache=use_cache,
            refresh_cache=refresh_cache,
        ).enrich_external_synced_blocks(tree)

    # Task B.4: 人間確認済みチェックシートの読込・適用
    if args.import_worksheet:
        print(f"📝 [Task B.4] 人間確認用チェックシート [{args.import_worksheet}] を読み込んで適用中...")
        ws_mgr = WorksheetManager()
        ws_data = ws_mgr.import_worksheet(args.import_worksheet)
        ws_stats = ws_mgr.apply_worksheet_to_tree(tree, ws_data)
        print(f"✓ チェックシート適用完了: {ws_stats['databases_updated']} 件のDB, {ws_stats['columns_updated']} カラム型, {ws_stats['views_updated']} ビューを承認設定に更新しました\n")

    # Task B.4: チェックシートのエクスポート要求時
    if args.export_worksheet:
        ws_mgr = WorksheetManager()
        ws_mgr.export_worksheet(tree, args.export_worksheet)
        print("==================================================")
        print(f"📋 [Task B.4] データベース属性・ビューの確認用チェックシートを出力しました:")
        print(f"   ファイルパス: {args.export_worksheet}")
        print("   確認・修正手順:")
        print(f"     1. {args.export_worksheet} をExcelまたはテキストエディタで開き、各カラムのデータ型およびビュー形式を確認・編集してください。")
        print(f"     2. 編集完了後、以下のコマンドでチェックシートを適用して移行を実行してください:")
        print(f"        python migrate.py --import-worksheet {args.export_worksheet} ...")
        print("==================================================")
        return

    # Task B.11: ユーザーマッピング定義のエクスポート要求時
    if args.export_user_mapping:
        conf_client = None
        if conf_url and conf_user and conf_token:
            from src.importer import ConfluenceClient
            conf_client = ConfluenceClient(conf_api_url or conf_url, conf_user, conf_token, web_url=conf_url)
        count = UserMappingManager.export_template(
            output_path=args.export_user_mapping,
            tree_node=tree,
            confluence_client=conf_client,
        )
        print("==================================================")
        print(f"👥 [Task B.11] ユーザーマッピング確認用CSVを出力しました ({count} 名検出):")
        print(f"   ファイルパス: {args.export_user_mapping}")
        print("   確認・編集手順:")
        print(f"     1. {args.export_user_mapping} を開き、Notionユーザーに対応する ConfluenceアカウントID を確認・編集してください。")
        print(f"     2. 編集完了後、以下のコマンドでマッピングを適用して移行を実行してください:")
        print(f"        python migrate.py --user-mapping {args.export_user_mapping} ...")
        print("==================================================")
        return

    # サブツリー移行取り消し (--rollback-subtree)
    if getattr(args, "rollback_subtree", None):
        from src.importer import ConfluenceClient
        from src.rollback import rollback_subtree_migration

        try:
            rb_target, rb_parent = find_subtree_with_parent(tree, args.rollback_subtree)
        except Exception as e:
            print(f"❌ [ERROR] ロールバック対象サブツリーの特定に失敗しました: {e}")
            sys.exit(1)

        delete_client = (
            None
            if args.dry_run
            else ConfluenceClient(conf_url, non_scoped_user, non_scoped_token, web_url=conf_url)
        )
        rb_res = rollback_subtree_migration(
            target_node=rb_target,
            registry_path=args.registry,
            delete_client=delete_client,
            space_key=conf_space or "",
            parent_node=rb_parent,
            dry_run=args.dry_run,
            checkpoint_path=getattr(args, "checkpoint", None),
        )
        mode_lbl = "DRY RUN" if args.dry_run else "完了"
        print(f"🧹 サブツリー移行取り消し ({mode_lbl}): [{rb_target.title}] (ID: {rb_target.id})")
        print(f"  • 削除対象ページ/DB : {len(rb_res['delete_targets'])} 件 (実行済: {rb_res['deleted_count']} 件)")
        for dt in rb_res["delete_targets"][:10]:
            print(f"     - [{'DB' if dt['is_database'] else 'Page'}] {dt['title']} (ID: {dt['confluence_id']})")
        if len(rb_res["delete_targets"]) > 10:
            print(f"     ... 他 {len(rb_res['delete_targets']) - 10} 件")
        print(f"  • 未展開ブロックへ戻した参照: {rb_res['reverted_refs_count']} 件 (対象残存ページ: {rb_res['revert_pages_count']} 件)")
        if rb_res["failed_deletes"]:
            print(f"  ⚠️ 削除失敗: {len(rb_res['failed_deletes'])} 件")
            for fd in rb_res["failed_deletes"]:
                print(f"     - {fd['title']} ({fd['confluence_id']}): {fd['reason']}")
            sys.exit(1)
        return

    # Task B.11: ユーザーマッピングの適用
    user_mapper = None
    if args.user_mapping:
        user_mapper = UserMappingManager(args.user_mapping)
        print(f"👥 ユーザーマッピング適用: {len(user_mapper.mappings)} 名の定義を読み込みました ({args.user_mapping})\n")

    # 同姓同名ユーザー検知
    homonym_warnings = UserMappingManager.detect_homonyms(
        tree,
        workspace_users=workspace_users,
        user_mapper=user_mapper,
    )

    # DBトリアージCSVの上書き読込
    db_mode_overrides: Dict[str, str] = {}
    db_consolidations: Dict[str, str] = {}
    db_max_cells_overrides: Dict[str, int] = {}
    if args.import_db_triage:
        try:
            db_mode_overrides = load_db_triage_overrides(args.import_db_triage)
            db_consolidations = load_db_triage_consolidations(args.import_db_triage)
            db_max_cells_overrides = load_db_triage_cell_limits(args.import_db_triage)
            msg = f"📋 DBトリアージ上書き定義を読み込みました: {len(db_mode_overrides)} 件"
            if db_consolidations:
                msg += f" (うち統合 consolidate: {len(db_consolidations)} 件)"
            if db_max_cells_overrides:
                msg += f" / DB別セル上限: {len(db_max_cells_overrides)} 件"
            print(f"{msg} ({args.import_db_triage})\n")
        except Exception as e:
            err_msg = f"DBトリアージCSVの読み込みに失敗しました: {e}"
            logging.error(err_msg)
            print(f"❌ [ERROR] {err_msg}")
            sys.exit(1)

    # --subtree-id 指定時かつ --confluence-parent-id / --new-tree 未指定の場合、ZIP上の親ノードから親ページIDを自動解決
    has_virtual_subtrees = getattr(tree, "_is_virtual_container", False)
    if (subtree_parent_node is not None or has_virtual_subtrees) and not conf_parent_id and not getattr(args, "new_tree", False):
        from src.registry import load_external_registry_maps, normalize_notion_id as _norm_nid
        reg_candidates: List[str] = []
        if getattr(args, "registry", None):
            reg_candidates.append(args.registry)
        if getattr(args, "link_registry", None):
            reg_candidates.extend(args.link_registry)
        if getattr(args, "external_mapping", None):
            ext_m = args.external_mapping
            if isinstance(ext_m, str):
                reg_candidates.extend([p.strip() for p in ext_m.split(",") if p.strip()])
            elif isinstance(ext_m, list):
                reg_candidates.extend(ext_m)
        ext_map: Dict[str, Any] = {}
        if reg_candidates:
            ext_map, _ = load_external_registry_maps(reg_candidates, default_space_key=conf_space or "")
        parent_lookup_client = None
        if not args.dry_run and conf_url and conf_user and conf_token and conf_space:
            from src.importer import ConfluenceClient
            parent_lookup_client = ConfluenceClient(conf_api_url or conf_url, conf_user, conf_token, web_url=conf_url)

        def _resolve_zip_parent_id(p_node: Any, label_prefix: str = "") -> Optional[str]:
            if p_node is None or getattr(p_node, "_is_virtual_container", False):
                return None
            if ext_map:
                p_nid = _norm_nid(getattr(p_node, "id", ""))
                p_entry = ext_map.get(p_nid) or ext_map.get(getattr(p_node, "id", ""))
                if p_entry and p_entry.get("confluence_id"):
                    resolved = str(p_entry["confluence_id"])
                    print(
                        f"🔗 {label_prefix}親ページ自動設定 (レジストリ一致): [{p_node.title}] "
                        f"(ID: {p_node.id}) -> Confluence 親ページ ID: {resolved}"
                    )
                    return resolved
            if parent_lookup_client is not None:
                try:
                    found_parent = parent_lookup_client.get_page_by_title(
                        conf_space,
                        p_node.title,
                        title_prefix=title_prefix,
                        cql_fallback=True,
                        use_cache=True,
                    )
                    if found_parent and found_parent.get("id"):
                        resolved = str(found_parent["id"])
                        print(
                            f"🔗 {label_prefix}親ページ自動設定 (Confluenceタイトル一致): [{p_node.title}] "
                            f"(ID: {p_node.id}) -> Confluence 親ページ ID: {resolved}"
                        )
                        return resolved
                except Exception as e:
                    logger.debug(f"Auto parent lookup by title failed for [{p_node.title}]: {e}")
            print(
                f"ℹ️ {label_prefix}ZIP上の親ノード: [{p_node.title}] (ID: {p_node.id}) "
                f"— レジストリ/Confluence上に未検出のためルート配置となります"
            )
            return None

        if has_virtual_subtrees:
            for sub_root in tree.children:
                sub_p = getattr(sub_root, "_subtree_parent_node", None)
                if sub_p is not None:
                    sub_root._resolved_parent_id = _resolve_zip_parent_id(sub_p, label_prefix=f"[{sub_root.title}] ")
        elif subtree_parent_node is not None:
            conf_parent_id = _resolve_zip_parent_id(subtree_parent_node)

    # テレメトリとチェックポイントにツリー情報を記録
    telemetry.record_tree(tree)
    if not args.verify_only and not args.debug_create_db and not args.recover_db:
        checkpoint.source_info = build_checkpoint_source_info(
            args,
            use_zip=use_zip,
            zip_files=zip_files,
            title_prefix=title_prefix,
            notion_page_id=notion_page_id,
            conf_parent_id=conf_parent_id,
            conf_space=conf_space,
            private_mode=private_mode,
        )
        checkpoint.space_key = conf_space or ""
        checkpoint.parent_id = conf_parent_id
        try:
            checkpoint.save()
        except CheckpointWriteError as e:
            logging.error(f"チェックポイントの初期保存に失敗したため即時停止します: {e}")
            print(f"❌ エラー: チェックポイントファイル '{args.checkpoint}' への書き込みに失敗しました: {e}")
            telemetry.record_error(e, context="Step 1 Checkpoint Save")
            if args.generate_debug_report:
                json_p = os.path.join(args.debug_report_dir, "debug_report.json")
                md_p = os.path.join(args.debug_report_dir, "debug_report.md")
                telemetry.save_reports(json_path=json_p, md_path=md_p)
            sys.exit(1)

    skip_notion_id_map: Dict[str, str] = {}
    skip_notion_ids_explicit: Set[str] = set()
    if getattr(args, "skip_notion_ids_file", None):
        from src.registry import load_external_registry_maps, normalize_notion_id as _norm_nid_skip
        skip_file_path = args.skip_notion_ids_file
        if not os.path.exists(skip_file_path):
            print(f"❌ エラー: --skip-notion-ids-file が見つかりません: {skip_file_path}")
            sys.exit(1)
        with open(skip_file_path, "r", encoding="utf-8") as sf:
            raw_txt = sf.read().strip()
        if raw_txt:
            try:
                parsed_skip = json.loads(raw_txt)
                if isinstance(parsed_skip, dict):
                    raw_ids = parsed_skip.get("skip_ids") or parsed_skip.get("unchanged_ids") or []
                elif isinstance(parsed_skip, list):
                    raw_ids = parsed_skip
                else:
                    raw_ids = []
            except json.JSONDecodeError:
                raw_ids = [ln.strip() for ln in raw_txt.splitlines() if ln.strip()]
            for rid in raw_ids:
                nk = _norm_nid_skip(str(rid))
                if nk:
                    skip_notion_ids_explicit.add(nk)
        reg_paths_for_skip: List[str] = []
        if getattr(args, "registry", None):
            reg_paths_for_skip.append(args.registry)
        if getattr(args, "link_registry", None):
            reg_paths_for_skip.extend(args.link_registry)
        if reg_paths_for_skip and skip_notion_ids_explicit:
            loaded_skip_map, _ = load_external_registry_maps(reg_paths_for_skip, default_space_key=conf_space or "")
            for nk in skip_notion_ids_explicit:
                v = loaded_skip_map.get(nk)
                if isinstance(v, dict) and v.get("confluence_id"):
                    skip_notion_id_map[nk] = str(v["confluence_id"])
        print(f"⏭️ 差分移行スキップ対象 (--skip-notion-ids-file): 未変更 {len(skip_notion_ids_explicit)} ノードをスキップします")

    if getattr(args, "only_unmigrated", False):
        from src.registry import load_external_registry_maps, normalize_notion_id as _norm_nid_skip
        skip_reg_paths: List[str] = []
        if getattr(args, "registry", None):
            skip_reg_paths.append(args.registry)
        if getattr(args, "link_registry", None):
            skip_reg_paths.extend(args.link_registry)
        if getattr(args, "external_mapping", None):
            ext_m = args.external_mapping
            if isinstance(ext_m, str):
                skip_reg_paths.extend([p.strip() for p in ext_m.split(",") if p.strip()])
            elif isinstance(ext_m, list):
                skip_reg_paths.extend(ext_m)
        if not skip_reg_paths:
            print("❌ エラー: --only-unmigrated には --registry（または --link-registry / --external-mapping）の指定が必要です。")
            sys.exit(1)
        loaded_skip_map, _ = load_external_registry_maps(skip_reg_paths, default_space_key=conf_space or "")
        for k, v in loaded_skip_map.items():
            if isinstance(v, dict) and v.get("confluence_id"):
                skip_notion_id_map[_norm_nid_skip(k)] = str(v["confluence_id"])
        print(f"⏭️ 未移行ノードのみ移行モード (--only-unmigrated): レジストリ上の既存 {len(skip_notion_id_map)} ノードをスキップします")

    if getattr(args, "skip_attachments", False):
        if getattr(args, "hydrate_missing_attachments_via_api", False):
            args.hydrate_missing_attachments_via_api = False
            print("ℹ️ --skip-attachments 指定のため --hydrate-missing-attachments-via-api を無効化しました。")
        print("⚡ 軽量移行試験モード (--skip-attachments): 添付/画像/カバー/数式画像のアップロードを省略します（DB CSV添付は維持）。")

    if getattr(args, "hydrate_missing_attachments_via_api", False) and not args.dry_run:
        ntok = (getattr(args, "notion_token", None) or os.getenv("NOTION_TOKEN", "") or "").strip()
        if ntok:
            from src.delta_planner import hydrate_missing_attachments_via_api
            eff_skip = set(skip_notion_ids_explicit)
            if getattr(args, "only_unmigrated", False):
                eff_skip.update(skip_notion_id_map.keys())
            h_stats = hydrate_missing_attachments_via_api(tree, ntok, skip_notion_ids=(eff_skip or None))
            if h_stats["checked_blocks"] > 0:
                print(
                    f"📎 Notion API 添付ファイル補完: 対象={h_stats['checked_blocks']}件, "
                    f"取得成功={h_stats['hydrated']}件, 失敗={h_stats['failed']}件"
                )

    print_tree_summary(
        tree,
        verbose=args.verbose,
        show_all=args.show_all_pages,
        individual_db_child_threshold=args.individual_db_child_threshold,
        db_mode_overrides=db_mode_overrides,
        aggregate_row_subpages=bool(getattr(args, "aggregate_row_subpages", False)),
        row_subpage_max_blocks=int(getattr(args, "row_subpage_max_blocks", 50) or 50),
        skip_notion_ids=(set(skip_notion_id_map.keys()) if (getattr(args, "only_unmigrated", False) or skip_notion_ids_explicit) else None),
    )

    if args.debug_create_db:
        dbg_out_dir = args.debug_report_dir if args.debug_report_dir != "." else "reports"
        rc = run_debug_create_db(
            tree=tree,
            target_query=args.debug_create_db,
            conf_url=conf_url,
            conf_user=conf_user,
            conf_token=conf_token,
            conf_space=conf_space,
            conf_parent_id=conf_parent_id,
            dry_run=args.dry_run,
            cleanup=args.debug_create_db_cleanup,
            individual_db_child_threshold=args.individual_db_child_threshold,
            db_mode_overrides=db_mode_overrides,
            output_dir=dbg_out_dir,
            title_prefix=title_prefix,
            bisect=args.debug_create_db_bisect,
            conf_api_url=conf_api_url,
        )
        if rc != 0:
            sys.exit(rc)
        return

    if args.recover_db:
        rc = run_recover_db(
            tree=tree,
            target_query=args.recover_db,
            checkpoint=checkpoint,
            telemetry=telemetry,
            conf_url=conf_url,
            conf_user=conf_user,
            conf_token=conf_token,
            conf_space=conf_space,
            conf_parent_id=conf_parent_id,
            dry_run=args.dry_run,
            title_prefix=title_prefix,
            individual_db_child_threshold=args.individual_db_child_threshold,
            db_mode_overrides=db_mode_overrides,
            timezone=resolved_tz,
            user_mapper=user_mapper,
            private_mode=private_mode,
            conf_api_url=conf_api_url,
        )
        if rc != 0:
            sys.exit(rc)
        return

    if args.dry_run:
        if db_consolidations:
            resolved_c, _ = apply_db_consolidations(tree, db_consolidations)
            if resolved_c:
                print(f"🔗 DB統合 (consolidate) をプレビュー適用しました: {len(resolved_c)} 件のコピーDBを統合先へ集約\n")
        if homonym_warnings:
            print_homonym_warnings(homonym_warnings)
        print_dry_run_summary(
            tree,
            telemetry,
            show_external_warnings=args.show_external_warnings,
        )
        if args.db_triage:
            triage_rows = collect_db_triage_rows(
                tree,
                individual_db_child_threshold=args.individual_db_child_threshold,
                mode_overrides=db_mode_overrides,
                auto_static_table=bool(getattr(args, "auto_static_table", False)),
                static_table_max_rows=int(getattr(args, "static_table_max_rows", DEFAULT_STATIC_TABLE_MAX_ROWS) or DEFAULT_STATIC_TABLE_MAX_ROWS),
                static_table_max_cols=int(getattr(args, "static_table_max_cols", DEFAULT_STATIC_TABLE_MAX_COLS) or DEFAULT_STATIC_TABLE_MAX_COLS),
            )
            print("\n" + format_db_triage_table(triage_rows))
            csv_out = export_db_triage_csv(triage_rows, args.db_triage)
            print(f"💾 DBトリアージCSVを出力しました: {csv_out}")
            print(f"   編集後に適用する場合: python migrate.py ... --import-db-triage {csv_out}")
        if getattr(args, "export_title_counts", None):
            tc_payload = collect_tree_title_counts(
                tree,
                title_prefix=title_prefix or "",
                individual_db_child_threshold=args.individual_db_child_threshold,
                db_mode_overrides=db_mode_overrides,
                db_consolidations=db_consolidations,
                aggregate_row_subpages=bool(getattr(args, "aggregate_row_subpages", False)),
                row_subpage_max_blocks=int(getattr(args, "row_subpage_max_blocks", 50) or 50),
            )
            if save_title_counts(args.export_title_counts, tc_payload):
                print(f"📊 タイトル出現集計JSONを出力しました: {args.export_title_counts} ({tc_payload.get('total_counted_nodes', 0)} 件)")
        print("💡 DRY RUN モードのため、Confluence への移行はスキップされました。")
        if args.generate_debug_report:
            json_p = os.path.join(args.debug_report_dir, "debug_report.json")
            md_p = os.path.join(args.debug_report_dir, "debug_report.md")
            telemetry.save_reports(json_path=json_p, md_path=md_p)
            print(f"📋 サニタイズド診断レポートを出力しました: {json_p}, {md_p}")
        return

    def _run_step3_verification(confluence_client, target_mapping):
        step3_start = datetime.now(resolved_tz)
        print(f"🔍 [Step 3/3] テキストベース移行整合性を自動検証中... (開始: {step3_start.strftime('%H:%M:%S')})")
        eff_db_overrides = dict(db_mode_overrides) if db_mode_overrides else {}
        if getattr(args, "auto_static_table", False):
            st_rows = int(getattr(args, "static_table_max_rows", DEFAULT_STATIC_TABLE_MAX_ROWS) or DEFAULT_STATIC_TABLE_MAX_ROWS)
            st_cols = int(getattr(args, "static_table_max_cols", DEFAULT_STATIC_TABLE_MAX_COLS) or DEFAULT_STATIC_TABLE_MAX_COLS)
            for st_nid in collect_static_table_candidate_ids(tree, max_rows=st_rows, max_cols=st_cols):
                eff_db_overrides.setdefault(st_nid, "static_table")
        verifier_kwargs: Dict[str, Any] = {
            "db_mode_overrides": eff_db_overrides or None,
            "individual_db_child_threshold": getattr(args, "individual_db_child_threshold", None),
        }
        if db_consolidations:
            verifier_kwargs["db_consolidations"] = db_consolidations
        if getattr(args, "aggregate_row_subpages", False):
            verifier_kwargs["aggregate_row_subpages"] = True
            verifier_kwargs["row_subpage_max_blocks"] = int(getattr(args, "row_subpage_max_blocks", 50) or 50)
        if (getattr(args, "only_unmigrated", False) or skip_notion_ids_explicit) and skip_notion_id_map:
            verifier_kwargs["skip_notion_ids"] = skip_notion_id_map
        if getattr(args, "skip_attachments", False):
            verifier_kwargs["skip_attachments"] = True
        verifier = MigrationVerifier(
            confluence_client,
            **verifier_kwargs,
        )
        page_id_map = {nid: item["confluence_id"] for nid, item in target_mapping.items() if item.get("confluence_id")}
        results = verifier.verify_tree(tree, page_id_map, conf_parent_id)
        step3_end = datetime.now(resolved_tz)
        elapsed = (step3_end - step3_start).total_seconds()
        print(f"✓ Step 3 完了: 所要時間 {elapsed:.2f} 秒\n")
        print_verification_results(results, verbose=args.verbose, show_all=args.show_all_pages)
        return results, elapsed

    if args.verify_only:
        from src.importer import ConfluenceClient
        verify_client = ConfluenceClient(conf_api_url or conf_url, conf_user, conf_token, web_url=conf_url)
        mapping = checkpoint.get_migration_map()
        if not mapping:
            print("⚠️ 警告: チェックポイントに検証対象の移行済みノードが記録されていません。")
        verify_results, step3_elapsed = _run_step3_verification(verify_client, mapping)
        end_time = datetime.now(resolved_tz)
        total_elapsed = (end_time - start_time).total_seconds()
        telemetry.record_timing("step1_extract_seconds", step1_elapsed)
        telemetry.record_timing("step3_verify_seconds", step3_elapsed)
        telemetry.record_timing("total_seconds", total_elapsed)
        _report_roots = (
            [(str(c.title or ""), str(c.id or ""), str(c.node_type or "page")) for c in (getattr(tree, "children", None) or [])]
            if getattr(tree, "_is_virtual_container", False)
            else [(str(getattr(tree, "title", "") or ""), str(getattr(tree, "id", "") or ""), str(getattr(tree, "node_type", "") or "page"))]
        )
        issues_report_path = write_failures_and_warnings_report(
            finished_at=end_time,
            telemetry_errors=getattr(telemetry, "errors", None),
            telemetry_warnings=getattr(telemetry, "warnings", None),
            verify_results=verify_results,
            mapping=mapping,
            total_elapsed=total_elapsed,
            step1_elapsed=step1_elapsed,
            step3_elapsed=step3_elapsed,
            output_dir=args.debug_report_dir,
            confluence_base_url=conf_url,
            space_key=conf_space,
            migrated_roots=_report_roots,
            subtree_ids=normalize_subtree_queries(getattr(args, "subtree_id", None)) or None,
            exclude_child_subtrees=bool(getattr(args, "exclude_child_subtrees", False)),
            only_unmigrated=bool(getattr(args, "only_unmigrated", False)),
            cli_options=_sanitize_cli_args_for_report(sys.argv[1:]),
        )
        print(f"📝 失敗・警告レポートを出力しました: {issues_report_path}")
        if args.generate_debug_report:
            json_p = os.path.join(args.debug_report_dir, "debug_report.json")
            md_p = os.path.join(args.debug_report_dir, "debug_report.md")
            telemetry.save_reports(json_path=json_p, md_path=md_p)
            print(f"📋 サニタイズド診断レポートを出力しました: {json_p}, {md_p}")
        print(f"🎉 検証のみモード完了 (抽出: {step1_elapsed:.2f}s | 検証: {step3_elapsed:.2f}s | 合計: {total_elapsed:.2f}s)")
        return

    if getattr(args, "repair_inpage_links_only", False):
        from src.inpage_link_repairer import InPageLinkRepairer

        repair_start = datetime.now(resolved_tz)
        print(f"🔧 [Repair-Only] Step 2をスキップし、ページ内リンクの事後修復を実行中... (開始: {repair_start.strftime('%H:%M:%S')})")
        meta_tpl = args.metadata_template
        if meta_tpl == "default":
            from src.converter import DEFAULT_METADATA_TEMPLATE
            meta_tpl = DEFAULT_METADATA_TEMPLATE
        elif not meta_tpl or meta_tpl.lower() in ("none", "false", "off", "0", ""):
            meta_tpl = ""

        repair_importer = ConfluenceImporter(
            url=conf_url,
            username=conf_user,
            token=conf_token,
            space_key=conf_space,
            checkpoint=None,
            cancel_manager=cancel_manager,
            telemetry=telemetry,
            timezone=resolved_tz,
            user_mapper=user_mapper,
            metadata_template=meta_tpl,
            private_mode=private_mode,
            title_prefix=title_prefix,
            external_mapping=args.external_mapping,
            individual_db_child_threshold=args.individual_db_child_threshold,
            db_mode_overrides=db_mode_overrides,
            api_url=conf_api_url,
            **({"registry_path": args.registry} if getattr(args, "registry", None) else {}),
            **({"link_registry_paths": args.link_registry} if getattr(args, "link_registry", None) else {}),
        )
        combined_map: Dict[str, Dict[str, Any]] = {}
        for k, v in (getattr(repair_importer, "external_migration_map", None) or {}).items():
            combined_map[k] = dict(v)
        if checkpoint:
            for k, v in (checkpoint.get_migration_map() or {}).items():
                if k not in combined_map:
                    combined_map[k] = dict(v)
        repair_importer.migration_map = dict(combined_map)
        repair_importer.converter.migration_map = dict(combined_map)

        def _scan_repair_candidates(node: PageNode):
            if not getattr(node, "_is_virtual_container", False):
                ntype = getattr(node, "node_type", "page")
                if ntype not in ("database", "archived"):
                    nid_norm = node.id.replace("-", "").lower()
                    has_row_mapping = bool(
                        combined_map.get(node.id)
                        or combined_map.get(nid_norm)
                        or repair_importer._lookup_external_entry([node.id])
                    )
                    if ntype != "database_row" or has_row_mapping:
                        repair_importer.converter.generate_page_content(node)
            for ch in (getattr(node, "children", None) or []):
                _scan_repair_candidates(ch)

        _scan_repair_candidates(tree)
        candidates = getattr(repair_importer.converter, "inpage_repair_candidates", []) or []
        for cand in candidates:
            p_id = str(cand.get("page_id") or "")
            p_norm = p_id.replace("-", "").lower()
            entry = (
                combined_map.get(p_id)
                or combined_map.get(p_norm)
                or repair_importer._lookup_external_entry([p_id])
            )
            if entry and entry.get("confluence_id"):
                if repair_importer._is_aggregated_registry_entry(entry):
                    cand.pop("confluence_page_id", None)
                    cand["is_aggregated_target"] = True
                    cand["status"] = "skipped_aggregated_target"
                else:
                    cand["confluence_page_id"] = str(entry["confluence_id"])
                    if not cand.get("page_title") and entry.get("title"):
                        cand["page_title"] = entry["title"]
            elif not cand.get("confluence_page_id") and not cand.get("is_aggregated_target") and cand.get("page_title"):
                found_page = repair_importer.client.get_page_by_title(
                    space_key=conf_space,
                    title=str(cand["page_title"]),
                    title_prefix=title_prefix or "",
                    use_cache=True,
                )
                if found_page and found_page.get("id"):
                    cid = str(found_page["id"])
                    cand["confluence_page_id"] = cid
                    cand["page_title"] = found_page.get("title") or cand["page_title"]
                    repair_importer.migration_map[p_id] = {
                        "confluence_id": cid,
                        "title": cand["page_title"],
                        "node_type": "page",
                    }
                    repair_importer.converter.migration_map[p_id] = repair_importer.migration_map[p_id]

        if not candidates:
            print("💡 修復対象のアンカー欠落ページ内リンクは見つかりませんでした。")
            return

        repair_importer.save_inpage_repair_candidates()
        repairer = InPageLinkRepairer(
            confluence_client=repair_importer.client,
            notion_token=args.notion_token,
            space_key=conf_space or repair_importer.space_key or "",
        )
        repair_summary = repairer.repair_pages(root_node=tree, converter=repair_importer.converter)
        end_time = datetime.now(resolved_tz)
        total_elapsed = (end_time - start_time).total_seconds()
        print(
            f"🎉 事後修復のみモード完了 (修復: {repair_summary.get('repaired_count', 0)} 件 / "
            f"失敗: {repair_summary.get('failed_count', 0)} 件 | 合計: {total_elapsed:.2f}s)"
        )
        return

    # Step 2: Confluenceへインポート
    step2_start = datetime.now(resolved_tz)
    print(f"📤 [Step 2/3] Confluenceへ階層ツリーを移行中... (開始: {step2_start.strftime('%H:%M:%S')})")
    eff_root_tree_name = (getattr(args, "job_root_name", "") or "").strip()
    if not eff_root_tree_name and tree is not None:
        if getattr(tree, "_is_virtual_container", False):
            child_titles = [
                str(getattr(c, "title", "") or getattr(c, "id", "")).strip()
                for c in (getattr(tree, "children", None) or [])
                if str(getattr(c, "title", "") or getattr(c, "id", "")).strip()
            ]
            eff_root_tree_name = ", ".join(child_titles[:3])
            if len(child_titles) > 3:
                eff_root_tree_name += f" 他{len(child_titles) - 3}件"
        else:
            eff_root_tree_name = str(getattr(tree, "title", "") or "").strip()
    dashboard = MigrationDashboard(
        enabled=not args.no_dashboard,
        page_workers=args.page_workers,
        space_key=conf_space or "",
        title_prefix=title_prefix or "",
        job_index=getattr(args, "job_index", None),
        job_total=getattr(args, "job_total", None),
        root_tree_name=eff_root_tree_name,
    )
    meta_tpl = args.metadata_template
    if meta_tpl == "default":
        from src.converter import DEFAULT_METADATA_TEMPLATE
        meta_tpl = DEFAULT_METADATA_TEMPLATE
    elif not meta_tpl or meta_tpl.lower() in ("none", "false", "off", "0", ""):
        meta_tpl = ""

    flagged_duplicate_titles = set()
    keep_unsuffixed_ids = set()
    rules_file_path = getattr(args, "title_rules_file", None)
    if rules_file_path:
        loaded_rules = load_title_rules(rules_file_path)
        flagged_duplicate_titles = extract_flagged_titles_for_space(loaded_rules, space_key=conf_space)
        keep_unsuffixed_ids = extract_keep_unsuffixed_ids_for_space(loaded_rules, space_key=conf_space)
        if flagged_duplicate_titles:
            print(
                f"🏷️ 重複タイトルID付与ルールを読み込みました: {len(flagged_duplicate_titles)} 種類 "
                f"(最上位サフィックス無し保持: {len(keep_unsuffixed_ids)} 件 / {rules_file_path})"
            )
    dup_threshold_val = int(getattr(args, "duplicate_title_threshold", DEFAULT_DUPLICATE_TITLE_THRESHOLD))
    if dup_threshold_val < 0:
        dup_threshold_val = 0

    importer = ConfluenceImporter(
        url=conf_url,
        username=conf_user,
        token=conf_token,
        space_key=conf_space,
        checkpoint=checkpoint,
        cancel_manager=cancel_manager,
        telemetry=telemetry,
        page_workers=args.page_workers,
        timezone=resolved_tz,
        dashboard=dashboard,
        user_mapper=user_mapper,
        metadata_template=meta_tpl,
        private_mode=private_mode,
        prune_blocks_on_pass2=(args.no_verify and not args.repair_inpage_links),
        title_prefix=title_prefix,
        external_mapping=args.external_mapping,
        individual_db_child_threshold=args.individual_db_child_threshold,
        max_db_create_cells=getattr(args, "max_db_create_cells", 7500),
        db_mode_overrides=db_mode_overrides,
        **({"db_max_cells_overrides": db_max_cells_overrides} if db_max_cells_overrides else {}),
        verify_resume_remote=not (args.resume and args.no_verify),
        api_url=conf_api_url,
        **({"db_consolidations": db_consolidations} if db_consolidations else {}),
        **(
            {
                "aggregate_row_subpages": True,
                "row_subpage_max_blocks": int(getattr(args, "row_subpage_max_blocks", 50) or 50),
            }
            if getattr(args, "aggregate_row_subpages", False)
            else {}
        ),
        **({"registry_path": args.registry} if getattr(args, "registry", None) else {}),
        **({"link_registry_paths": args.link_registry} if getattr(args, "link_registry", None) else {}),
        **({"fallback_db_view_table": True} if getattr(args, "fallback_db_view_table", False) else {}),
        **({"only_unmigrated": True} if getattr(args, "only_unmigrated", False) else {}),
        **({"skip_attachments": True} if getattr(args, "skip_attachments", False) else {}),
        **(
            {"notion_token": effective_repair_notion_token}
            if (
                effective_repair_notion_token
                and (not getattr(args, "skip_attachments", False) or getattr(args, "backfill_in_step2", False))
            )
            else {}
        ),
        **(
            {
                "api_backfill_dir": args.api_backfill_dir,
                "backfill_in_step2": True,
                "backfill_workers": max(1, int(getattr(args, "backfill_workers", 4) or 4)),
                "backfill_rate_limit": float(getattr(args, "backfill_rate_limit", 3.0) or 3.0),
                "backfill_max_full_scan_rows": max(
                    0,
                    int(args.backfill_max_full_scan_rows if getattr(args, "backfill_max_full_scan_rows", None) is not None else 1000),
                ),
            }
            if getattr(args, "backfill_in_step2", False)
            else {}
        ),
        **({"skip_notion_ids": skip_notion_ids_explicit} if skip_notion_ids_explicit else {}),
        **({"duplicate_title_threshold": dup_threshold_val} if dup_threshold_val != DEFAULT_DUPLICATE_TITLE_THRESHOLD else {}),
        **({"flagged_duplicate_titles": flagged_duplicate_titles} if flagged_duplicate_titles else {}),
        **({"keep_unsuffixed_ids": keep_unsuffixed_ids} if keep_unsuffixed_ids else {}),
        **(
            {
                "auto_static_table": True,
                "static_table_max_rows": int(getattr(args, "static_table_max_rows", DEFAULT_STATIC_TABLE_MAX_ROWS) or DEFAULT_STATIC_TABLE_MAX_ROWS),
                "static_table_max_cols": int(getattr(args, "static_table_max_cols", DEFAULT_STATIC_TABLE_MAX_COLS) or DEFAULT_STATIC_TABLE_MAX_COLS),
            }
            if getattr(args, "auto_static_table", False)
            else {}
        ),
        **({"db_put_url": db_put_url, "db_put_user": db_put_user, "db_put_token": db_put_token} if (db_put_user and db_put_token) else {}),
        **({"allow_external_download": True} if getattr(args, "allow_external_download", False) else {}),
        **({"backward_resolve_scope": args.backward_resolve_scope} if getattr(args, "backward_resolve_scope", "all") != "all" else {}),
    )

    def _safe_mark_interrupted():
        if getattr(checkpoint, "write_failed", False):
            return
        try:
            checkpoint.mark_interrupted()
        except CheckpointWriteError as ce:
            logging.error(f"中断時のチェックポイント保存に失敗しました: {ce}")

    setup_logger(args.verbose, dashboard_mode=dashboard.enabled)
    import_aborted_or_failed = False
    post_import_flush_error: Optional[CheckpointWriteError] = None
    try:
        mapping = importer.import_tree(
            root_node=tree,
            parent_id=conf_parent_id,
            overwrite=not args.no_overwrite,
        )
    except MigrationCancelledException:
        import_aborted_or_failed = True
        if cancel_manager.is_error_halt:
            logging.error(f"Migration aborted due to fatal error: {cancel_manager.halt_reason}")
            _safe_mark_interrupted()
            telemetry.record_error(Exception(cancel_manager.halt_reason or "Error halt"), context="Step 2 Import Tree")
            if getattr(args, "debug_report_dir", None):
                try:
                    os.makedirs(args.debug_report_dir, exist_ok=True)
                    halt_msg = str(cancel_manager.halt_reason or "Error halt")
                    with open(os.path.join(args.debug_report_dir, "fatal_error.json"), "w", encoding="utf-8") as ff:
                        json.dump(
                            {"error": halt_msg, "is_dns_error": ("getaddrinfo" in halt_msg.lower() or "nameresolutionerror" in halt_msg.lower() or "gaierror" in halt_msg.lower())},
                            ff,
                            ensure_ascii=False,
                        )
                except Exception:
                    pass
            if args.generate_debug_report:
                json_p = os.path.join(args.debug_report_dir, "debug_report.json")
                md_p = os.path.join(args.debug_report_dir, "debug_report.md")
                telemetry.save_reports(json_path=json_p, md_path=md_p)
                print(f"🚨 開発者報告用のサニタイズド診断レポートを出力しました: {json_p}, {md_p}")
            sys.exit(1)
        else:
            print("\n" + "=" * 50)
            print("⏸️ 移行処理を安全に中断しました。")
            if not getattr(checkpoint, "write_failed", False):
                try:
                    checkpoint.mark_interrupted()
                    print(f"現在の進捗状況はチェックポイント '{args.checkpoint}' に保存されています。")
                    print("次回再開するには、以下のコマンドを実行してください:")
                    print(f"  python migrate.py --resume" + (f" --checkpoint {args.checkpoint}" if args.checkpoint != "migration_checkpoint.json" else ""))
                except CheckpointWriteError as ce:
                    logging.error(f"中断時のチェックポイント保存に失敗しました: {ce}")
                    print(f"❌ エラー: 中断時のチェックポイント保存に失敗しました: {ce}")
                    print("=" * 50)
                    sys.exit(1)
            print("=" * 50)
            if args.generate_debug_report:
                json_p = os.path.join(args.debug_report_dir, "debug_report.json")
                md_p = os.path.join(args.debug_report_dir, "debug_report.md")
                telemetry.save_reports(json_path=json_p, md_path=md_p)
                print(f"📋 サニタイズド診断レポートを出力しました: {json_p}, {md_p}")
            sys.exit(0)
    except Exception as e:
        import_aborted_or_failed = True
        logging.error(f"Confluence移行エラー: {e}", exc_info=args.verbose)
        _safe_mark_interrupted()
        telemetry.record_error(e, context="Step 2 Import Tree")
        if getattr(args, "debug_report_dir", None):
            try:
                os.makedirs(args.debug_report_dir, exist_ok=True)
                with open(os.path.join(args.debug_report_dir, "fatal_error.json"), "w", encoding="utf-8") as ff:
                    json.dump(
                        {"error": str(e), "is_dns_error": is_dns_resolution_error(e)},
                        ff,
                        ensure_ascii=False,
                    )
            except Exception:
                pass
        if args.generate_debug_report:
            json_p = os.path.join(args.debug_report_dir, "debug_report.json")
            md_p = os.path.join(args.debug_report_dir, "debug_report.md")
            telemetry.save_reports(json_path=json_p, md_path=md_p)
            print(f"🚨 開発者報告用のサニタイズド診断レポートを出力しました: {json_p}, {md_p}")
        sys.exit(1)
    finally:
        try:
            if import_aborted_or_failed:
                if not getattr(checkpoint, "write_failed", False):
                    try:
                        checkpoint.flush()
                    except CheckpointWriteError as ce:
                        logging.error(f"終了処理中のチェックポイントフラッシュに失敗しました: {ce}")
            else:
                try:
                    checkpoint.flush()
                except CheckpointWriteError as ce:
                    post_import_flush_error = ce
        finally:
            setup_logger(args.verbose, dashboard_mode=False)

    if post_import_flush_error is not None:
        logging.error(f"Step 2 完了後のチェックポイントフラッシュに失敗したため即時停止します: {post_import_flush_error}")
        telemetry.record_error(post_import_flush_error, context="Step 2 Checkpoint Flush")
        if args.generate_debug_report:
            json_p = os.path.join(args.debug_report_dir, "debug_report.json")
            md_p = os.path.join(args.debug_report_dir, "debug_report.md")
            telemetry.save_reports(json_path=json_p, md_path=md_p)
            print(f"🚨 開発者報告用のサニタイズド診断レポートを出力しました: {json_p}, {md_p}")
        sys.exit(1)

    step2_end = datetime.now(resolved_tz)
    step2_elapsed = (step2_end - step2_start).total_seconds()
    print(f"✓ Step 2 完了: 所要時間 {step2_elapsed:.2f} 秒\n")

    # 追加修復PASS: Notion API によるページ内アンカー欠落リンク修復（blocks/properties 解放前に実行）
    if args.repair_inpage_links:
        if not args.notion_token:
            print("⚠️ 警告: --repair-inpage-links が指定されましたが、--notion-token または環境変数 NOTION_TOKEN が未設定です。修復処理をスキップします。")
        else:
            from src.inpage_link_repairer import InPageLinkRepairer
            repairer = InPageLinkRepairer(
                confluence_client=importer.client,
                notion_token=args.notion_token,
                space_key=conf_space or importer.space_key or "",
            )
            repairer.repair_pages(root_node=tree, converter=importer.converter)

    # Step 2 / 修復PASS 完了後は blocks / properties が不要なため即時解放してピークメモリを抑える
    def _prune_tree_payloads(n: Optional[PageNode]) -> None:
        if n is None:
            return
        stack = [n]
        while stack:
            cur = stack.pop()
            if getattr(cur, "blocks", None):
                cur.blocks = []
            if getattr(cur, "properties", None):
                cur.properties = {}
            for ch in getattr(cur, "children", None) or []:
                stack.append(ch)
    _prune_tree_payloads(tree)
    gc.collect()

    # Step 3: テキストベース整合性検証
    step3_elapsed = 0.0
    verify_results = []
    if not args.no_verify:
        verify_results, step3_elapsed = _run_step3_verification(importer.client, mapping)

    end_time = datetime.now(resolved_tz)
    total_elapsed = (end_time - start_time).total_seconds()

    # テレメトリとチェックポイントの完了状態更新 (Task B.5, B.6)
    telemetry.record_timing("step1_extract_seconds", step1_elapsed)
    telemetry.record_timing("step2_import_seconds", step2_elapsed)
    telemetry.record_timing("step3_verify_seconds", step3_elapsed)
    telemetry.record_timing("total_seconds", total_elapsed)
    try:
        checkpoint.mark_completed()
    except CheckpointWriteError as e:
        logging.error(f"移行完了時のチェックポイント保存に失敗したためエラー終了します: {e}")
        telemetry.record_error(e, context="Step 3 Checkpoint Complete")
        if args.generate_debug_report:
            json_p = os.path.join(args.debug_report_dir, "debug_report.json")
            md_p = os.path.join(args.debug_report_dir, "debug_report.md")
            telemetry.save_reports(json_path=json_p, md_path=md_p)
        sys.exit(1)

    if args.generate_debug_report:
        json_p = os.path.join(args.debug_report_dir, "debug_report.json")
        md_p = os.path.join(args.debug_report_dir, "debug_report.md")
        telemetry.save_reports(json_path=json_p, md_path=md_p)
        print(f"\n📋 開発者報告用のサニタイズド診断レポートを出力しました:")
        print(f" - JSON形式: {json_p}")
        print(f" - Markdown形式: {md_p}")

    # 結果の保存 (詳細なタイミング分析データ付き)
    raw_unresolved = (
        importer.get_unresolved_references()
        if hasattr(importer, "get_unresolved_references")
        else []
    )
    unresolved_refs = raw_unresolved if isinstance(raw_unresolved, list) else []
    result_path = "migration_result.json"
    with open(result_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "migrated_at": end_time.isoformat(),
                "space_key": conf_space,
                "pages_count": len(mapping),
                "skipped_attachments": bool(getattr(args, "skip_attachments", False)),
                "timing": {
                    "started_at": start_time.isoformat(),
                    "finished_at": end_time.isoformat(),
                    "total_elapsed_seconds": round(total_elapsed, 2),
                    "step1_extract_seconds": round(step1_elapsed, 2),
                    "step2_import_seconds": round(step2_elapsed, 2),
                    "step3_verify_seconds": round(step3_elapsed, 2),
                },
                "mapping": mapping,
                "unresolved_references": unresolved_refs,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
    try:
        os.chmod(result_path, 0o600)
    except Exception:
        pass

    raw_p2_errors = getattr(importer, "pass2_errors", None)
    pass2_errors = raw_p2_errors if isinstance(raw_p2_errors, list) else []
    raw_tel_errors = getattr(telemetry, "errors", None)
    telemetry_errors = raw_tel_errors if isinstance(raw_tel_errors, list) else []
    raw_tel_warnings = getattr(telemetry, "raw_warnings", None)
    if not isinstance(raw_tel_warnings, list):
        raw_tel_warnings = getattr(telemetry, "warnings", None)
    tel_warnings = _filter_report_telemetry_warnings(raw_tel_warnings) if isinstance(raw_tel_warnings, list) else []
    has_import_errors = bool(pass2_errors or telemetry_errors)

    _report_roots = (
        [(str(c.title or ""), str(c.id or ""), str(c.node_type or "page")) for c in (getattr(tree, "children", None) or [])]
        if getattr(tree, "_is_virtual_container", False)
        else [(str(getattr(tree, "title", "") or ""), str(getattr(tree, "id", "") or ""), str(getattr(tree, "node_type", "") or "page"))]
    )
    issues_report_path = write_failures_and_warnings_report(
        finished_at=end_time,
        pass2_errors=pass2_errors,
        telemetry_errors=telemetry_errors,
        telemetry_warnings=tel_warnings,
        verify_results=verify_results,
        mapping=mapping,
        total_elapsed=total_elapsed,
        step1_elapsed=step1_elapsed,
        step2_elapsed=step2_elapsed,
        step3_elapsed=step3_elapsed,
        output_dir=args.debug_report_dir,
        confluence_base_url=conf_url,
        space_key=conf_space,
        migrated_roots=_report_roots,
        subtree_ids=normalize_subtree_queries(getattr(args, "subtree_id", None)) or None,
        exclude_child_subtrees=bool(getattr(args, "exclude_child_subtrees", False)),
        only_unmigrated=bool(getattr(args, "only_unmigrated", False)),
        cli_options=_sanitize_cli_args_for_report(sys.argv[1:]),
    )

    print("\n==================================================")
    if has_import_errors:
        _safe_mark_interrupted()
        total_err_count = max(len(pass2_errors), len(telemetry_errors))
        print(f"⚠️ 移行処理中にエラーが発生しました（失敗: {total_err_count} 件）。")
        print(f"📝 失敗・警告レポートを出力しました: {issues_report_path}")
        for pe in pass2_errors[:5]:
            print(f"  - [{pe.get('title')}] (ID: {pe.get('confluence_id')}): {pe.get('error')}")
        if len(pass2_errors) > 5:
            print(f"  ... 他 {len(pass2_errors) - 5} 件")
        if not getattr(checkpoint, "write_failed", False):
            print(f"現在の進捗状況はチェックポイント '{args.checkpoint}' に保存されています。")
            print("未完了ページの更新を再開するには、以下のコマンドを実行してください:")
            print(f"  python migrate.py --resume" + (f" --checkpoint {args.checkpoint}" if args.checkpoint != "migration_checkpoint.json" else ""))
        print("==================================================")
        sys.exit(1)

    print("🎉 移行が正常に完了しました！")
    print(f"開始時刻: {start_time.strftime('%Y-%m-%d %H:%M:%S %Z')}")
    print(f"終了時刻: {end_time.strftime('%Y-%m-%d %H:%M:%S %Z')}")
    print(f"総所要時間: {total_elapsed:.2f} 秒 (抽出: {step1_elapsed:.2f}s | 移行: {step2_elapsed:.2f}s | 検証: {step3_elapsed:.2f}s)")
    print(f"移行済みページ数: {len(mapping)} 件")
    print(f"結果ログファイル: {result_path}")
    print(f"失敗・警告レポート: {issues_report_path}")
    print_result_summary(mapping, result_path, show_all=args.show_all_pages, verbose=args.verbose)

    if tel_warnings:
        print(f"\n⚠️ 移行中の警告 ({len(tel_warnings)} 件):")
        for tw in tel_warnings[:10]:
            print(f"  - {tw}")
        if len(tel_warnings) > 10:
            print(f"  ... 他 {len(tel_warnings) - 10} 件（詳細はログまたは --generate-debug-report を参照）")

    pending_dbs = [item for item in mapping.values() if item.get("node_type") == "database" and item.get("pending_row_views")]
    if pending_dbs:
        print("\nℹ️ [Approach B / 非同期インデックス情報]")
        for pdb in pending_dbs:
            print(f" - データベース [{pdb['title']}]: {len(pdb['pending_row_views'])} 件の子ページの行ビューがバックエンドでインデックス処理中です。")
        print("   Confluence側でのインデックス完了後、以下のコマンドで残りの行ビューを安全に完全同期できます:")
        print(f"   python migrate.py --resume" + (f" --checkpoint {args.checkpoint}" if args.checkpoint != "migration_checkpoint.json" else ""))
    print("==================================================")


if __name__ == "__main__":
    main()

