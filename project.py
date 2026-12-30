#!/usr/bin/env python3
"""
移行プロジェクト CLI (project.py)

projects/<project_id>/ 配下の設定(project.json)・パラメータシート(groups.csv)・
DBトリアージCSV・テスト/本番レジストリ・スナップショット・実行履歴を統合管理し、
短いコマンド指定でトリアージ・テスト移行・事前転送・最終差分移行(+Notionコールアウト付与)・
本番演習ロールバックを実行する。
"""

from __future__ import annotations

import argparse
import gc
import glob
import json
import logging
import logging.handlers
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from dotenv import load_dotenv

from src.atomic_io import atomic_write_text
from src.db_triage import apply_db_consolidations, count_db_refs_in_blocks, load_db_triage_config
from src.delta_planner import (
    NEW_DB_AUTO_CREATE_MODES,
    DatabaseRowDelta,
    _db_has_changed_row_descendant,
    apply_database_row_level_delta,
    apply_zip_db_delta_without_recreate,
    build_merged_db_triage_csv,
    build_new_db_triage_rows,
    build_tree_snapshot,
    compute_node_content_hash,
    compute_tree_delta,
    export_new_db_triage_csv,
    find_notion_api_updates_since,
    generate_delta_transfer_report_markdown,
    load_api_delta_cache,
    load_new_db_triage_modes,
    load_new_db_triage_rows,
    load_snapshot,
    merge_via_api_updates_into_snapshot,
    recreate_database_for_delta,
    save_api_delta_cache,
    save_delta_transfer_report,
    save_snapshot,
    sync_db_row_bodies_for_delta,
    update_static_table_page_body,
    update_existing_page_in_place,
    validate_since_timestamp,
)
from src.extractor import (
    NotionExtractor,
    PageNode,
    extract_subtrees_container,
    find_subtree_with_parent,
    mark_unresolved_external_references,
    normalize_notion_id,
    normalize_subtree_queries,
)
from src.html_extractor import HtmlZipExtractor, MultiZipExtractor, expand_bundle_zips
from src.notion_marker import NotionMigrationMarker, estimate_notion_mark_targets, select_nodes_for_notion_mark
from src.project_manager import (
    add_group,
    build_migrate_cli_args,
    ensure_project_title_rules_up_to_date,
    finalize_project_title_rules,
    format_bulk_triage_update_report,
    format_project_status_table,
    get_env_paths,
    get_group,
    init_project,
    load_groups,
    load_group_tree_for_triage,
    load_project_config,
    record_test_run_feedback,
    resolve_group_source,
    resolve_project_dir,
    save_run_manifest,
    update_group_fields,
)
from src.db_triage import (
    bulk_update_db_triage_csv,
    collect_db_location_index,
    filter_db_location_entries,
)
from src.project_rollback import rollback_group
from src.registry import load_registry_file, save_registry_file
from src.rollback import rollback_subtree_migration
from src.auto_split import (
    count_subtree_nodes,
    extract_root_tree_name,
    find_cross_batch_consolidations,
    format_batch_root_label,
    format_split_status_report,
    get_batch_checkpoint_path,
    get_split_progress_path,
    load_split_progress,
    plan_subtree_batches,
    reorder_split_parent_siblings,
    resolve_batch_parent_confluence_id,
    save_split_progress,
    summarize_split_progress,
)
from src.step1_cache import default_step1_cache_path, load_step1_cache, normalize_subtree_scope, save_step1_cache

load_dotenv()


def _build_confluence_client_from_env() -> Any:
    """環境変数(.env)から ConfluenceClient を構築する。"""
    from src.importer import ConfluenceClient

    conf_url = os.getenv("CONFLUENCE_URL", "").strip()
    conf_api_url = os.getenv("CONFLUENCE_API_URL", "").strip()
    scoped_user = os.getenv("CONFLUENCE_SCOPED_USERNAME", "").strip()
    scoped_token = os.getenv("CONFLUENCE_SCOPED_API_TOKEN", "").strip()
    user = scoped_user or os.getenv("CONFLUENCE_USERNAME", "").strip()
    token = scoped_token or os.getenv("CONFLUENCE_API_TOKEN", "").strip()
    if not (conf_api_url or conf_url) or not user or not token:
        raise RuntimeError(
            "Confluence 認証情報が .env に設定されていません "
            "(CONFLUENCE_URL / CONFLUENCE_USERNAME / CONFLUENCE_API_TOKEN 等を確認してください)。"
        )
    client = ConfluenceClient(conf_api_url or conf_url, user, token, web_url=conf_url or conf_api_url)
    # Classic DB PUT 認証情報も利用可能であれば付与
    classic_user = os.getenv("CONFLUENCE_USERNAME", "").strip()
    classic_token = os.getenv("CONFLUENCE_API_TOKEN", "").strip()
    if conf_url and classic_user and classic_token:
        client._db_put_base_url = conf_url.rstrip("/")
        client._db_put_auth = (classic_user, classic_token)
    return client


def _build_nonscope_confluence_client_from_env() -> Any:
    """サブツリー削除等向けに nonscope 認証情報 (CONFLUENCE_USERNAME / CONFLUENCE_API_TOKEN) で ConfluenceClient を構築する。"""
    from src.importer import ConfluenceClient

    conf_url = os.getenv("CONFLUENCE_URL", "").strip()
    conf_api_url = os.getenv("CONFLUENCE_API_URL", "").strip()
    non_scoped_user = os.getenv("CONFLUENCE_USERNAME", "").strip()
    non_scoped_token = os.getenv("CONFLUENCE_API_TOKEN", "").strip()
    base_url = conf_url or conf_api_url
    if not base_url or not non_scoped_user or not non_scoped_token:
        raise RuntimeError(
            "サブツリー削除には nonscope トークン (CONFLUENCE_USERNAME / CONFLUENCE_API_TOKEN) と "
            "CONFLUENCE_URL が .env に必要です。"
        )
    return ConfluenceClient(base_url, non_scoped_user, non_scoped_token, web_url=base_url)


def _extract_group_tree(project_dir: str, group_row: Dict[str, str], phase: str) -> Any:
    """グループのソース(ZIPまたはZIPディレクトリ)から PageNode ツリーを抽出する（Step 1 キャッシュ再利用対応）。"""
    from src.extractor import subtree_contains_database

    src_flag, src_path = resolve_group_source(project_dir, group_row, phase=phase)
    if not os.path.exists(src_path):
        raise FileNotFoundError(f"ソースパスが見つかりません: {src_path}")

    if src_flag == "--zip":
        zip_files = [src_path]
    else:
        zip_files = sorted(glob.glob(os.path.join(src_path, "*.zip")))
        if not zip_files:
            raise FileNotFoundError(f"ディレクトリ内に .zip ファイルが見つかりません: {src_path}")
    zip_files = expand_bundle_zips(zip_files)

    cache_path = default_step1_cache_path(zip_files, enriched=False)
    tree = load_step1_cache(cache_path, zip_files)
    if tree is not None:
        print(f"⚡ Step 1 キャッシュから解析済みツリーを高速復元しました: {cache_path}")
    else:
        if len(zip_files) == 1:
            extractor = HtmlZipExtractor(zip_files[0])
        else:
            extractor = MultiZipExtractor(zip_files)
        tree = extractor.extract_tree()
        save_step1_cache(cache_path, zip_files, tree)

    backfill_dir_abs = os.path.join(project_dir, "api_backfill")
    if os.path.isdir(os.path.join(backfill_dir_abs, "dbs")):
        from src.api_backfill import overlay_backfill_onto_tree
        overlay_backfill_onto_tree(tree, backfill_dir_abs)

    subtree_raw = (group_row.get("subtree_ids") or "").strip()
    if subtree_raw:
        queries = [s.strip() for s in subtree_raw.split(",") if s.strip()]
        exclude_child = str(group_row.get("exclude_child_subtrees") or "").strip().lower() in ("true", "1", "yes")
        tree, _ = extract_subtrees_container(tree, queries)
        if exclude_child:
            targets = list(tree.children) if getattr(tree, "_is_virtual_container", False) else [tree]
            for t_root in targets:
                t_root.children = [
                    ch
                    for ch in (getattr(t_root, "children", None) or [])
                    if getattr(ch, "node_type", "") == "page"
                    and not getattr(ch, "children", None)
                    and not subtree_contains_database(ch)
                ]
    return tree


def _collect_warnings_and_errors_from_report_dir(report_dir: str) -> Tuple[int, List[str]]:
    """migrate.py が出力した migration_issues_*.md からエラー件数と警告行リストを抽出する。"""
    if not report_dir or not os.path.isdir(report_dir):
        return 0, []
    md_files = sorted(glob.glob(os.path.join(report_dir, "migration_issues_*.md")))
    if not md_files:
        return 0, []
    latest = md_files[-1]
    warnings_list: List[str] = []
    errors_count = 0
    in_errors = False
    in_warnings = False
    with open(latest, "r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if stripped.startswith("## "):
                in_errors = "エラー" in stripped or "Error" in stripped or "失敗" in stripped
                in_warnings = "警告" in stripped or "Warning" in stripped
                continue
            # トップレベルの箇条書きのみカウントし、「- なし」等のプレースホルダは除外する
            if line.startswith("- "):
                item = stripped[2:].strip()
                if item.lower() in ("なし", "(なし)", "該当なし", "none", "n/a", ""):
                    continue
                if in_errors:
                    errors_count += 1
                elif in_warnings:
                    warnings_list.append(item)
    return errors_count, warnings_list


def _load_migration_result_mapping(result_path: str = "migration_result.json") -> Tuple[Dict[str, Dict[str, Any]], float]:
    """migration_result.json から mapping と total_elapsed_seconds を読み込む。"""
    if not os.path.exists(result_path):
        return {}, 0.0
    try:
        with open(result_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        mapping = data.get("mapping") if isinstance(data.get("mapping"), dict) else {}
        elapsed = float((data.get("timing") or {}).get("total_elapsed_seconds") or 0.0)
        return mapping, elapsed
    except Exception:
        return {}, 0.0


def _diff_created_nodes(
    pre_registry_ids: Set[str],
    mapping: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """実行前のレジストリに存在しなかった新規作成ノード一覧を返す（ロールバック用マニフェスト向け）。"""
    created: List[Dict[str, Any]] = []
    for raw_nid, info in (mapping or {}).items():
        if not isinstance(info, dict):
            continue
        nid = normalize_notion_id(raw_nid) or str(raw_nid)
        if nid in pre_registry_ids:
            continue
        cid = str(info.get("confluence_id") or "").strip()
        if not cid:
            continue
        created.append({
            "notion_id": nid,
            "confluence_id": cid,
            "title": str(info.get("title") or ""),
            "node_type": str(info.get("node_type") or "page"),
            "url": str(info.get("url") or ""),
        })
        wrapper_id = str(info.get("wrapper_page_id") or "").strip()
        if wrapper_id and wrapper_id != cid:
            created.append({
                "notion_id": nid,
                "confluence_id": wrapper_id,
                "title": f"{info.get('title') or ''} (wrapper)",
                "node_type": "page",
                "url": "",
            })
    return created


def _index_nodes_by_id(root_node: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}

    def _walk(n: Any) -> None:
        if n is None:
            return
        if not getattr(n, "_is_virtual_container", False):
            nid = normalize_notion_id(getattr(n, "id", "") or "")
            if nid:
                out[nid] = n
        for c in (getattr(n, "children", None) or []):
            _walk(c)

    _walk(root_node)
    return out


def cmd_init(args: argparse.Namespace) -> int:
    proj_dir = init_project(
        project_id=args.project_id,
        base_dir=args.base_dir,
        test_space_key=args.test_space or "",
        prod_space_key=args.prod_space or "",
        test_parent_id=args.test_parent_id or "",
        prod_parent_id=args.prod_parent_id or "",
    )
    print(f"✅ 移行プロジェクトを初期化しました: {proj_dir}")
    print(f"   設定ファイル: {os.path.join(proj_dir, 'project.json')}")
    print(f"   グループ定義: {os.path.join(proj_dir, 'groups.csv')}")
    return 0


def cmd_add_group(args: argparse.Namespace) -> int:
    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    row = add_group(
        project_dir=proj_dir,
        group_id=args.group_id,
        group_name=args.name or args.group_id,
        planned_date=args.planned_date or "",
        pre_exported_at=args.pre_exported_at or "",
        source_type=args.source_type,
        pre_source_path=args.pre_source or "",
        final_source_path=args.final_source or "",
        subtree_ids=args.subtree_ids or "",
        exclude_child_subtrees=bool(args.exclude_child_subtrees),
        confluence_space_key=args.space or "",
        confluence_parent_id=args.parent_id or "",
        test_confluence_space_key=args.test_space or "",
        test_confluence_parent_id=args.test_parent_id or "",
        enrich_via_api=(False if args.no_enrich else None),
        page_workers=args.page_workers,
        max_db_create_cells=args.max_db_create_cells,
        notes=args.notes or "",
    )
    print(f"✅ グループ '{row['group_id']}' ({row['group_name']}) を追加しました。")
    print(f"   事前ZIP配置先: {os.path.join(proj_dir, row['pre_source_path'])}")
    print(f"   最終ZIP配置先: {os.path.join(proj_dir, row['final_source_path'])}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    print(format_project_status_table(proj_dir))
    return 0


def cmd_split_status(args: argparse.Namespace) -> int:
    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    runs_dir = os.path.join(proj_dir, args.env, "runs")
    target_group = (getattr(args, "group_id", None) or "").strip()

    progress_paths: List[str] = []
    if target_group:
        p = get_split_progress_path(runs_dir, args.env, target_group, args.phase)
        if os.path.exists(p):
            progress_paths.append(p)
    else:
        pattern = os.path.join(runs_dir, f"auto_split_progress_{args.env}_*_{args.phase}.json")
        progress_paths = sorted(glob.glob(pattern))

    if not progress_paths:
        scope = f"{args.env}/{target_group}/{args.phase}" if target_group else f"{args.env}/*/{args.phase}"
        print(f"ℹ️ auto-split 進捗ファイルが見つかりません ({scope}): {runs_dir}")
        return 1

    summaries: List[Dict[str, Any]] = []
    for p in progress_paths:
        data = load_split_progress(p)
        if not data:
            continue
        gid = str(data.get("group_id") or target_group)
        base_cp = get_env_paths(proj_dir, args.env, gid)["checkpoint"] if gid else None
        summaries.append(summarize_split_progress(data, base_checkpoint_path=base_cp, progress_path=p))

    if not summaries:
        print(f"⚠️ 有効な auto-split 進捗ファイルを読み込めませんでした: {', '.join(progress_paths)}")
        return 1

    if getattr(args, "json", False):
        payload: Any = summaries[0] if target_group else summaries
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    show_all = bool(getattr(args, "all", False))
    print("\n\n".join(format_split_status_report(s, show_all=show_all) for s in summaries))
    return 0


def _collect_migrate_extra_args(args: argparse.Namespace) -> List[str]:
    """project.py の CLI フラグ・unknown パススルー引数を migrate.py 向け extra_args へまとめる。"""
    extra_args: List[str] = list(getattr(args, "extra_args", None) or [])
    if extra_args and extra_args[0] == "--":
        extra_args = extra_args[1:]
    if getattr(args, "enrich_skip_row_query", False) and "--enrich-skip-row-query" not in extra_args:
        extra_args.append("--enrich-skip-row-query")
    if getattr(args, "enrich_workers", None) is not None and "--enrich-workers" not in extra_args:
        extra_args.extend(["--enrich-workers", str(args.enrich_workers)])
    if getattr(args, "enrich_rate_limit", None) is not None and "--enrich-rate-limit" not in extra_args:
        extra_args.extend(["--enrich-rate-limit", str(args.enrich_rate_limit)])
    if getattr(args, "auto_static_table", False) and "--auto-static-table" not in extra_args:
        extra_args.append("--auto-static-table")
    if getattr(args, "static_table_max_rows", None) is not None and "--static-table-max-rows" not in extra_args:
        extra_args.extend(["--static-table-max-rows", str(args.static_table_max_rows)])
    if getattr(args, "static_table_max_cols", None) is not None and "--static-table-max-cols" not in extra_args:
        extra_args.extend(["--static-table-max-cols", str(args.static_table_max_cols)])
    if getattr(args, "backfill_in_step2", False) and "--backfill-in-step2" not in extra_args:
        extra_args.append("--backfill-in-step2")
    if getattr(args, "backfill_workers", None) is not None and "--backfill-workers" not in extra_args:
        extra_args.extend(["--backfill-workers", str(args.backfill_workers)])
    if getattr(args, "backfill_rate_limit", None) is not None and "--backfill-rate-limit" not in extra_args:
        extra_args.extend(["--backfill-rate-limit", str(args.backfill_rate_limit)])
    if getattr(args, "backfill_max_full_scan_rows", None) is not None and "--backfill-max-full-scan-rows" not in extra_args:
        extra_args.extend(["--backfill-max-full-scan-rows", str(args.backfill_max_full_scan_rows)])
    if getattr(args, "page_workers", None) is not None and "--page-workers" not in extra_args:
        extra_args.extend(["--page-workers", str(max(1, int(args.page_workers)))])
    return extra_args


def cmd_triage(args: argparse.Namespace) -> int:
    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    cli_args = build_migrate_cli_args(
        project_dir=proj_dir,
        group_id=args.group_id,
        env=args.env,
        phase=args.phase,
        triage_only=True,
        extra_args=_collect_migrate_extra_args(args),
    )
    cmd = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrate.py"), *cli_args]
    print(f"🔎 DBトリアージを実行します: {' '.join(cmd)}")
    proc = subprocess.run(cmd)
    return int(proc.returncode)


def cmd_triage_set(args: argparse.Namespace) -> int:
    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    group = get_group(proj_dir, args.group_id)
    triage_rel = (group.get("db_triage_csv") or f"triage/{args.group_id}_db_triage.csv").strip()
    triage_abs = triage_rel if os.path.isabs(triage_rel) else os.path.abspath(os.path.join(proj_dir, triage_rel))
    if not os.path.exists(triage_abs):
        print(f"❌ db_triage.csv が見つかりません: {triage_abs} (先に project.py triage を実行してください)", file=sys.stderr)
        return 1

    tree = load_group_tree_for_triage(
        project_dir=proj_dir,
        group_id=args.group_id,
        phase=args.phase,
        use_step1_cache=not bool(getattr(args, "no_step1_cache", False)),
    )
    loc_index = collect_db_location_index(tree)
    matched = filter_db_location_entries(
        loc_index,
        subtree_queries=getattr(args, "subtree", None),
        path_contains=getattr(args, "path_contains", None),
        parent_db_queries=getattr(args, "parent_db", None),
        under_db_row=bool(getattr(args, "under_db_row", False)),
        title_exact=getattr(args, "title_exact", None),
        title_contains=getattr(args, "title_contains", None),
        title_regex=getattr(args, "title_regex", None),
        max_rows=getattr(args, "max_rows", None),
        max_cols=getattr(args, "max_cols", None),
        exclude_referenced=bool(getattr(args, "exclude_referenced", False)),
    )
    only_modes = {m.strip().lower() for m in (getattr(args, "only_current_mode", None) or []) if str(m).strip()}
    res = bulk_update_db_triage_csv(
        csv_path=triage_abs,
        matched_entries=matched,
        target_mode=args.mode,
        only_current_modes=only_modes or None,
        consolidate_target=getattr(args, "consolidate_target", "") or "",
        max_db_create_cells=getattr(args, "max_db_create_cells", None),
        apply=bool(getattr(args, "apply", False)),
    )
    print(format_bulk_triage_update_report(res))
    return 0


def cmd_finalize_titles(args: argparse.Namespace) -> int:
    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    res = finalize_project_title_rules(
        project_dir=proj_dir,
        env=args.env,
        phase=args.phase,
        threshold=args.threshold,
        use_step1_cache_fallback=True,
    )
    rules = res["rules"]
    spaces = rules.get("spaces") or {}
    covered = res.get("covered_groups") or []
    missing = res.get("missing_groups") or []

    print(f"🏷️ プロジェクト全体の重複タイトル確定ルールを保存しました: {res['rules_path']}")
    print(f"   環境: {args.env} | 閾値: {rules.get('threshold')} 件以上 | 集計済みグループ: {len(covered)} 件")
    if missing:
        print(f"   ⚠️ 未集計グループ（triage 未実行・Step1キャッシュなし）: {', '.join(missing)}")
    for sp_key, sp_info in spaces.items():
        sp_label = "(既定スペース)" if sp_key == "__DEFAULT__" else sp_key
        print(
            f"\n   [Space: {sp_label}] グループ={','.join(sp_info.get('group_ids') or [])} | "
            f"総ノード={sp_info.get('total_nodes', 0)} | ユニークタイトル={sp_info.get('unique_titles', 0)} | "
            f"ID付与対象={sp_info.get('flagged_titles_count', 0)} 種 ({sp_info.get('flagged_nodes_count', 0)} ノード) | "
            f"上位(depth<=1)衝突自動昇格={sp_info.get('root_collision_count', 0)} 種 | "
            f"最上位サフィックス無し保持={sp_info.get('keep_unsuffixed_count', 0)} 種"
        )
        root_cols = list(sp_info.get("root_collision_titles") or [])
        if root_cols:
            print(f"      [閾値未満の上位(depth<=1)衝突 (自動ID付与対象へ昇格)]: {', '.join(root_cols[:20])}" + (f" ... 他 {len(root_cols) - 20} 種" if len(root_cols) > 20 else ""))
        dups = list((sp_info.get("duplicate_titles") or {}).items())[:20]
        for t, cnt in dups:
            print(f"      - {t}: {cnt} 件")
        if len(sp_info.get("duplicate_titles") or {}) > 20:
            rem = len(sp_info["duplicate_titles"]) - 20
            print(f"      ... 他 {rem} 種")
        keep_map = sp_info.get("keep_unsuffixed") or {}
        if keep_map:
            print("      [サフィックス無し代表ページ (最上位優先)]")
            for t, info in list(keep_map.items())[:20]:
                d = info.get("depth", "?")
                nt = info.get("node_type", "page")
                gid_s = info.get("group_id") or "-"
                pth = info.get("path") or t
                nid_s = (info.get("notion_id") or "")[:8]
                print(f"      * {t}: [group={gid_s}, depth={d}, type={nt}, id={nid_s}] {pth}")
            if len(keep_map) > 20:
                print(f"      ... 他 {len(keep_map) - 20} 件 (詳細は {res['rules_path']} の keep_unsuffixed を参照・編集可能)")
    return 0


class _ProjectConsoleNoiseFilter(logging.Filter):
    """コンソール出力から冗長なHTTPアクセス系INFOログを抑止する（ファイルログには全件記録）。"""

    _NOISY_HTTP_PREFIXES = ("httpx", "httpcore", "urllib3", "notion_client")

    def __init__(self) -> None:
        super().__init__()
        self.suppress_extractor_info = False

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            return True
        name = record.name or ""
        if name == self._NOISY_HTTP_PREFIXES[0] or any(
            name == p or name.startswith(f"{p}.") for p in self._NOISY_HTTP_PREFIXES
        ):
            return False
        if self.suppress_extractor_info and (name == "src.extractor" or name.startswith("src.extractor.")):
            return False
        return True


def _setup_project_run_logger(log_path: str) -> Tuple[logging.Logger, Callable[[], None]]:
    """project.py 直接実行フェーズ（--via-api や Notion マーク付与）の進捗・エラーをファイル＋コンソールへ出力する。"""
    os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
    root_logger = logging.getLogger()
    prev_handlers = list(root_logger.handlers)
    prev_level = root_logger.level
    root_logger.setLevel(logging.INFO)
    root_logger.handlers = []

    fh = logging.handlers.RotatingFileHandler(
        log_path, mode="a", maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    fh.setLevel(logging.INFO)
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    root_logger.addHandler(fh)

    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))
    noise_filter = _ProjectConsoleNoiseFilter()
    ch.addFilter(noise_filter)
    root_logger.addHandler(ch)

    run_logger = logging.getLogger("project.final")
    run_logger._console_noise_filter = noise_filter  # type: ignore[attr-defined]

    def _cleanup() -> None:
        try:
            fh.flush()
            fh.close()
        except Exception:
            pass
        root_logger.handlers = prev_handlers
        root_logger.setLevel(prev_level)

    return run_logger, _cleanup


def _resolve_env_space_and_parent(cfg: Dict[str, Any], group: Dict[str, str], env: str) -> Tuple[str, str, str]:
    env_cfg = (cfg.get("environments") or {}).get(env) or {}
    if env == "test":
        space_key = (group.get("test_confluence_space_key") or env_cfg.get("confluence_space_key") or "").strip()
        parent_id = (group.get("test_confluence_parent_id") or env_cfg.get("confluence_parent_id") or "").strip()
    else:
        space_key = (group.get("confluence_space_key") or env_cfg.get("confluence_space_key") or "").strip()
        parent_id = (group.get("confluence_parent_id") or env_cfg.get("confluence_parent_id") or "").strip()
    title_prefix = str(env_cfg.get("title_prefix") or "")
    return space_key, parent_id, title_prefix


def _resolve_group_triage_csv(
    proj_dir: str,
    group: Dict[str, str],
    group_id: str,
    paths: Optional[Dict[str, str]] = None,
) -> str:
    """グループの db_triage.csv の絶対パスを解決する（paths['db_triage'] の明示指定にも対応）。"""
    explicit = str((paths or {}).get("db_triage") or "").strip()
    if explicit:
        return explicit if os.path.isabs(explicit) else os.path.abspath(os.path.join(proj_dir, explicit))
    triage_rel = (group.get("db_triage_csv") or f"triage/{group_id}_db_triage.csv").strip()
    return triage_rel if os.path.isabs(triage_rel) else os.path.abspath(os.path.join(proj_dir, triage_rel))


def _run_final_via_api(
    args: argparse.Namespace,
    proj_dir: str,
    cfg: Dict[str, Any],
    group: Dict[str, str],
    paths: Dict[str, str],
) -> int:
    """後方互換ラッパー: 最終差分移行 (--phase final --via-api)。"""
    return _run_via_api(args, proj_dir, cfg, group, paths, phase="final")


def _run_via_api(
    args: argparse.Namespace,
    proj_dir: str,
    cfg: Dict[str, Any],
    group: Dict[str, str],
    paths: Dict[str, str],
    phase: str = "final",
) -> int:
    """
    API差分移行 (--via-api):
    エクスポートZIPを取り直さず、Notion API (/v1/search 降順 + 必要時の /v1/databases/{id}/query) で
    基準スナップショット以降の更新・追加のみを検出して転送する。
    差分結果をキャッシュし、新規DBは軽量トリアージCSV経由で
    シンプルなDB (static_table / aggregated / individual / csv_only) を自動作成、
    不要DBは skip、大規模・複雑DBは manual（事後再エクスポート案内）として繰り返し実行できる。
    """
    notion_token = os.getenv("NOTION_TOKEN", "").strip()
    if not notion_token:
        print("❌ エラー: --via-api 実行には .env への NOTION_TOKEN 設定が必要です。")
        return 1

    prev_snapshot = load_snapshot(paths["snapshot"])
    if phase == "pre" and prev_snapshot is None:
        print(
            f"❌ エラー: 事前転送スナップショットが見つかりません ({paths['snapshot']})。\n"
            "   初回の --phase pre はエクスポートZIP等でフル転送してベースラインを作成してください。"
        )
        return 1

    since_iso = (getattr(args, "since", "") or "").strip() or str(group.get("pre_exported_at") or "").strip()
    try:
        since_dt = validate_since_timestamp(
            since_iso=since_iso,
            prev_snapshot=prev_snapshot,
            allow_old_since=bool(getattr(args, "allow_old_since", False)),
        )
    except ValueError as e:
        print(f"❌ エラー: {e}")
        return 1
    since_iso = since_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    subtree_raw = (group.get("subtree_ids") or "").strip()
    root_ids: Set[str] = {normalize_notion_id(s.strip()) for s in subtree_raw.split(",") if s.strip() and normalize_notion_id(s.strip())}

    run_ts = time.strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(paths["runs_dir"], f"{run_ts}_{args.group_id}_{phase}_via_api.log")
    run_log, cleanup_log = _setup_project_run_logger(log_path)
    try:
        return _run_via_api_inner(
            args, proj_dir, cfg, group, paths, notion_token, since_iso, root_ids, prev_snapshot, log_path, run_log, phase=phase
        )
    finally:
        cleanup_log()


def _run_final_via_api_inner(
    args: argparse.Namespace,
    proj_dir: str,
    cfg: Dict[str, Any],
    group: Dict[str, str],
    paths: Dict[str, str],
    notion_token: str,
    since_iso: str,
    root_ids: Set[str],
    prev_snapshot: Optional[Dict[str, Any]],
    log_path: str,
    run_log: logging.Logger,
) -> int:
    """後方互換ラッパー。"""
    return _run_via_api_inner(
        args, proj_dir, cfg, group, paths, notion_token, since_iso, root_ids, prev_snapshot, log_path, run_log, phase="final"
    )


def _get_pending_notion_marks_path(paths: Dict[str, str], group_id: str) -> str:
    return os.path.join(paths["runs_dir"], f"{group_id}_pending_notion_marks.json")


def _build_notion_mark_targets_from_maps(
    nodes_map: Dict[str, Any],
    transferred_map: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, str]]:
    """snapshot / registry と今回転送結果マップから Notion 移行済みマーク対象一覧を構築する。"""
    t_map = transferred_map or {}
    mark_targets: List[Dict[str, str]] = []
    seen_mark: Set[str] = set()
    for nid, pinfo in (nodes_map or {}).items():
        if not isinstance(pinfo, dict):
            continue
        norm_nid = normalize_notion_id(nid) or str(nid)
        ntype = str(pinfo.get("node_type") or "")
        fresh_url = str((t_map.get(norm_nid) or t_map.get(nid) or {}).get("url") or "")
        target_url = (
            str(pinfo.get("wrapper_url") or fresh_url or pinfo.get("url") or "")
            if ntype == "database"
            else str(fresh_url or pinfo.get("url") or "")
        )
        if ntype in ("page", "database") and target_url and norm_nid not in seen_mark:
            seen_mark.add(norm_nid)
            mark_targets.append({
                "notion_id": norm_nid,
                "node_type": ntype,
                "title": str(pinfo.get("title") or ""),
                "confluence_url": target_url,
            })
    for nid, tinfo in t_map.items():
        if not isinstance(tinfo, dict):
            continue
        norm_nid = normalize_notion_id(nid) or str(nid)
        ntype = str(tinfo.get("node_type") or "page")
        if norm_nid not in seen_mark and ntype in ("page", "database") and tinfo.get("url"):
            seen_mark.add(norm_nid)
            mark_targets.append({
                "notion_id": norm_nid,
                "node_type": ntype,
                "title": str(tinfo.get("title") or ""),
                "confluence_url": str(tinfo.get("url") or ""),
            })
    return mark_targets


def _save_pending_notion_marks(
    pending_path: str,
    targets: List[Dict[str, str]],
    *,
    group_id: str,
    env: str,
    phase: str,
) -> str:
    payload = {
        "version": 1,
        "group_id": group_id,
        "env": env,
        "phase": phase,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "targets": list(targets),
    }
    atomic_write_text(
        pending_path,
        json.dumps(payload, ensure_ascii=False, indent=2),
        prefix=".pending_marks_",
        suffix=".tmp",
        encoding="utf-8",
        chmod_mode=0o600,
    )
    return pending_path


def _load_pending_notion_marks(pending_path: str) -> Optional[Dict[str, Any]]:
    if not pending_path or not os.path.exists(pending_path):
        return None
    try:
        with open(pending_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("targets"), list):
            return data
    except Exception:
        return None
    return None


def _run_via_api_inner(
    args: argparse.Namespace,
    proj_dir: str,
    cfg: Dict[str, Any],
    group: Dict[str, str],
    paths: Dict[str, str],
    notion_token: str,
    since_iso: str,
    root_ids: Set[str],
    prev_snapshot: Optional[Dict[str, Any]],
    log_path: str,
    run_log: logging.Logger,
    phase: str = "final",
) -> int:
    t0 = time.time()
    from src.extractor import NotionExtractor as _ProbeExtractor

    apply_mode = bool(getattr(args, "apply", False))
    refresh_delta = bool(getattr(args, "refresh_delta", False))
    cache_path = paths.get("api_delta_cache") or os.path.join(paths["runs_dir"], f"{args.group_id}_via_api_delta_cache.json")
    new_db_triage_path = paths.get("new_db_triage") or os.path.join(proj_dir, "triage", f"{args.group_id}_new_db_triage.csv")
    reg_preview_data = load_registry_file(paths["registry"]) if os.path.exists(paths["registry"]) else {"version": 1, "nodes": {}}
    reg_preview_nodes = reg_preview_data.get("nodes") or {}

    def _is_already_migrated_db(nid: str) -> bool:
        norm = normalize_notion_id(nid) or nid
        uuid_form = f"{norm[:8]}-{norm[8:12]}-{norm[12:16]}-{norm[16:20]}-{norm[20:]}" if len(norm) == 32 else norm
        for key_c in (norm, nid, uuid_form):
            ent = reg_preview_nodes.get(key_c)
            if isinstance(ent, dict) and str(ent.get("confluence_id") or "").strip():
                return True
        return False

    # 既存の新規DBトリアージCSVを読み込み（不正値があれば早期エラー）
    existing_new_db_rows = load_new_db_triage_rows(new_db_triage_path)
    try:
        existing_new_db_modes = load_new_db_triage_modes(new_db_triage_path)
    except ValueError as e:
        print(f"❌ エラー: {e}")
        return 1

    # 差分キャッシュ再利用判定
    api_delta = None
    cache_meta: Dict[str, Any] = {}
    used_cache = False
    if not refresh_delta:
        cached = load_api_delta_cache(cache_path)
        if cached is not None:
            c_delta, c_meta = cached
            if c_meta.get("since_iso") == since_iso:
                applied_at = str(c_meta.get("applied_at") or "").strip()
                had_errors = bool(c_meta.get("had_errors", False))
                has_pending_auto_db = any(
                    not _is_already_migrated_db(str(ndb.get("notion_id") or ""))
                    and existing_new_db_modes.get(normalize_notion_id(str(ndb.get("notion_id") or "")) or "") in NEW_DB_AUTO_CREATE_MODES
                    for ndb in c_delta.new_databases
                )
                if not applied_at:
                    api_delta, cache_meta, used_cache = c_delta, c_meta, True
                elif apply_mode and (had_errors or has_pending_auto_db):
                    api_delta, cache_meta, used_cache = c_delta, c_meta, True
                else:
                    run_log.info(f"[Step 1/4] 前回の差分キャッシュは適用済みのため、新規スキャンを実行します ({cache_path})")

    if used_cache and api_delta is not None:
        run_log.info(
            f"[Step 1/4] 差分キャッシュを再利用しました: {cache_path} "
            f"(cached_at={cache_meta.get('cached_at', '')}, since={since_iso})"
        )
    else:
        run_log.info(f"[Step 1/4] Notion API 差分スキャン開始 (group={args.group_id}, phase={phase}, since={since_iso})")
        api_delta = find_notion_api_updates_since(
            notion_token=notion_token,
            since_iso=since_iso,
            prev_snapshot=prev_snapshot,
            root_ids=root_ids or None,
            check_all_databases=bool(getattr(args, "strict_db_query", False)),
        )
        save_api_delta_cache(
            cache_path,
            api_delta,
            group_id=args.group_id,
            env=args.env,
            phase=phase,
        )
        run_log.info(f"[Step 1/4] 差分キャッシュを保存しました: {cache_path}")

    ds = api_delta.summary_dict()
    run_log.info(
        f"[Step 1/4] 差分スキャン結果: 更新ページ={ds['modified_pages']}, 新規ページ={ds['added_pages']}, "
        f"行差分DB={ds['databases_with_row_changes']}, 新規DB={ds['new_databases']} "
        f"(search={ds['search_api_calls']}, db_query={ds['db_query_api_calls']}, cache={'HIT' if used_cache else 'MISS'})"
    )

    # 未移行の新規DBについて軽量トリアージCSVを作成・更新（ユーザーの既存編集内容は保持）
    pending_new_dbs = [
        ndb for ndb in api_delta.new_databases
        if not _is_already_migrated_db(str(ndb.get("notion_id") or ""))
    ]
    new_db_triage_modes: Dict[str, str] = dict(existing_new_db_modes)
    prefetched_delta_pages: Dict[str, Any] = {}
    if pending_new_dbs:
        defaults_cfg = cfg.get("defaults") or {}
        static_max_rows = int(defaults_cfg.get("static_table_max_rows") or 100)
        static_max_cols = int(defaults_cfg.get("static_table_max_cols") or 15)
        probe_extractor: Optional[Any] = None

        def _get_probe_extractor() -> Any:
            nonlocal probe_extractor
            if probe_extractor is None:
                probe_extractor = _ProbeExtractor(notion_token)
            return probe_extractor

        def _probe_new_db(nid: str) -> Dict[str, Any]:
            db_uuid = f"{nid[:8]}-{nid[8:12]}-{nid[12:16]}-{nid[16:20]}-{nid[20:]}" if len(nid) == 32 else nid
            return _get_probe_extractor().probe_database_for_triage(db_uuid, max_probe_rows=static_max_rows + 1)

        all_cached_probed = (
            not refresh_delta
            and used_cache
            and all(
                all(
                    (existing_new_db_rows.get(normalize_notion_id(str(x.get("notion_id") or "")) or "") or {}).get(k)
                    for k in ("total_rows", "col_count", "has_relation", "has_rich_views", "embedded_view_count")
                )
                for x in pending_new_dbs
            )
        )

        noise_filter = getattr(run_log, "_console_noise_filter", None)
        prev_suppress_ext = bool(getattr(noise_filter, "suppress_extractor_info", False))
        if noise_filter is not None:
            noise_filter.suppress_extractor_info = True
        try:
            # 差分ページ（更新ページ・新規ページ）のみを走査して、新規DBへの埋め込み/リンク参照を軽量チェック
            embedded_view_counts: Dict[str, int] = {}
            if not all_cached_probed:
                target_new_db_ids = {
                    normalize_notion_id(str(x.get("notion_id") or "")) or str(x.get("notion_id") or "")
                    for x in pending_new_dbs
                    if x.get("notion_id")
                }
                embedded_view_counts = {tid: 0 for tid in target_new_db_ids}
                delta_page_ids = list(
                    dict.fromkeys(
                        [str(pid) for pid in api_delta.modified_page_ids if pid]
                        + [str(a.get("notion_id") or "") for a in api_delta.added_pages if a.get("notion_id")]
                    )
                )
                if delta_page_ids and target_new_db_ids:
                    t_ref0 = time.monotonic()
                    last_ref_prog = t_ref0
                    ref_skipped = 0
                    ref_samples: List[str] = []
                    total_ref_pages = len(delta_page_ids)
                    run_log.info(
                        f"[Step 1/4] 差分ページ参照チェック開始: 対象 {total_ref_pages} ページ -> 新規DB {len(target_new_db_ids)} 件 "
                        f"(詳細APIログはファイルへ集約: {log_path})"
                    )
                    for ref_idx, p_nid in enumerate(delta_page_ids, start=1):
                        norm_p = normalize_notion_id(p_nid) or p_nid
                        p_uuid = f"{norm_p[:8]}-{norm_p[8:12]}-{norm_p[12:16]}-{norm_p[16:20]}-{norm_p[20:]}" if len(norm_p) == 32 else norm_p
                        try:
                            p_obj = _get_probe_extractor().extract_single_page(p_uuid)
                            prefetched_delta_pages[norm_p] = p_obj
                            hit_map = count_db_refs_in_blocks(getattr(p_obj, "blocks", None) or [], target_new_db_ids)
                            for tid, cnt in hit_map.items():
                                embedded_view_counts[tid] = embedded_view_counts.get(tid, 0) + cnt
                        except Exception as e:
                            ref_skipped += 1
                            if len(ref_samples) < 3:
                                ref_samples.append(f"{norm_p[:8]}:{type(e).__name__}")
                            logging.getLogger("src.extractor").debug(f"Delta ref check skipped ({p_nid}): {e}")
                        now_ref = time.monotonic()
                        if ref_idx % 10 == 0 or (now_ref - last_ref_prog >= 5.0 and ref_idx < total_ref_pages):
                            last_ref_prog = now_ref
                            run_log.info(
                                f"[Step 1/4] 差分ページ参照チェック進捗: {ref_idx}/{total_ref_pages} "
                                f"({ref_idx / total_ref_pages * 100:.1f}%) | 経過={now_ref - t_ref0:.1f}s"
                            )
                    hit_db_cnt = sum(1 for v in embedded_view_counts.values() if v > 0)
                    skip_note = f", スキップ={ref_skipped}件 ({', '.join(ref_samples)})" if ref_skipped else ""
                    run_log.info(
                        f"[Step 1/4] 差分ページ参照チェック完了: 対象={total_ref_pages}ページ, "
                        f"参照ヒット新規DB={hit_db_cnt}件{skip_note}, 経過={time.monotonic() - t_ref0:.1f}s"
                    )

            probe_stats = {"done": 0, "total": len(pending_new_dbs), "errors": 0, "t0": time.monotonic(), "last_prog": time.monotonic()}

            def _probe_new_db_logged(nid: str) -> Dict[str, Any]:
                try:
                    return _probe_new_db(nid)
                except Exception:
                    probe_stats["errors"] += 1
                    raise
                finally:
                    probe_stats["done"] += 1
                    now_p = time.monotonic()
                    if (
                        probe_stats["done"] % 10 == 0
                        or (now_p - probe_stats["last_prog"] >= 5.0 and probe_stats["done"] < probe_stats["total"])
                    ):
                        probe_stats["last_prog"] = now_p
                        run_log.info(
                            f"[Step 1/4] 新規DBメタ計測進捗: {probe_stats['done']}/{probe_stats['total']} "
                            f"({probe_stats['done'] / probe_stats['total'] * 100:.1f}%) | 経過={now_p - probe_stats['t0']:.1f}s"
                        )

            if not all_cached_probed:
                run_log.info(f"[Step 1/4] 新規DBメタ計測開始: 対象 {len(pending_new_dbs)} 件")

            triage_rows = build_new_db_triage_rows(
                pending_new_dbs,
                probe_fn=(None if all_cached_probed else _probe_new_db_logged),
                existing_rows=existing_new_db_rows,
                embedded_view_counts=(None if all_cached_probed else embedded_view_counts),
                static_max_rows=static_max_rows,
                static_max_cols=static_max_cols,
            )

            if not all_cached_probed:
                cnt_simple = sum(1 for r in triage_rows if r["migration_mode"] == "static_table")
                cnt_rel = sum(1 for r in triage_rows if str(r.get("has_relation")).lower() == "true")
                cnt_rich = sum(1 for r in triage_rows if str(r.get("has_rich_views")).lower() == "true")
                cnt_ref = sum(1 for r in triage_rows if str(r.get("embedded_view_count") or "0").isdigit() and int(r.get("embedded_view_count") or "0") > 0)
                run_log.info(
                    f"[Step 1/4] 新規DBメタ計測完了: 対象={len(triage_rows)}件, "
                    f"simple={cnt_simple}件, relation={cnt_rel}件, リッチビュー={cnt_rich}件, "
                    f"参照あり={cnt_ref}件, 失敗={probe_stats['errors']}件, 経過={time.monotonic() - probe_stats['t0']:.1f}s"
                )
        finally:
            if noise_filter is not None:
                noise_filter.suppress_extractor_info = prev_suppress_ext
        export_new_db_triage_csv(triage_rows, new_db_triage_path)
        new_db_triage_modes = load_new_db_triage_modes(new_db_triage_path)
        auto_dbs = [r for r in triage_rows if r["migration_mode"] in NEW_DB_AUTO_CREATE_MODES]
        skip_dbs = [r for r in triage_rows if r["migration_mode"] == "skip"]
        manual_dbs = [r for r in triage_rows if r["migration_mode"] not in (*NEW_DB_AUTO_CREATE_MODES, "skip")]
        print(f"📋 新規DBトリアージCSVを出力/更新しました: {new_db_triage_path}")
        print(
            f"   新規DB内訳: 自動作成={len(auto_dbs)}件, skip={len(skip_dbs)}件, "
            f"個別対応(manual)={len(manual_dbs)}件"
        )
        if auto_dbs:
            print("   ✅ API自動作成予定の新規DB:")
            for r in auto_dbs:
                print(f"      - [{r['db_title']}] mode={r['migration_mode']} ({r['total_rows']}行 x {r['col_count']}列) ID={r['db_id']}")
        if manual_dbs:
            print("   ⚠️ [要個別対応] 手動再エクスポート対象の新規DB:")
            for r in manual_dbs:
                print(f"      - [{r['db_title']}] ({r['total_rows']}行 x {r['col_count']}列) ID={r['db_id']} {r['url']}")
            print("      👉 該当DBを含むサブツリーを再エクスポートして個別移行するか、CSVの migration_mode を編集してください。")
    elif api_delta.new_databases:
        print(f"ℹ️ 検出された新規DB {len(api_delta.new_databases)} 件は既にレジストリ登録済みのためスキップします。")

    if not apply_mode:
        print("🛑 DRY-RUN（確認のみ）のため、API差分サマリ・キャッシュ・新規DBトリアージ出力で終了します。")
        print(f"💡 差分キャッシュ: {cache_path}")
        if pending_new_dbs:
            print(f"💡 必要に応じて {new_db_triage_path} の migration_mode を編集後、--apply で実行してください。")
        print("💡 実際に移行を実行するには --apply を付けて再実行してください（再取得したい場合は --refresh-delta）。")
        return 0

    from src.cancellation import CancellationManager
    from src.checkpoint import MigrationCheckpoint
    from src.converter import NotionToConfluenceConverter
    from src.importer import ConfluenceImporter
    from src.telemetry import SanitizedTelemetry

    space_key, default_parent_id, title_prefix = _resolve_env_space_and_parent(cfg, group, args.env)
    conf_url = os.getenv("CONFLUENCE_URL", "").strip()
    conf_api_url = os.getenv("CONFLUENCE_API_URL", "").strip()
    scoped_user = os.getenv("CONFLUENCE_SCOPED_USERNAME", "").strip()
    scoped_token = os.getenv("CONFLUENCE_SCOPED_API_TOKEN", "").strip()
    conf_user = scoped_user or os.getenv("CONFLUENCE_USERNAME", "").strip()
    conf_token = scoped_token or os.getenv("CONFLUENCE_API_TOKEN", "").strip()
    db_put_user = os.getenv("CONFLUENCE_USERNAME", "").strip()
    db_put_token = os.getenv("CONFLUENCE_API_TOKEN", "").strip()

    checkpoint = MigrationCheckpoint(paths["checkpoint"])
    cancel_mgr = CancellationManager()
    telemetry = SanitizedTelemetry()
    tz_name = str(cfg.get("timezone") or "Asia/Tokyo").strip() or "Asia/Tokyo"
    user_mapper = None
    user_map_csv = str(cfg.get("user_mapping_csv") or "").strip()
    if user_map_csv:
        cand_csv = user_map_csv if os.path.isabs(user_map_csv) else os.path.join(proj_dir, user_map_csv)
        if os.path.exists(cand_csv):
            try:
                from src.user_mapper import UserMapper
                user_mapper = UserMapper(cand_csv)
            except Exception as e:
                run_log.warning(f"user_mapping_csv の読み込みをスキップしました ({cand_csv}): {e}")

    triage_overrides: Dict[str, str] = {}
    triage_consolidations: Dict[str, str] = {}
    triage_path = _resolve_group_triage_csv(proj_dir, group, args.group_id, paths=paths)
    if triage_path and os.path.exists(triage_path):
        try:
            triage_overrides, triage_consolidations = load_db_triage_config(triage_path)
        except Exception as e:
            run_log.warning(f"db_triage.csv の読み込みをスキップしました ({triage_path}): {e}")

    # db_triage.csv と new_db_triage.csv を正規化IDでマージして ConfluenceImporter へ渡す
    merged_db_mode_overrides: Dict[str, str] = {}
    for k_id, v_mode in (triage_overrides or {}).items():
        nk = normalize_notion_id(k_id) or k_id
        merged_db_mode_overrides[nk] = v_mode
    for k_id, v_mode in (new_db_triage_modes or {}).items():
        if v_mode and v_mode != "manual":
            nk = normalize_notion_id(k_id) or k_id
            merged_db_mode_overrides[nk] = v_mode

    defaults_cfg_imp = cfg.get("defaults") or {}
    cli_pw = getattr(args, "page_workers", None)
    via_api_page_workers = max(1, int(cli_pw if cli_pw is not None else (defaults_cfg_imp.get("page_workers") or 4)))
    via_api_agg_row_subpages = str(defaults_cfg_imp.get("aggregate_row_subpages", True)).strip().lower() not in ("false", "0", "no")
    via_api_row_sub_max_blocks = int(defaults_cfg_imp.get("row_subpage_max_blocks") or 50)

    importer = ConfluenceImporter(
        url=conf_url,
        username=conf_user,
        token=conf_token,
        space_key=space_key,
        checkpoint=checkpoint,
        cancel_manager=cancel_mgr,
        telemetry=telemetry,
        timezone=tz_name,
        user_mapper=user_mapper,
        title_prefix=title_prefix,
        metadata_template="",
        registry_path=paths["registry"],
        api_url=conf_api_url or None,
        page_workers=via_api_page_workers,
        aggregate_row_subpages=via_api_agg_row_subpages,
        row_subpage_max_blocks=via_api_row_sub_max_blocks,
        db_mode_overrides=merged_db_mode_overrides,
        allow_external_download=True,
        **({"db_put_url": conf_url, "db_put_user": db_put_user, "db_put_token": db_put_token} if (db_put_user and db_put_token and conf_url) else {}),
    )
    extractor = NotionExtractor(notion_token)
    importer.converter.migration_map = importer.migration_map
    converter = importer.converter

    reg_data = load_registry_file(paths["registry"]) if os.path.exists(paths["registry"]) else {"version": 1, "nodes": {}}
    reg_nodes = reg_data.get("nodes") or {}
    prev_nodes = (prev_snapshot or {}).get("nodes") or {}

    # リレーション列のタイトル解決用に registry / snapshot の全ノード・全DB行タイトルを converter へ補完
    if not getattr(converter, "id_to_title_map", None):
        converter.id_to_title_map = {}
    for rn_id, rn_info in reg_nodes.items():
        if isinstance(rn_info, dict) and rn_info.get("title"):
            norm_rn = normalize_notion_id(rn_id) or rn_id
            converter.id_to_title_map.setdefault(rn_id, rn_info["title"])
            converter.id_to_title_map.setdefault(norm_rn, rn_info["title"])
    for pn_id, pn_info in prev_nodes.items():
        if not isinstance(pn_info, dict):
            continue
        if pn_info.get("title"):
            norm_pn = normalize_notion_id(pn_id) or pn_id
            converter.id_to_title_map.setdefault(pn_id, pn_info["title"])
            converter.id_to_title_map.setdefault(norm_pn, pn_info["title"])
        for r_id, r_info in (pn_info.get("rows") or {}).items():
            if isinstance(r_info, dict) and r_info.get("title"):
                norm_r = normalize_notion_id(r_id) or r_id
                converter.id_to_title_map.setdefault(r_id, r_info["title"])
                converter.id_to_title_map.setdefault(norm_r, r_info["title"])

    known_node_ids: Set[str] = set()
    known_node_titles: Set[str] = set()
    known_db_ids: Set[str] = set()
    known_db_titles: Set[str] = set()
    for map_src in (reg_nodes, prev_nodes):
        for k_id, k_info in map_src.items():
            nk = normalize_notion_id(k_id) or str(k_id).replace("-", "").lower()
            if nk:
                known_node_ids.add(nk)
            if isinstance(k_info, dict):
                kt = str(k_info.get("title") or "").strip()
                if kt:
                    known_node_titles.add(kt)
                if k_info.get("node_type") == "database":
                    if nk:
                        known_db_ids.add(nk)
                    if kt:
                        known_db_titles.add(kt)
    for added in api_delta.added_pages:
        a_id = normalize_notion_id(added.get("notion_id") or "")
        a_title = str(added.get("title") or "").strip()
        if a_id:
            known_node_ids.add(a_id)
            if a_title:
                converter.id_to_title_map.setdefault(a_id, a_title)
        if a_title:
            known_node_titles.add(a_title)

    warnings_list: List[str] = []
    errors_count = 0
    created_nodes: List[Dict[str, Any]] = []
    transferred_map: Dict[str, Dict[str, Any]] = {}
    updated_page_nodes_for_snap: List[Any] = []
    created_db_nodes_for_snap: List[Any] = []
    updated_db_nodes_for_snap: List[Any] = []
    applied_new_db_ids: List[str] = list(cache_meta.get("applied_new_db_ids") or [])
    rpt_manual_csv_dbs: List[Dict[str, Any]] = []
    rpt_manual_new_dbs: List[Dict[str, Any]] = []
    rpt_top_level_items: List[Dict[str, Any]] = []
    rpt_failed_items: List[Dict[str, Any]] = []
    rpt_unregistered_dbs: List[Dict[str, Any]] = []
    rpt_auto_db_puts: List[Dict[str, Any]] = []
    rpt_auto_updated_pages: List[Dict[str, Any]] = []
    rpt_auto_created_pages: List[Dict[str, Any]] = []
    rpt_auto_created_dbs: List[Dict[str, Any]] = []

    def _resolve_consolidation_root(nid: str) -> str:
        cur = nid
        seen = {cur}
        while cur in triage_consolidations and triage_consolidations[cur] not in seen:
            cur = triage_consolidations[cur]
            seen.add(cur)
        return cur

    target_to_sources: Dict[str, List[str]] = {}
    for src_nid in triage_consolidations:
        root_tgt = _resolve_consolidation_root(src_nid)
        if root_tgt != src_nid:
            target_to_sources.setdefault(root_tgt, [])
            if src_nid not in target_to_sources[root_tgt]:
                target_to_sources[root_tgt].append(src_nid)

    def _to_uuid(nid: str) -> str:
        return f"{nid[:8]}-{nid[8:12]}-{nid[12:16]}-{nid[16:20]}-{nid[20:]}" if len(nid) == 32 else nid

    project_space_keys: List[str] = [s for s in [space_key] if s]
    try:
        for g_row in load_groups(proj_dir):
            g_sp, _, _ = _resolve_env_space_and_parent(cfg, g_row, args.env)
            if g_sp and g_sp not in project_space_keys:
                project_space_keys.append(g_sp)
    except Exception:
        pass

    # 1. 変更ページ・新規ページ・新規DBを並列抽出し、import_tree() の統一並列パイプライン (Pass 1 + View解析 + Pass 2) で処理
    #    ※ 既存DB本体（row_delta_dbs）は再作成回避のため import_tree() には入れず、後続ステップで PUT / 差分CSV 処理する。
    import concurrent.futures as _cf
    import threading as _th

    created_conf_by_nid: Dict[str, str] = {}
    notion_parent_cache: Dict[str, str] = {}
    notion_parent_lock = _th.Lock()

    def _lookup_conf_id_local(cand_id: str) -> str:
        raw_c = str(cand_id or "").strip()
        if not raw_c:
            return ""
        norm_c = normalize_notion_id(raw_c) or raw_c
        uuid_c = _to_uuid(norm_c)
        for k in (norm_c, raw_c, uuid_c):
            if k in created_conf_by_nid and created_conf_by_nid[k]:
                return str(created_conf_by_nid[k]).strip()
        for k in (norm_c, raw_c, uuid_c):
            ent = reg_nodes.get(k)
            if isinstance(ent, dict):
                cid_v = str(ent.get("confluence_id") or "").strip()
                if cid_v:
                    return cid_v
        return ""

    def _fetch_notion_parent_id(cand_id: str) -> str:
        norm_c = normalize_notion_id(cand_id) or str(cand_id or "").strip()
        if not norm_c:
            return ""
        with notion_parent_lock:
            if norm_c in notion_parent_cache:
                return notion_parent_cache[norm_c]
        uuid_c = _to_uuid(norm_c)
        found_pid = ""
        notion_cli = getattr(extractor, "notion", None)
        if notion_cli is not None:
            for getter in (
                lambda: notion_cli.blocks.retrieve(block_id=uuid_c),
                lambda: notion_cli.pages.retrieve(page_id=uuid_c),
                lambda: notion_cli.databases.retrieve(database_id=uuid_c),
            ):
                try:
                    obj = getter() or {}
                    p_obj = obj.get("parent") if isinstance(obj, dict) else None
                    if isinstance(p_obj, dict):
                        p_type = str(p_obj.get("type") or "")
                        raw_p = str(p_obj.get(p_type) or "").strip() if p_type in ("page_id", "database_id", "block_id") else ""
                        if raw_p:
                            found_pid = normalize_notion_id(raw_p) or raw_p
                            break
                except Exception:
                    continue
        with notion_parent_lock:
            notion_parent_cache[norm_c] = found_pid
        return found_pid

    def _resolve_parent_confluence_id(raw_pid: str, fallback_node_id: str = "") -> Optional[str]:
        """Notion の親ID (block_id / page_id / database_id) から Confluence 親IDを解決する。"""
        start_id = str(raw_pid or "").strip() or str(fallback_node_id or "").strip()
        cur = start_id
        visited: Set[str] = set()
        for _ in range(10):
            if not cur:
                break
            norm_cur = normalize_notion_id(cur) or cur
            if norm_cur in visited:
                break
            visited.add(norm_cur)
            if cur != fallback_node_id or not raw_pid:
                if norm_cur != (normalize_notion_id(fallback_node_id) or fallback_node_id):
                    hit = _lookup_conf_id_local(norm_cur)
                    if hit:
                        return hit
            cur = _fetch_notion_parent_id(norm_cur)
        return default_parent_id or None

    # 抽出タスクの構築
    extract_tasks: List[Dict[str, Any]] = []
    manual_new_db_nids: Set[str] = set()
    for raw_nid in api_delta.modified_page_ids:
        norm_nid = normalize_notion_id(raw_nid) or raw_nid
        p_uuid = _to_uuid(norm_nid)
        reg_ent = reg_nodes.get(norm_nid) or reg_nodes.get(raw_nid) or reg_nodes.get(p_uuid)
        if isinstance(reg_ent, dict):
            if reg_ent.get("node_type") == "database":
                run_log.info(f"[Step 2/4] 更新スキップ (databaseノード): {norm_nid}")
                continue
            if reg_ent.get("confluence_id") and (reg_ent.get("aggregated_anchor") or reg_ent.get("aggregated_page_title")):
                run_log.info(f"[Step 2/4] 更新スキップ (集約ページ内メンバー: 後続DB行同期で処理): {norm_nid}")
                continue
        extract_tasks.append({
            "kind": "modified_page",
            "nid": norm_nid,
            "uuid": p_uuid,
            "parent_notion_id": "",
            "title_hint": "",
            "reg_ent": reg_ent if isinstance(reg_ent, dict) else None,
        })

    for added in api_delta.added_pages:
        raw_nid = str(added.get("notion_id") or "").strip()
        norm_nid = normalize_notion_id(raw_nid) or raw_nid
        if not norm_nid:
            continue
        extract_tasks.append({
            "kind": "added_page",
            "nid": norm_nid,
            "uuid": _to_uuid(norm_nid),
            "parent_notion_id": str(added.get("parent_notion_id") or "").strip(),
            "title_hint": str(added.get("title") or "").strip(),
            "reg_ent": None,
        })

    for ndb in api_delta.new_databases:
        raw_nid = str(ndb.get("notion_id") or "").strip()
        norm_nid = normalize_notion_id(raw_nid) or raw_nid
        db_title_hint = str(ndb.get("title") or "Untitled Database").strip()
        if not norm_nid:
            continue
        p_uuid = _to_uuid(norm_nid)
        already_cp_info = None
        if hasattr(checkpoint, "is_pass1_done"):
            for cand_k in (norm_nid, p_uuid):
                if checkpoint.is_pass1_done(cand_k):
                    already_cp_info = checkpoint.get_node_info(cand_k) or {}
                    break
        if (
            _is_already_migrated_db(norm_nid)
            or str((reg_nodes.get(norm_nid) or {}).get("confluence_id") or "").strip()
            or (isinstance(already_cp_info, dict) and str(already_cp_info.get("confluence_id") or "").strip())
        ):
            run_log.info(f"[Step 2/4] 新規DBスキップ (既に登録/作成済み): [{db_title_hint}] ({norm_nid})")
            continue
        raw_triage_mode = new_db_triage_modes.get(norm_nid)
        if raw_triage_mode in NEW_DB_AUTO_CREATE_MODES or raw_triage_mode == "skip":
            eff_mode = raw_triage_mode
        else:
            eff_mode = (triage_overrides.get(norm_nid) or raw_triage_mode or "manual").strip().lower()
        if eff_mode == "skip":
            run_log.info(f"[Step 2/4] 新規DBスキップ (triage=skip): [{db_title_hint}] ({norm_nid})")
            continue
        if eff_mode not in NEW_DB_AUTO_CREATE_MODES:
            manual_new_db_nids.add(norm_nid)
            warnings_list.append(f"New database requires manual post-export migration: [{db_title_hint}] ({norm_nid})")
            rpt_manual_new_dbs.append({
                "title": db_title_hint,
                "notion_id": norm_nid,
                "parent_notion_id": str(ndb.get("parent_notion_id") or ""),
                "url": str(ndb.get("url") or ""),
            })
            continue
        importer.db_mode_overrides[norm_nid] = eff_mode
        importer.db_mode_overrides[p_uuid] = eff_mode
        extract_tasks.append({
            "kind": "new_db",
            "nid": norm_nid,
            "uuid": p_uuid,
            "parent_notion_id": str(ndb.get("parent_notion_id") or "").strip(),
            "title_hint": db_title_hint,
            "mode": eff_mode,
            "reg_ent": None,
        })

    # Notion API から並列抽出（共有レートリミッタ 0.35s 間隔 + 429 共有クールダウン + クライアント確実クローズ）
    extracted_meta_by_nid: Dict[str, Tuple[Dict[str, Any], Any]] = {}
    if extract_tasks:
        from src.extractor import NotionRateLimiter

        extract_workers = min(4, via_api_page_workers, len(extract_tasks))
        run_log.info(
            f"[Step 2/4] 差分ノード並列抽出開始: 合計 {len(extract_tasks)} 件 "
            f"(workers={extract_workers}, page_workers={via_api_page_workers})"
        )
        shared_notion_limiter = NotionRateLimiter(min_interval=0.35) if extract_workers > 1 else None
        ext_list_lock = _th.Lock()
        created_worker_exts: List[Any] = []
        ext_tls = _th.local()

        def _get_worker_ext():
            if extract_workers <= 1:
                return extractor
            w_ext = getattr(ext_tls, "ext", None)
            if w_ext is None:
                try:
                    w_ext = NotionExtractor(notion_token, rate_limiter=shared_notion_limiter)
                except TypeError:
                    w_ext = NotionExtractor(notion_token)
                ext_tls.ext = w_ext
                with ext_list_lock:
                    created_worker_exts.append(w_ext)
            return w_ext

        def _extract_one(task: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[Any], Optional[Exception]]:
            nid_t = task["nid"]
            try:
                prefetched = prefetched_delta_pages.pop(nid_t, None)
                if prefetched is not None and task["kind"] in ("modified_page", "added_page"):
                    node_obj = prefetched
                else:
                    w_ext = _get_worker_ext()
                    if shared_notion_limiter is not None and getattr(w_ext, "rate_limiter", None) is None:
                        shared_notion_limiter.wait()
                    if task["kind"] == "new_db":
                        node_obj = w_ext._extract_database(task["uuid"])
                    else:
                        node_obj = w_ext.extract_single_page(task["uuid"])
                mark_unresolved_external_references(
                    node_obj,
                    extra_known_node_ids=known_node_ids,
                    extra_known_node_titles=known_node_titles,
                    extra_known_db_ids=known_db_ids,
                    extra_known_db_titles=known_db_titles,
                )
                return task, node_obj, None
            except Exception as exc:
                return task, None, exc

        def _record_extract_result(task: Dict[str, Any], node_obj: Optional[Any], exc: Optional[Exception]) -> None:
            nonlocal errors_count
            if exc is not None or node_obj is None:
                errors_count += 1
                kind_lbl = {"modified_page": "update_page", "added_page": "create_page", "new_db": "create_db"}[task["kind"]]
                err_msg = f"Failed API extract for {task['kind']} {task['nid']} ({task['title_hint']}): {exc}"
                warnings_list.append(err_msg)
                rpt_failed_items.append({"kind": kind_lbl, "title": task["title_hint"], "notion_id": task["nid"], "error": str(exc)})
                run_log.error(f"[Step 2/4] {err_msg}")
                return
            extracted_meta_by_nid[task["nid"]] = (task, node_obj)

        t_ext0 = time.monotonic()
        done_ext = 0
        last_ext_prog = t_ext0
        try:
            if extract_workers > 1:
                with _cf.ThreadPoolExecutor(max_workers=extract_workers) as pool:
                    futs = [pool.submit(_extract_one, t) for t in extract_tasks]
                    for fut in _cf.as_completed(futs):
                        t_item, n_obj, err_obj = fut.result()
                        _record_extract_result(t_item, n_obj, err_obj)
                        done_ext += 1
                        now_e = time.monotonic()
                        if done_ext % 10 == 0 or (now_e - last_ext_prog >= 5.0 and done_ext < len(extract_tasks)):
                            last_ext_prog = now_e
                            run_log.info(f"[Step 2/4] 抽出進捗: {done_ext}/{len(extract_tasks)} ({done_ext / len(extract_tasks) * 100:.1f}%) | 経過={now_e - t_ext0:.1f}s")
            else:
                for t in extract_tasks:
                    t_item, n_obj, err_obj = _extract_one(t)
                    _record_extract_result(t_item, n_obj, err_obj)
        finally:
            with ext_list_lock:
                to_close_exts = list(created_worker_exts)
                created_worker_exts.clear()
            for w_ext in to_close_exts:
                close_fn = getattr(w_ext, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
        run_log.info(f"[Step 2/4] 差分ノード抽出完了: 成功={len(extracted_meta_by_nid)}/{len(extract_tasks)} 件, 経過={time.monotonic() - t_ext0:.1f}s")

    # 抽出済みノードで virtual_root を構築（親子ネストにより import_tree() の並列スケジューラと親子順を両立）
    # ※ 別DB行配下に再帰抽出された重複/既存/manual DB を除去し、二重作成や暗黙ネイティブ作成を防止
    def _prune_nested_duplicate_or_manual_dbs(root_obj: Any, owner_nid: str) -> None:
        cur_children = getattr(root_obj, "children", None)
        if not cur_children:
            return
        kept: List[Any] = []
        for ch in cur_children:
            ch_nid = normalize_notion_id(getattr(ch, "id", "") or "") or str(getattr(ch, "id", "") or "")
            if getattr(ch, "node_type", "") == "database" and ch_nid:
                if ch_nid in extracted_meta_by_nid and ch_nid != owner_nid:
                    run_log.info(f"[Step 2/4] 親ノード配下の重複新規DBを除外 (独立タスク側で処理): [{getattr(ch, 'title', '')}] ({ch_nid})")
                    continue
                if ch_nid in manual_new_db_nids:
                    run_log.info(f"[Step 2/4] 親ノード配下の manual 指定新規DBを除外 (暗黙ネイティブ作成防止): [{getattr(ch, 'title', '')}] ({ch_nid})")
                    continue
                reg_ch = reg_nodes.get(ch_nid) or reg_nodes.get(_to_uuid(ch_nid))
                if isinstance(reg_ch, dict) and str(reg_ch.get("confluence_id") or "").strip():
                    run_log.info(f"[Step 2/4] 親ノード配下の登録済みDBを除外: [{getattr(ch, 'title', '')}] ({ch_nid} -> {reg_ch.get('confluence_id')})")
                    continue
            _prune_nested_duplicate_or_manual_dbs(ch, owner_nid)
            kept.append(ch)
        root_obj.children = kept

    for nid_k, (_t, node_obj) in extracted_meta_by_nid.items():
        _prune_nested_duplicate_or_manual_dbs(node_obj, nid_k)

    top_sub_roots: List[Any] = []
    node_objs_by_nid: Dict[str, Any] = {nid_k: pair[1] for nid_k, pair in extracted_meta_by_nid.items()}
    top_level_flagged_nids: Set[str] = set()

    for nid_k, (task, node_obj) in extracted_meta_by_nid.items():
        if task["kind"] == "modified_page":
            reg_ent = task["reg_ent"]
            existing_cid = str((reg_ent or {}).get("confluence_id") or "").strip() if isinstance(reg_ent, dict) else ""
            if existing_cid:
                node_obj._existing_confluence_id = existing_cid
                node_obj._existing_reg_entry = reg_ent
            node_obj._overwrite_override = True
            node_obj._resolved_parent_id = default_parent_id or None
            top_sub_roots.append(node_obj)
        else:
            node_obj._overwrite_override = False
            raw_pid = task["parent_notion_id"]
            norm_pid = normalize_notion_id(raw_pid) or raw_pid
            if norm_pid and norm_pid in node_objs_by_nid and norm_pid != nid_k:
                parent_obj = node_objs_by_nid[norm_pid]
                # 循環参照および database ノード直下への非行ノード誤ネストを防止
                _has_cycle = False
                _cur_anc = norm_pid
                _seen_anc: Set[str] = {nid_k}
                while _cur_anc in node_objs_by_nid:
                    if _cur_anc in _seen_anc:
                        _has_cycle = True
                        break
                    _seen_anc.add(_cur_anc)
                    _anc_task = extracted_meta_by_nid[_cur_anc][0]
                    _cur_anc = normalize_notion_id(_anc_task.get("parent_notion_id") or "") or ""
                if not _has_cycle and getattr(parent_obj, "node_type", "") != "database":
                    # 同一バッチで作成される親ノード配下にネスト（親枠作成→子作成を保証）
                    cur_children = list(getattr(parent_obj, "children", None) or [])
                    if not any((normalize_notion_id(getattr(c, "id", "")) or "") == nid_k for c in cur_children):
                        cur_children.append(node_obj)
                        parent_obj.children = cur_children
                    continue
            target_parent = _resolve_parent_confluence_id(raw_pid, fallback_node_id=nid_k)
            node_obj._resolved_parent_id = target_parent
            if not target_parent:
                top_level_flagged_nids.add(nid_k)
                run_log.warning(
                    f"[Step 2/4] 新規{task['kind']} [{node_obj.title}] ({nid_k}) の親ページを特定できないためスペース最上位に配置します (parent_notion_id={raw_pid or '空'})"
                )
            top_sub_roots.append(node_obj)

    if top_sub_roots:
        virtual_root = PageNode(
            id="__via_api_delta__",
            title="__via_api_delta__",
            node_type="page",
            children=top_sub_roots,
        )
        virtual_root._is_virtual_container = True
        virtual_root._parallel_sub_roots = True
        virtual_root._continue_on_sub_root_error = True

        run_log.info(
            f"[Step 2/4] import_tree() 統一並列転送開始: ルート={len(top_sub_roots)} 件 "
            f"(全抽出={len(extracted_meta_by_nid)} 件, page_workers={via_api_page_workers}, Pass 1 + View解析 + Pass 2)"
        )
        prev_err_n = len(getattr(telemetry, "errors", []) or [])
        prev_warn_n = len(getattr(telemetry, "warnings", []) or [])
        try:
            importer.import_tree(virtual_root, parent_id=default_parent_id or None, overwrite=False)
        except Exception as tree_err:
            errors_count += 1
            err_msg = f"import_tree() failed during --via-api: {tree_err}"
            warnings_list.append(err_msg)
            rpt_failed_items.append({"kind": "import_tree", "notion_id": "__via_api_delta__", "error": str(tree_err)})
            run_log.error(f"[Step 2/4] {err_msg}")
        finally:
            cur_errs = (getattr(telemetry, "errors", []) or [])[prev_err_n:]
            cur_warns = (getattr(telemetry, "warnings", []) or [])[prev_warn_n:]
            for te in cur_errs:
                warnings_list.append(str(te))
                run_log.error(f"[Step 2/4] Telemetry Error: {te}")
            for tw in cur_warns:
                warnings_list.append(str(tw))
                run_log.warning(f"[Step 2/4] Telemetry Warning: {tw}")

        for p1_err in (getattr(importer, "pass1_errors", None) or []):
            errors_count += 1
            rpt_failed_items.append({
                "kind": "pass1",
                "title": str(p1_err.get("title") or ""),
                "notion_id": str(p1_err.get("node_id") or ""),
                "error": str(p1_err.get("error") or ""),
            })
        for p2_err in (getattr(importer, "pass2_errors", None) or []):
            errors_count += 1
            rpt_failed_items.append({
                "kind": "pass2",
                "title": str(p2_err.get("title") or ""),
                "notion_id": str(p2_err.get("node_id") or ""),
                "error": str(p2_err.get("error") or ""),
            })

        # import_tree() 内の save_registry() が書いた unresolved_references / 子ノード等を取り込むため再ロードしてマージ
        if paths.get("registry") and os.path.exists(paths["registry"]):
            try:
                disk_reg = load_registry_file(paths["registry"])
                if isinstance(disk_reg, dict):
                    disk_nodes = disk_reg.get("nodes") or {}
                    merged_nodes = dict(reg_nodes)
                    merged_nodes.update(disk_nodes)
                    reg_data = disk_reg
                    reg_nodes = merged_nodes
            except Exception:
                pass

        # 結果を reg_nodes / created_nodes / レポート / スナップショット用に集計
        mig_map_after = getattr(importer, "migration_map", None) or {}
        for nid_k, (task, node_obj) in extracted_meta_by_nid.items():
            minfo = mig_map_after.get(node_obj.id) or mig_map_after.get(nid_k) or mig_map_after.get(task["uuid"])
            if not (isinstance(minfo, dict) and str(minfo.get("confluence_id") or "").strip()):
                continue
            cid_s = str(minfo["confluence_id"]).strip()
            reg_nodes[nid_k] = dict(minfo)
            transferred_map[nid_k] = dict(minfo)
            created_conf_by_nid[nid_k] = cid_s
            if task["kind"] == "modified_page":
                updated_page_nodes_for_snap.append(node_obj)
                u_title = str(minfo.get("title") or node_obj.title)
                rpt_auto_updated_pages.append({
                    "title": u_title,
                    "notion_id": nid_k,
                    "confluence_id": cid_s,
                    "url": str(minfo.get("url") or ""),
                })
                run_log.info(f"[Step 2/4] 更新完了: [{u_title}] ({nid_k} -> {cid_s})")
            elif task["kind"] == "added_page":
                updated_page_nodes_for_snap.append(node_obj)
                a_title = str(minfo.get("title") or node_obj.title)
                created_nodes.append({
                    "notion_id": nid_k,
                    "confluence_id": cid_s,
                    "title": a_title,
                    "node_type": str(minfo.get("node_type") or "page"),
                    "url": str(minfo.get("url") or ""),
                })
                rpt_auto_created_pages.append({
                    "title": a_title,
                    "notion_id": nid_k,
                    "confluence_id": cid_s,
                    "parent_id": str(getattr(node_obj, "_resolved_parent_id", "") or ""),
                    "url": str(minfo.get("url") or ""),
                })
                run_log.info(f"[Step 2/4] 新規ページ作成完了: [{a_title}] ({nid_k} -> {cid_s})")
                if nid_k in top_level_flagged_nids:
                    rpt_top_level_items.append({
                        "node_type": "page",
                        "title": a_title,
                        "notion_id": nid_k,
                        "confluence_id": cid_s,
                        "parent_notion_id": task["parent_notion_id"],
                        "url": str(minfo.get("url") or ""),
                    })
            elif task["kind"] == "new_db":
                created_db_nodes_for_snap.append(node_obj)
                if nid_k not in applied_new_db_ids:
                    applied_new_db_ids.append(nid_k)
                known_db_ids.add(nid_k)
                known_node_ids.add(nid_k)
                if node_obj.title:
                    known_db_titles.add(node_obj.title)
                    known_node_titles.add(node_obj.title)
                d_title = str(minfo.get("title") or node_obj.title)
                created_nodes.append({
                    "notion_id": nid_k,
                    "confluence_id": cid_s,
                    "title": d_title,
                    "node_type": str(minfo.get("node_type") or "database"),
                    "url": str(minfo.get("url") or ""),
                })
                rpt_auto_created_dbs.append({
                    "title": d_title,
                    "notion_id": nid_k,
                    "confluence_id": cid_s,
                    "mode": str(task.get("mode") or ""),
                    "parent_id": str(getattr(node_obj, "_resolved_parent_id", "") or ""),
                    "url": str(minfo.get("url") or ""),
                })
                run_log.info(f"[Step 2/4] 新規DB作成完了: [{d_title}] ({nid_k} -> {cid_s}, mode={task.get('mode') or ''})")
                if nid_k in top_level_flagged_nids:
                    rpt_top_level_items.append({
                        "node_type": str(minfo.get("node_type") or "database"),
                        "title": str(minfo.get("title") or node_obj.title),
                        "notion_id": nid_k,
                        "confluence_id": cid_s,
                        "parent_notion_id": task["parent_notion_id"],
                        "url": str(minfo.get("url") or ""),
                    })
        reg_data["nodes"] = reg_nodes
        save_registry_file(paths["registry"], reg_data)
        run_log.info(
            f"[Step 2/4] import_tree() 統一並列転送完了: "
            f"更新ページ={len(rpt_auto_updated_pages)}, 新規ページ={len(rpt_auto_created_pages)}, "
            f"新規DB={len(rpt_auto_created_dbs)}"
        )

    # 2. 既存DBの行追加・更新を Confluence Databases v2 PUT で反映（DB再作成はリスクが高いため行わず、失敗時は差分CSV添付＋案内へフォールバック）
    raw_row_delta_dbs = sorted(
        set(api_delta.modified_db_row_ids_by_db.keys()) | set(api_delta.added_db_row_ids_by_db.keys())
    )
    row_delta_dbs: List[str] = []
    for raw_db_id in raw_row_delta_dbs:
        if triage_overrides.get(raw_db_id) == "skip":
            run_log.info(f"[Step 3/4] スキップ (db_triage=skip): {raw_db_id}")
            continue
        eff_db_id = _resolve_consolidation_root(raw_db_id)
        if triage_overrides.get(eff_db_id) == "skip":
            run_log.info(f"[Step 3/4] スキップ (統合先 db_triage=skip): {raw_db_id} -> {eff_db_id}")
            continue
        if eff_db_id not in row_delta_dbs:
            row_delta_dbs.append(eff_db_id)

    run_ts = time.strftime("%Y%m%d_%H%M%S")
    via_api_reports_dir = os.path.join(paths["runs_dir"], f"{run_ts}_{args.group_id}_{phase}_via_api")
    if row_delta_dbs:
        run_log.info(f"[Step 3/4] 既存DB 行差分更新開始: 対象 {len(row_delta_dbs)} DB")
    for idx, db_id in enumerate(row_delta_dbs, start=1):
        db_conf_id = str((reg_nodes.get(db_id) or {}).get("confluence_id") or "").strip()
        if not db_conf_id:
            w = f"Database [{db_id}] has row changes but no confluence_id in registry."
            warnings_list.append(w)
            rpt_unregistered_dbs.append({"notion_id": db_id, "reason": "registry.json に confluence_id 未登録"})
            run_log.warning(f"[Step 3/4] [{idx}/{len(row_delta_dbs)}] スキップ: {w}")
            continue
        agg_summary_txt = ""
        try:
            db_uuid = _to_uuid(db_id)
            consolidated_srcs = target_to_sources.get(db_id, [])
            db_node = extractor.extract_database_rows_for_delta(db_uuid)

            changed_row_ids: List[str] = []
            for src_or_tgt in [db_id, *consolidated_srcs]:
                changed_row_ids.extend(api_delta.added_db_row_ids_by_db.get(src_or_tgt, []))
                changed_row_ids.extend(api_delta.modified_db_row_ids_by_db.get(src_or_tgt, []))
            cur_db_url = str((reg_nodes.get(db_id) or {}).get("url") or f"{conf_url.rstrip('/')}/spaces/{space_key}/database/{db_conf_id}")
            if changed_row_ids:
                body_sync_st = sync_db_row_bodies_for_delta(
                    extractor=extractor,
                    importer=importer,
                    converter=converter,
                    db_id=db_id,
                    db_node=db_node,
                    changed_row_ids=changed_row_ids,
                    reg_nodes=reg_nodes,
                    space_key=space_key,
                    db_conf_id=db_conf_id,
                    db_url=cur_db_url,
                    default_parent_id=default_parent_id or None,
                    triage_mode=triage_overrides.get(db_id),
                    known_node_ids=known_node_ids,
                    known_node_titles=known_node_titles,
                    known_db_ids=known_db_ids,
                    known_db_titles=known_db_titles,
                    manual_skip_db_ids=manual_new_db_nids,
                )
                if any(body_sync_st.values()):
                    reg_data["nodes"] = reg_nodes
                    save_registry_file(paths["registry"], reg_data)
                    if body_sync_st.get("agg_created"):
                        db_reg_now = reg_nodes.get(db_id) or {}
                        agg_cid = str(db_reg_now.get("aggregated_detail_page_id") or "").strip()
                        if agg_cid:
                            created_nodes.append({
                                "notion_id": f"{db_id}__details",
                                "confluence_id": agg_cid,
                                "title": str(db_reg_now.get("aggregated_detail_page_title") or f"{db_node.title} - 詳細ページ一覧"),
                                "node_type": "page",
                                "url": str(db_reg_now.get("aggregated_detail_page_url") or ""),
                            })
                    agg_summary_txt = (
                        f"individual={body_sync_st['individual_synced']}, "
                        f"agg={body_sync_st['agg_replaced']}置換/{body_sync_st['agg_appended']}追記, "
                        f"subpages={body_sync_st.get('subpages_updated', 0)}更新/{body_sync_st.get('subpages_created', 0)}作成"
                    )
                    run_log.info(
                        f"[Step 3/4] [{idx}/{len(row_delta_dbs)}] DB行本文同期 [{db_node.title}]: {agg_summary_txt}"
                    )

            prev_rows = (prev_nodes.get(db_id) or {}).get("rows") or {}
            rd = DatabaseRowDelta(
                db_id=db_id,
                db_title=db_node.title,
                schema_changed=False,
                added_row_ids=api_delta.added_db_row_ids_by_db.get(db_id, []),
                modified_row_ids=api_delta.modified_db_row_ids_by_db.get(db_id, []),
            )
            db_reg_entry_now = reg_nodes.get(db_id) or {}
            db_mode_now = (triage_overrides.get(db_id) or "").strip().lower()
            is_static_table_db = (
                db_mode_now == "static_table"
                or (
                    db_reg_entry_now.get("node_type") == "page"
                    and db_mode_now not in ("csv_only", "skip", "consolidate", "individual")
                    and str(db_reg_entry_now.get("migration_mode") or "").lower() != "csv_only"
                )
            )
            if is_static_table_db:
                run_log.info(
                    f"[Step 3/4] [{idx}/{len(row_delta_dbs)}] static_table DBページ本体更新中: "
                    f"[{db_node.title}] ({db_id} -> {db_conf_id})"
                )
                ok, info = update_static_table_page_body(
                    client=importer.client,
                    converter=converter,
                    db_node=db_node,
                    db_page_id=db_conf_id,
                    reg_nodes=reg_nodes,
                    space_key=space_key,
                )
                if ok:
                    info = {"added": len(rd.added_row_ids), "updated": len(rd.modified_row_ids), **info}
            elif consolidated_srcs:
                src_nodes = [extractor.extract_database_rows_for_delta(_to_uuid(s)) for s in consolidated_srcs]
                tmp_container = PageNode(
                    id="__consolidate_delta__",
                    title="__consolidate_delta__",
                    node_type="page",
                    children=[db_node, *src_nodes],
                )
                apply_db_consolidations(tmp_container, {s: db_id for s in consolidated_srcs})
                merged_added: List[str] = []
                merged_mod: List[str] = []
                for src_or_tgt in [db_id, *consolidated_srcs]:
                    merged_added.extend(api_delta.added_db_row_ids_by_db.get(src_or_tgt, []))
                    merged_mod.extend(api_delta.modified_db_row_ids_by_db.get(src_or_tgt, []))
                rd = DatabaseRowDelta(
                    db_id=db_id,
                    db_title=db_node.title,
                    schema_changed=False,
                    added_row_ids=list(dict.fromkeys(merged_added)),
                    modified_row_ids=list(dict.fromkeys(merged_mod)),
                )
                run_log.info(
                    f"[Step 3/4] [{idx}/{len(row_delta_dbs)}] consolidate統合先DBは自動再作成せず差分CSV案内へ切り替えます: "
                    f"[{db_node.title}] ({db_id} <- {len(consolidated_srcs)} 統合元DB, 現ID={db_conf_id})"
                )
                ok, info = False, {"reason": "consolidated_merge_no_recreate"}
            else:
                run_log.info(f"[Step 3/4] [{idx}/{len(row_delta_dbs)}] DB行差分更新中: [{db_node.title}] ({db_id} -> {db_conf_id})")
                ok, info = apply_database_row_level_delta(
                    client=importer.client,
                    converter=converter,
                    db_node=db_node,
                    db_conf_id=db_conf_id,
                    row_delta=rd,
                    prev_snapshot_rows=prev_rows,
                )

            if ok:
                updated_db_nodes_for_snap.append(db_node)
                rpt_auto_db_puts.append({
                    "title": db_node.title,
                    "notion_id": db_id,
                    "confluence_id": db_conf_id,
                    "added": info.get("added", 0),
                    "updated": info.get("updated", 0),
                    "agg_summary": agg_summary_txt,
                })
                run_log.info(
                    f"[Step 3/4] [{idx}/{len(row_delta_dbs)}] DB行差分更新完了 [{db_node.title}]: "
                    f"add={info.get('added', 0)}, update={info.get('updated', 0)}"
                )
            else:
                reason = str(info.get("reason") or "unknown")
                db_reg_entry = reg_nodes.get(db_id) or {}
                agg_pid_str = str(db_reg_entry.get("aggregated_detail_page_id") or "").strip()
                target_notice_pid = (
                    str(db_reg_entry.get("wrapper_page_id") or "").strip()
                    or agg_pid_str
                    or str(default_parent_id or "").strip()
                    or None
                )
                proj_id_arg = str(getattr(args, "project_id", "") or "<project_id>")
                redo_cmd = f"python project.py redo-subtree {proj_id_arg} {args.group_id} --env {args.env} --subtree-id {db_id} --apply"
                run_log.warning(
                    f"[Step 3/4] [{idx}/{len(row_delta_dbs)}] DB再作成はスキップし、既存DBを維持して差分CSV添付・案内へ切り替えます "
                    f"[{db_node.title}] ({db_id}): {reason}"
                )
                fb_st = apply_zip_db_delta_without_recreate(
                    client=importer.client,
                    importer=importer,
                    converter=converter,
                    db_node=db_node,
                    db_conf_id=db_conf_id,
                    db_url=cur_db_url,
                    row_delta=rd,
                    plan=None,
                    reg_nodes=reg_nodes,
                    space_key=space_key,
                    target_notice_page_id=target_notice_pid,
                    triage_mode=(triage_overrides.get(db_id) or ("aggregated" if agg_pid_str else None)),
                    prev_snapshot_rows=prev_rows,
                    reports_dir=via_api_reports_dir,
                    redo_hint_cmd=redo_cmd,
                )
                reg_data["nodes"] = reg_nodes
                save_registry_file(paths["registry"], reg_data)
                w = (
                    f"DB [{db_node.title}] ({db_id}) kept without recreate (reason={reason}); "
                    f"delta CSV rows={fb_st.get('csv_rows', 0)}, uploaded={fb_st.get('csv_uploaded', False)}. "
                    f"Recreate manually if needed: {redo_cmd}"
                )
                warnings_list.append(w)
                rpt_manual_csv_dbs.append({
                    "title": db_node.title,
                    "notion_id": db_id,
                    "db_url": cur_db_url,
                    "reason": reason,
                    "csv_rows": fb_st.get("csv_rows", 0),
                    "csv_path": fb_st.get("csv_path", ""),
                    "csv_uploaded": bool(fb_st.get("csv_uploaded", False)),
                    "notice_page_id": target_notice_pid or "",
                    "agg_summary": agg_summary_txt,
                    "redo_cmd": redo_cmd,
                })
                run_log.info(
                    f"[Step 3/4] [{idx}/{len(row_delta_dbs)}] 既存DB維持・差分CSV出力完了 [{db_node.title}]: "
                    f"CSV={fb_st.get('csv_rows', 0)}行 (添付={'OK' if fb_st.get('csv_uploaded') else 'スキップ/未添付'})"
                )
        except Exception as e:
            errors_count += 1
            err_msg = f"Failed API DB row delta for {db_id}: {e}"
            warnings_list.append(err_msg)
            rpt_failed_items.append({"kind": "db_row_delta", "notion_id": db_id, "error": str(e)})
            run_log.error(f"[Step 3/4] [{idx}/{len(row_delta_dbs)}] {err_msg}")

    # スナップショットへ今回反映分をマージ保存（繰り返し実行・phase pre -> final 連携用）
    if updated_page_nodes_for_snap or created_db_nodes_for_snap or updated_db_nodes_for_snap:
        try:
            merged_snap = merge_via_api_updates_into_snapshot(
                prev_snapshot,
                updated_page_nodes=updated_page_nodes_for_snap,
                created_db_nodes=created_db_nodes_for_snap,
                updated_db_nodes=updated_db_nodes_for_snap,
                registry_nodes=reg_nodes,
                group_id=args.group_id,
            )
            save_snapshot(paths["snapshot"], merged_snap)
            run_log.info(
                f"📸 スナップショットを更新しました: {paths['snapshot']} "
                f"(ページ={len(updated_page_nodes_for_snap)}, 新規DB={len(created_db_nodes_for_snap)}, "
                f"更新DB={len(updated_db_nodes_for_snap)})"
            )
        except Exception as e:
            run_log.warning(f"スナップショット更新に失敗しました: {e}")

    # 差分キャッシュへ適用状況を保存
    try:
        save_api_delta_cache(
            cache_path,
            api_delta,
            group_id=args.group_id,
            env=args.env,
            phase=phase,
            cached_at=str(cache_meta.get("cached_at") or "") or None,
            applied_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            had_errors=(errors_count > 0),
            applied_new_db_ids=applied_new_db_ids,
        )
    except Exception as e:
        run_log.warning(f"差分キャッシュの適用ステータス更新に失敗しました: {e}")

    elapsed_sec = time.time() - t0
    manifest_path = save_run_manifest(
        project_dir=proj_dir,
        env=args.env,
        group_id=args.group_id,
        phase=phase,
        created_nodes=created_nodes,
        elapsed_sec=elapsed_sec,
        errors_count=errors_count,
        warnings_count=len(warnings_list),
        warnings_list=warnings_list,
        delta_summary=ds,
    )
    print(f"📝 API差分実行マニフェストを保存しました: {manifest_path} (新規作成={len(created_nodes)}件, 所要={elapsed_sec:.1f}s)")

    # 差分転送レポート（手動操作が必要な項目を最上部に集約）
    report_path = os.path.join(paths["runs_dir"], f"{run_ts}_{args.group_id}_{phase}_via_api_report.md")
    try:
        rpt_md = generate_delta_transfer_report_markdown(
            project_id=str(getattr(args, "project_id", "") or os.path.basename(proj_dir)),
            group_id=args.group_id,
            env=args.env,
            phase=phase,
            mode="via-api",
            since_iso=since_iso,
            elapsed_sec=elapsed_sec,
            delta_summary=ds,
            manual_csv_dbs=rpt_manual_csv_dbs,
            manual_new_dbs=rpt_manual_new_dbs,
            top_level_items=rpt_top_level_items,
            failed_items=rpt_failed_items,
            unregistered_dbs=rpt_unregistered_dbs,
            auto_applied_db_puts=rpt_auto_db_puts,
            auto_applied_pages=rpt_auto_updated_pages,
            auto_created_pages=rpt_auto_created_pages,
            auto_created_dbs=rpt_auto_created_dbs,
            artifacts={
                "詳細ログ": log_path,
                "実行マニフェスト": manifest_path,
                "差分キャッシュ": cache_path,
                "新規DBトリアージCSV": new_db_triage_path if os.path.exists(new_db_triage_path) else "",
            },
        )
        save_delta_transfer_report(report_path, rpt_md)
        manual_tot = (
            len(rpt_manual_csv_dbs)
            + len(rpt_manual_new_dbs)
            + len(rpt_top_level_items)
            + len(rpt_failed_items)
            + len(rpt_unregistered_dbs)
        )
        print(
            f"📋 差分転送レポートを保存しました: {report_path} "
            f"(要手動対応={manual_tot}件: CSV手動インポート={len(rpt_manual_csv_dbs)}, "
            f"新規DB手動={len(rpt_manual_new_dbs)}, 最上位配置={len(rpt_top_level_items)}, "
            f"エラー={len(rpt_failed_items)}, 未登録DB={len(rpt_unregistered_dbs)})"
        )
    except Exception as rpt_err:
        run_log.warning(f"差分転送レポートの保存に失敗しました: {rpt_err}")

    # 3. Notion 移行済みコールアウト付与（phase=final かつ --no-notion-mark 未指定時のみ）
    nm_cfg = cfg.get("notion_mark") or {}
    if phase == "final" and bool(nm_cfg.get("enabled_on_final", True)) and not bool(args.no_notion_mark):
        mark_targets = _build_notion_mark_targets_from_maps(prev_nodes, transferred_map=transferred_map)
        should_defer_mark = bool(getattr(args, "defer_notion_mark", False)) or bool(nm_cfg.get("defer_by_default", False))
        if should_defer_mark:
            pending_path = _get_pending_notion_marks_path(paths, args.group_id)
            _save_pending_notion_marks(pending_path, mark_targets, group_id=args.group_id, env=args.env, phase=phase)
            proj_id_lbl = str(getattr(args, "project_id", "") or os.path.basename(proj_dir))
            run_log.info(
                f"[Step 4/4] Notion 移行済みマーク付与を後回しキューへ保存しました: {len(mark_targets)} 件 -> {pending_path}"
            )
            print(
                f"⏭️ Notion 移行済みマーク付与をキューへ退避しました ({len(mark_targets)} 件): {pending_path}\n"
                f"   次のグループの final 転送をすぐ開始できます。別ターミナルまたは後で次を実行してください:\n"
                f"   python project.py mark-notion {proj_id_lbl} {args.group_id} --env {args.env} --apply"
            )
        else:
            run_log.info(f"[Step 4/4] Notion 移行済みマーク付与開始: 対象 {len(mark_targets)} 件")
            marker = NotionMigrationMarker(
                notion_token=notion_token,
                ledger_path=paths["notion_marked"],
                callout_template=str(nm_cfg.get("callout_template") or ""),
                rate_limit_delay=float(nm_cfg.get("rate_limit_delay", 0.35)),
                workers=int(nm_cfg.get("workers") or 2),
            )
            stats = marker.mark_nodes(mark_targets, group_id=args.group_id, dry_run=False)
            run_log.info(
                f"[Step 4/4] Notion 移行済みマーク付与完了: "
                f"対象={stats['total']}, 付与={stats['marked']}, 既存スキップ={stats['skipped']}, 失敗={stats['failed']}"
            )

    run_log.info(
        f"完了: エラー={errors_count}件, 警告={len(warnings_list)}件, 詳細ログ={log_path}"
    )
    if args.env == "prod":
        if phase == "final":
            update_group_fields(proj_dir, args.group_id, {"phase_status": "finalized"})
        elif phase == "pre" and str(group.get("phase_status") or "").strip() != "finalized":
            update_group_fields(proj_dir, args.group_id, {"phase_status": "pre_transferred"})
    return 0 if errors_count == 0 else 1


def _extract_confluence_hosts_from_env() -> List[str]:
    """環境変数に設定された Confluence / Notion API のホスト名一覧を重複なく返す。"""
    hosts: List[str] = []
    for key in ("CONFLUENCE_URL", "CONFLUENCE_API_URL", "DB_PUT_CONFLUENCE_URL"):
        raw = (os.getenv(key) or "").strip()
        if not raw:
            continue
        parsed = urllib.parse.urlparse(raw if "://" in raw else f"https://{raw}")
        host = (parsed.hostname or "").strip()
        if host and host not in hosts:
            hosts.append(host)
    if (os.getenv("NOTION_TOKEN") or "").strip() and "api.notion.com" not in hosts:
        hosts.append("api.notion.com")
    return hosts


def _any_host_dns_failing(hosts: List[str]) -> Optional[Tuple[str, Exception]]:
    for host in hosts:
        try:
            socket.getaddrinfo(host, None)
        except (socket.gaierror, OSError) as exc:
            return host, exc
    return None


def _batch_failed_due_to_dns(report_dir: str, hosts: List[str]) -> Tuple[bool, str]:
    """バッチ失敗の原因が DNS 名前解決エラー（または現在 DNS 障害中）か判定する。"""
    dns_markers = (
        "getaddrinfo",
        "nameresolutionerror",
        "gaierror",
        "temporary failure in name resolution",
        "failed to resolve",
        "nodename nor servname provided",
        "name or service not known",
    )
    fatal_json = os.path.join(report_dir, "fatal_error.json")
    if os.path.isfile(fatal_json):
        try:
            with open(fatal_json, "r", encoding="utf-8") as f:
                fdata = json.load(f) or {}
            err_s = str(fdata.get("error") or "")
            if fdata.get("is_dns_error") or any(m in err_s.lower() for m in dns_markers):
                return True, err_s or "fatal_error.json (DNS error)"
        except Exception:
            pass

    for fname in ("debug_report.json",):
        fpath = os.path.join(report_dir, fname)
        if os.path.isfile(fpath):
            try:
                with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                    txt = f.read(262144).lower()
                if any(m in txt for m in dns_markers):
                    return True, fname
            except Exception:
                pass
    for md_path in glob.glob(os.path.join(report_dir, "migration_issues_*.md")):
        try:
            with open(md_path, "r", encoding="utf-8", errors="ignore") as f:
                txt = f.read(262144).lower()
            if any(m in txt for m in dns_markers):
                return True, os.path.basename(md_path)
        except Exception:
            pass

    failing = _any_host_dns_failing(hosts)
    if failing is not None:
        host, exc = failing
        return True, f"socket.getaddrinfo({host}) failed: {exc}"
    return False, ""


def _wait_for_dns_recovery(hosts: List[str], reason: str, batch_label: str) -> None:
    """Confluence ホストの DNS 名前解決が回復するまで待機を継続する（Ctrl+C で中断可）。"""
    attempt = 0
    total_waited = 0.0
    while True:
        wait_s = min(30.0, 5.0 * (2 ** min(attempt, 3)))
        print(
            f"⏳ [DNS-WAIT] {batch_label}: DNS名前解決エラーを検知したため状況回復待ちを継続します "
            f"({wait_s:.0f}秒後に再確認 / 累計={total_waited:.0f}s) | 理由: {reason}"
        )
        time.sleep(wait_s)
        total_waited += wait_s
        attempt += 1
        if not hosts:
            print(f"✅ [DNS-RECOVERED] {batch_label}: 待機完了につきバッチを再試行します (累計={total_waited:.0f}s)")
            return
        failing = _any_host_dns_failing(hosts)
        if failing is None:
            print(f"✅ [DNS-RECOVERED] {batch_label}: DNS名前解決が回復したためバッチを再試行します (累計={total_waited:.0f}s)")
            return
        reason = f"socket.getaddrinfo({failing[0]}) failed: {failing[1]}"


def _cleanup_batch_enriched_step1_cache(
    proj_dir: str,
    group_row: Dict[str, str],
    phase: str,
    cli_args: List[str],
    batch: Dict[str, Any],
) -> List[str]:
    """auto-split バッチ完了後に、再利用されないバッチ専用の enriched Step 1 キャッシュ (.pkl) のみ削除する。
    共有の raw Step 1 キャッシュ (step1_cache_*.pkl) や明示指定の --step1-cache は絶対に削除しない。
    """
    if (
        "--no-step1-cache" in cli_args
        or "--step1-cache" in cli_args
        or any(str(a).startswith("--step1-cache=") for a in cli_args)
    ):
        return []
    subtree_scope = normalize_subtree_scope(normalize_subtree_queries(list(batch.get("subtree_ids") or [])))
    if not subtree_scope:
        return []
    try:
        src_flag, src_path = resolve_group_source(proj_dir, group_row, phase=phase)
        if src_flag == "--zip":
            zip_files = [src_path]
        else:
            zip_files = sorted(glob.glob(os.path.join(src_path, "*.zip")))
        if not zip_files:
            return []
        zip_files = expand_bundle_zips(zip_files)
    except Exception:
        return []

    skip_row_query = "--enrich-skip-row-query" in cli_args
    exclude_child = bool(batch.get("exclude_child_subtrees"))
    cand_path = default_step1_cache_path(
        zip_files,
        enriched=True,
        subtree_scope=subtree_scope,
        exclude_child_subtrees=exclude_child,
        skip_row_query=skip_row_query,
    )
    removed: List[str] = []
    base = os.path.basename(cand_path)
    if "step1_enriched_cache_" in base and base.endswith(".pkl") and os.path.isfile(cand_path):
        try:
            os.remove(cand_path)
            removed.append(cand_path)
        except OSError as e:
            print(f"⚠️ 一時 Step 1 キャッシュ削除に失敗しました ({cand_path}): {e}")
    return removed


def _run_auto_split(
    args: argparse.Namespace,
    proj_dir: str,
    cfg: Dict[str, Any],
    group: Dict[str, str],
    paths: Dict[str, str],
    phase: str,
    extra_args: List[str],
    pre_registry_ids: Set[str],
) -> int:
    """1,000〜3,000ページ規模のサブツリーバッチへ自動分割し、進捗保存しながら順次実行する。"""
    if phase == "final":
        print(
            "❌ --auto-split は初回・大規模転送（--phase pre）専用です。\n"
            "   最終差分移行（--phase final）は変更差分のみを対象とするため、通常の run または --via-api を実行してください。"
        )
        return 1

    min_pages = max(1, int(getattr(args, "split_min_pages", 1000) or 1000))
    max_pages = max(min_pages, int(getattr(args, "split_max_pages", 3000) or 3000))
    progress_path = get_split_progress_path(paths["runs_dir"], args.env, args.group_id, phase)

    defaults = cfg.get("defaults") or {}
    agg_row_subpages = str(defaults.get("aggregate_row_subpages", True)).strip().lower() not in ("false", "0", "no")
    row_sub_max_blocks = int(defaults.get("row_subpage_max_blocks") or 50)
    db_mode_overrides: Dict[str, str] = {}
    db_consolidations: Dict[str, str] = {}
    triage_rel = (group.get("db_triage_csv") or f"triage/{args.group_id}_db_triage.csv").strip()
    triage_abs = triage_rel if os.path.isabs(triage_rel) else os.path.abspath(os.path.join(proj_dir, triage_rel))
    if os.path.exists(triage_abs):
        try:
            db_mode_overrides, db_consolidations = load_db_triage_config(triage_abs)
        except Exception as e:
            print(f"⚠️ db_triage.csv の読み込みをスキップしました ({triage_abs}): {e}")

    progress = None if getattr(args, "reset_split", False) else load_split_progress(progress_path)
    has_incomplete = bool(
        progress and any(b.get("status") != "completed" for b in progress.get("batches", []))
    )

    cross_consolidations: List[Dict[str, Any]] = []
    if not has_incomplete:
        full_tree = _extract_group_tree(proj_dir, group, phase=phase)
        root_tree_name = extract_root_tree_name(full_tree)
        total_pages = count_subtree_nodes(
            full_tree,
            db_mode_overrides=db_mode_overrides or None,
            aggregate_row_subpages=agg_row_subpages,
            row_subpage_max_blocks=row_sub_max_blocks,
        )
        batches = plan_subtree_batches(
            full_tree,
            min_pages=min_pages,
            max_pages=max_pages,
            db_mode_overrides=db_mode_overrides or None,
            aggregate_row_subpages=agg_row_subpages,
            row_subpage_max_blocks=row_sub_max_blocks,
        )
        if db_consolidations:
            cross_consolidations = find_cross_batch_consolidations(full_tree, batches, db_consolidations)
        del full_tree
        gc.collect()
        progress = {
            "version": 1,
            "env": args.env,
            "group_id": args.group_id,
            "phase": phase,
            "root_tree_name": root_tree_name,
            "min_pages": min_pages,
            "max_pages": max_pages,
            "total_pages": total_pages,
            "pre_registry_ids": sorted(pre_registry_ids),
            "cross_batch_consolidations": cross_consolidations,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "batches": batches,
        }
        save_split_progress(progress_path, progress)
    else:
        print(f"♻️ 既存の自動分割進捗ファイルを読み込みました: {progress_path}")
        if isinstance(progress.get("pre_registry_ids"), list):
            pre_registry_ids = set(progress["pre_registry_ids"])
        cross_consolidations = list(progress.get("cross_batch_consolidations") or [])

    root_tree_name = str(progress.get("root_tree_name") or "").strip()
    batches = progress["batches"]
    total_batches = len(batches)
    print(
        f"🧩 自動サブツリー分割計画 [{args.env}/{args.group_id}/{phase}]: "
        f"全 {progress.get('total_pages', 0)} ページ -> {total_batches} バッチ "
        f"(目標範囲: {min_pages}〜{max_pages} ページ/バッチ)"
    )
    for b in batches:
        titles_preview = ", ".join(b.get("titles") or [])
        if len(titles_preview) > 80:
            titles_preview = titles_preview[:77] + "..."
        excl_tag = " [親本体のみ]" if b.get("exclude_child_subtrees") else ""
        print(
            f"   Batch {b['index']}/{total_batches} [{b.get('status', 'pending')}]: "
            f"~{b.get('estimated_pages', 0)}件{excl_tag} | {titles_preview}"
        )

    if cross_consolidations:
        print("⚠️ 警告: db_triage.csv の consolidate 設定で、コピー元DBと統合先DBが別バッチに分断されています:")
        for cp in cross_consolidations:
            print(
                f"   - コピー元 [{cp.get('copy_title')}] (Batch {cp.get('copy_batch')}) -> "
                f"統合先 [{cp.get('target_title')}] (Batch {cp.get('target_batch')})"
            )
        print("   👉 統合行マージを有効にするには、--split-max-pages を広げるか同一グループで実行してください。")

    is_dry_run = not bool(getattr(args, "apply", False))
    if is_dry_run:
        print("💡 実際に自動分割移行を実行するには --apply を付けて再実行してください。")
        return 0

    migrate_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrate.py")
    total_elapsed = 0.0
    total_errors = 0
    all_warnings: List[str] = []

    for b in batches:
        if b.get("status") == "completed":
            print(f"⏭️ Batch {b['index']}/{total_batches}: 完了済みのためスキップ")
            total_elapsed += float(b.get("elapsed_sec") or 0.0)
            total_errors += int(b.get("errors_count") or 0)
            all_warnings.extend(b.get("warnings") or [])
            continue

        override_parent_id: Optional[str] = None
        if b.get("parent_notion_id"):
            reg_nodes = (
                load_registry_file(paths["registry"]).get("nodes") or {}
                if os.path.exists(paths["registry"])
                else {}
            )
            override_parent_id = resolve_batch_parent_confluence_id(b["parent_notion_id"], reg_nodes)
            if not override_parent_id:
                print(
                    f"❌ Batch {b['index']}/{total_batches}: 親ページ ({b['parent_notion_id']}) の "
                    f"Confluence ID がレジストリに見つかりません。先行バッチが完了しているか確認してください。"
                )
                return 1

        run_ts = time.strftime("%Y%m%d_%H%M%S")
        batch_cp_path = get_batch_checkpoint_path(paths["checkpoint"], phase, int(b["index"]))
        confluence_hosts = _extract_confluence_hosts_from_env()

        while True:
            report_dir = os.path.join(
                paths["runs_dir"], f"{time.strftime('%Y%m%d_%H%M%S')}_{args.group_id}_{phase}_batch{b['index']:03d}_reports"
            )
            os.makedirs(report_dir, exist_ok=True)
            stale_fatal = os.path.join(report_dir, "fatal_error.json")
            if os.path.exists(stale_fatal):
                try:
                    os.remove(stale_fatal)
                except Exception:
                    pass
            batch_root_label = format_batch_root_label(b.get("titles") or [], root_tree_name=root_tree_name)
            extra_with_report = [
                *extra_args,
                "--debug-report-dir", report_dir,
                "--job-index", str(b["index"]),
                "--job-total", str(total_batches),
            ]
            if batch_root_label:
                extra_with_report.extend(["--job-root-name", batch_root_label])
            if b.get("status") in ("running", "failed") and os.path.exists(batch_cp_path):
                if "--resume" not in extra_with_report:
                    extra_with_report.append("--resume")

            cli_args = build_migrate_cli_args(
                project_dir=proj_dir,
                group_id=args.group_id,
                env=args.env,
                phase=phase,
                dry_run=False,
                extra_args=extra_with_report,
                override_subtree_ids=list(b["subtree_ids"]),
                override_exclude_child_subtrees=bool(b.get("exclude_child_subtrees")),
                override_parent_id=override_parent_id,
                override_checkpoint_path=batch_cp_path,
            )

            b["status"] = "running"
            b["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            save_split_progress(progress_path, progress)

            cmd = [sys.executable, migrate_script, *cli_args]
            print(
                f"\n🚀 Batch {b['index']}/{total_batches} を実行します "
                f"(推定 {b.get('estimated_pages', 0)}件): {' '.join(cmd)}"
            )
            t0 = time.time()
            try:
                proc = subprocess.run(cmd)
            except KeyboardInterrupt:
                wall_elapsed = time.time() - t0
                b["status"] = "running"
                b["elapsed_sec"] = round(wall_elapsed, 2)
                save_split_progress(progress_path, progress)
                print(
                    f"\n🛑 Ctrl+C により Batch {b['index']}/{total_batches} で中断しました。\n"
                    f"   進捗は保存済みです: {progress_path}\n"
                    f"   同じコマンド (--auto-split --apply) を再実行すると Batch {b['index']} から再開できます。"
                )
                return 130
            wall_elapsed = time.time() - t0

            if proc.returncode == 0:
                break

            is_dns_fail, dns_reason = _batch_failed_due_to_dns(report_dir, confluence_hosts)
            if is_dns_fail:
                b["status"] = "running"
                b["elapsed_sec"] = round(wall_elapsed, 2)
                save_split_progress(progress_path, progress)
                try:
                    _wait_for_dns_recovery(
                        confluence_hosts,
                        reason=dns_reason,
                        batch_label=f"Batch {b['index']}/{total_batches}",
                    )
                except KeyboardInterrupt:
                    print(
                        f"\n🛑 Ctrl+C により Batch {b['index']}/{total_batches} の DNS 回復待ちを中断しました。\n"
                        f"   進捗は保存済みです: {progress_path}\n"
                        f"   同じコマンド (--auto-split --apply) を再実行すると Batch {b['index']} から再開できます。"
                    )
                    return 130
                continue

            b["status"] = "failed"
            b["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            b["elapsed_sec"] = round(wall_elapsed, 2)
            _f_errors, _f_warnings = _collect_warnings_and_errors_from_report_dir(report_dir)
            b["errors_count"] = _f_errors
            if _f_warnings:
                b["warnings"] = list(dict.fromkeys([*(b.get("warnings") or []), *_f_warnings]))
            save_split_progress(progress_path, progress)
            print(
                f"❌ Batch {b['index']}/{total_batches} が終了コード {proc.returncode} で停止しました。\n"
                f"   進捗は保存済みです: {progress_path}\n"
                f"   同じコマンド (--auto-split --apply) を再実行すると Batch {b['index']} から再開できます。"
            )
            return int(proc.returncode)

        batch_mapping, result_elapsed = _load_migration_result_mapping("migration_result.json")
        batch_elapsed = result_elapsed or wall_elapsed
        b_errors, b_warnings = _collect_warnings_and_errors_from_report_dir(report_dir)
        merged_b_warnings = list(dict.fromkeys([*(b.get("warnings") or []), *b_warnings]))
        b["status"] = "completed"
        b["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        b["elapsed_sec"] = round(batch_elapsed, 2)
        b["migrated_count"] = len(batch_mapping)
        b["errors_count"] = b_errors
        b["warnings"] = merged_b_warnings
        save_split_progress(progress_path, progress)
        removed_pkls = _cleanup_batch_enriched_step1_cache(
            proj_dir=proj_dir,
            group_row=group,
            phase=phase,
            cli_args=cli_args,
            batch=b,
        )
        for rp in removed_pkls:
            print(f"🧹 Batch {b['index']}/{total_batches} の一時 Step 1+API補完キャッシュを削除しました: {rp}")

        total_elapsed += batch_elapsed
        total_errors += b_errors
        all_warnings.extend(merged_b_warnings)
        print(
            f"✅ Batch {b['index']}/{total_batches} 完了: "
            f"移行={len(batch_mapping)}件, エラー={b_errors}件, 所要時間={batch_elapsed:.1f}s"
        )

    reg_all = (
        load_registry_file(paths["registry"]).get("nodes") or {}
        if os.path.exists(paths["registry"])
        else {}
    )
    created_nodes = _diff_created_nodes(pre_registry_ids, reg_all)
    manifest_path = save_run_manifest(
        project_dir=proj_dir,
        env=args.env,
        group_id=args.group_id,
        phase=phase,
        created_nodes=created_nodes,
        elapsed_sec=total_elapsed,
        errors_count=total_errors,
        warnings_count=len(all_warnings),
        warnings_list=all_warnings,
    )
    print(f"\n📝 自動分割実行マニフェストを保存しました: {manifest_path} (新規作成ノード: {len(created_nodes)}件)")

    snap_tree = None
    if phase == "pre":
        try:
            snap_tree = _extract_group_tree(proj_dir, group, phase=phase)
            snapshot = build_tree_snapshot(snap_tree, migration_map=reg_all, group_id=args.group_id)
            save_snapshot(paths["snapshot"], snapshot)
            print(f"📸 スナップショットを保存しました: {paths['snapshot']} ({len(snapshot['nodes'])}ノード)")
        except Exception as e:
            print(f"⚠️ スナップショット保存に失敗しました: {e}")

        if snap_tree is not None:
            try:
                nm_cfg = cfg.get("notion_mark") or {}
                est = estimate_notion_mark_targets(
                    snap_tree,
                    reg_all,
                    rate_limit_delay=float(nm_cfg.get("rate_limit_delay", 0.35)),
                )
                est_min = est["estimated_seconds"] / 60.0
                print(
                    f"🏷️ Notion 移行済みマーク付与予定: 合計 {est['total']}件 "
                    f"(通常ページ={est['pages']}, DB={est['databases']}, 外部参照DB行等={est['external_ref_rows']}) / "
                    f"推定所要時間: 約 {est['estimated_seconds']:.1f} 秒 (約 {est_min:.1f} 分)"
                )
                update_group_fields(
                    proj_dir,
                    args.group_id,
                    {
                        "estimated_mark_targets": str(est["total"]),
                        "estimated_mark_sec": f"{est['estimated_seconds']:.1f}",
                    },
                )
            except Exception as e:
                print(f"⚠️ 移行済みマーク予定件数の算出に失敗しました: {e}")

            try:
                conf_client = _build_confluence_client_from_env()
                r_stats = reorder_split_parent_siblings(
                    root_node=snap_tree,
                    batches=batches,
                    registry_nodes=reg_all,
                    confluence_client=conf_client,
                )
                if r_stats["parents"] > 0:
                    print(
                        f"🔀 分割親配下の並び順をベストエフォート調整しました: "
                        f"対象親={r_stats['parents']}件, 成功={r_stats['moved']}件, スキップ/失敗={r_stats['failed']}件"
                    )
            except Exception as e:
                print(f"⚠️ 分割親配下の並び順調整をスキップしました（移行結果には影響なし）: {e}")
            finally:
                del snap_tree
                gc.collect()

    if args.env == "test":
        fb = record_test_run_feedback(
            project_dir=proj_dir,
            group_id=args.group_id,
            elapsed_sec=total_elapsed,
            nodes_count=len(reg_all),
            errors_count=total_errors,
            warnings_list=all_warnings,
            apply_triage_suggestions=bool(getattr(args, "apply_triage_suggestions", False)),
        )
        print(
            f"📋 groups.csv にテスト結果を自動反映しました "
            f"(状態={fb['group']['phase_status']}, 所要時間={total_elapsed:.1f}s, "
            f"エラー={total_errors}, 警告={len(all_warnings)}, 413縮小DB={len(fb['detected_413'])})"
        )
        if fb["triage_updated"]:
            print(f"   🔧 db_triage.csv へ 413縮小DBの推奨注記を {fb['triage_updated']} 件反映しました。")
    elif args.env == "prod" and phase == "pre":
        update_group_fields(proj_dir, args.group_id, {"phase_status": "pre_transferred"})

    if total_errors > 0:
        print(
            f"⚠️ 全 {total_batches} バッチは正常終了しましたが、個別レポートエラーが {total_errors} 件記録されています。"
            f"（マニフェスト / migration_issues_*.md を確認して必要に応じて個別リカバリしてください）"
        )
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    cfg = load_project_config(proj_dir)
    group = get_group(proj_dir, args.group_id)
    paths = get_env_paths(proj_dir, args.env, args.group_id)

    phase = args.phase or ("pre" if args.env == "test" else "pre")
    skip_attachments_flag = bool(getattr(args, "skip_attachments", False))
    if skip_attachments_flag and args.env == "prod" and not bool(getattr(args, "allow_skip_attachments_in_prod", False)):
        print(
            "❌ 安全ガード: --skip-attachments はテスト環境 (--env test) 専用です。\n"
            "   本番環境 (--env prod) で実行するには明示的に --allow-skip-attachments-in-prod を併用してください。"
        )
        return 2
    if getattr(args, "via_api", False):
        return _run_via_api(args, proj_dir, cfg, group, paths, phase=phase)
    ensure_project_title_rules_up_to_date(proj_dir, env=args.env, phase=phase)
    extra_args = _collect_migrate_extra_args(args)
    if skip_attachments_flag and "--skip-attachments" not in extra_args:
        extra_args.append("--skip-attachments")
    if bool(getattr(args, "backfill_in_step2", False)) and "--api-backfill-dir" not in extra_args:
        extra_args.extend(["--api-backfill-dir", os.path.join(proj_dir, "api_backfill")])

    # 実行前レジストリの既存IDを記録（ロールバック用マニフェスト差分計算のため）
    pre_registry_ids: Set[str] = set()
    if os.path.exists(paths["registry"]):
        reg_before = load_registry_file(paths["registry"])
        for k in (reg_before.get("nodes") or {}).keys():
            nk = normalize_notion_id(k) or str(k)
            pre_registry_ids.add(nk)

    if getattr(args, "auto_split", False):
        return _run_auto_split(
            args=args,
            proj_dir=proj_dir,
            cfg=cfg,
            group=group,
            paths=paths,
            phase=phase,
            extra_args=extra_args,
            pre_registry_ids=pre_registry_ids,
        )

    delta_summary: Optional[Dict[str, Any]] = None
    final_tree = None
    delta_skip_ids: Set[str] = set()
    deferred_zip_db_deltas: List[Tuple[str, Optional[DatabaseRowDelta]]] = []
    parent_by_nid: Dict[str, str] = {}
    triage_mode_overrides: Dict[str, str] = {}
    delta_changed_ids: Set[str] = set()
    zip_new_db_triage_modes: Dict[str, str] = {}
    zip_manual_new_dbs: List[Dict[str, Any]] = []
    zip_merged_triage_csv: Optional[str] = None
    zip_triage_csv_path: Optional[str] = None
    new_db_triage_path = paths.get("new_db_triage") or os.path.join(proj_dir, "triage", f"{args.group_id}_new_db_triage.csv")

    # 差分計画の算出: phase=final または (phase=pre で既存スナップショットがあり --full 未指定時)
    prev_snapshot = load_snapshot(paths["snapshot"])
    use_delta_plan = (phase == "final") or (phase == "pre" and prev_snapshot is not None and not getattr(args, "full", False))
    if use_delta_plan:
        if prev_snapshot is None:
            print(f"⚠️ 事前転送スナップショットが見つかりません ({paths['snapshot']})。全件を新規扱いとして差分計画を作成します。")
        final_tree = _extract_group_tree(proj_dir, group, phase=phase)
        plan = compute_tree_delta(final_tree, prev_snapshot)
        delta_skip_ids = set(plan.unchanged_ids)
        delta_changed_ids = set(plan.added_ids) | set(plan.modified_ids)
        delta_summary = plan.summary_dict()
        phase_label = "最終差分サマリ" if phase == "final" else "事前転送差分サマリ"
        print(
            f"📊 {phase_label} [{args.group_id}]: "
            f"追加={delta_summary['added']}, 更新={delta_summary['modified']}, "
            f"変更なし={delta_summary['unchanged']}, 削除検知={delta_summary['deleted']}, "
            f"行差分DB={delta_summary['databases_with_row_changes']}"
        )
        if plan.deleted_nodes:
            print(f"   ℹ️ Notion側で削除されたノードが {len(plan.deleted_nodes)} 件あります（自動削除は行いません）。")

        triage_csv_path = _resolve_group_triage_csv(proj_dir, group, args.group_id, paths=paths)
        zip_triage_csv_path = triage_csv_path
        if triage_csv_path and os.path.exists(triage_csv_path):
            try:
                triage_mode_overrides, _ = load_db_triage_config(triage_csv_path)
            except Exception:
                triage_mode_overrides = {}

        # 親ノード対応表を構築（差分CSV添付先の親ページ特定用）
        def _walk_parents(n: Any, p_nid: str = "") -> None:
            if n is None:
                return
            is_virt = bool(getattr(n, "_is_virtual_container", False))
            cur_nid = "" if is_virt else (normalize_notion_id(getattr(n, "id", "") or "") or str(getattr(n, "id", "") or ""))
            if cur_nid and p_nid:
                parent_by_nid[cur_nid] = p_nid
            next_p = cur_nid or p_nid
            for ch in (getattr(n, "children", None) or []):
                _walk_parents(ch, next_p)
        _walk_parents(final_tree)

        reg_nodes_for_delta: Dict[str, Any] = {}
        if os.path.exists(paths["registry"]):
            reg_cur = load_registry_file(paths["registry"])
            reg_nodes_for_delta = reg_cur.get("nodes") or {}
        node_by_id = _index_nodes_by_id(final_tree)
        prev_nodes = (prev_snapshot or {}).get("nodes") or {}

        # 既定動作: 既存DBは差分転送で作り直さず維持し、差分CSV添付＋詳細ページ/子ページ集約のページ更新のみ行う
        if reg_nodes_for_delta:
            for db_id, db_node in node_by_id.items():
                if getattr(db_node, "node_type", "") != "database":
                    continue
                reg_entry = reg_nodes_for_delta.get(db_id) or {}
                db_conf_id = str(reg_entry.get("confluence_id") or "").strip()
                if not db_conf_id:
                    continue
                # 既存DB本体は常にスキップして作り直しを回避（必要時は redo-subtree を実行）
                delta_skip_ids.add(db_id)
                rd = plan.db_row_deltas.get(db_id)
                prev_db_hash = (prev_nodes.get(db_id) or {}).get("content_hash")
                db_meta_changed = bool(prev_db_hash and compute_node_content_hash(db_node) != prev_db_hash)
                has_desc_change = _db_has_changed_row_descendant(db_node, delta_changed_ids)
                if rd and rd.schema_changed:
                    redo_cmd = f"python project.py redo-subtree {args.project_id} {args.group_id} --env {args.env} --subtree-id {db_id} --apply"
                    print(
                        f"   ⚠️ スキーマ変更検知 [{db_node.title}]: DB本体は再作成しません。"
                        f"列変更を反映する場合は別途実行してください: {redo_cmd}"
                    )
                if (rd and rd.has_changes) or db_meta_changed or has_desc_change:
                    deferred_zip_db_deltas.append((db_id, rd))

        if deferred_zip_db_deltas:
            print(f"   🧩 既存DB維持モード: {len(deferred_zip_db_deltas)} 件のDBを差分CSV添付＋詳細ページ更新で処理します（再作成なし）")

        # 新規DBトリアージ（ZIP差分側でも --via-api と同じ new_db_triage.csv をローカル解析で出力・適用）
        has_delta_baseline = (prev_snapshot is not None) or bool(reg_nodes_for_delta)
        zip_new_db_entries: List[Dict[str, Any]] = []
        zip_new_db_nodes_map: Dict[str, Any] = {}
        if has_delta_baseline:
            for db_id, db_node in node_by_id.items():
                if getattr(db_node, "node_type", "") != "database":
                    continue
                reg_entry = reg_nodes_for_delta.get(db_id) or {}
                if isinstance(reg_entry, dict) and str(reg_entry.get("confluence_id") or "").strip():
                    continue
                if db_id in prev_nodes:
                    continue
                zip_new_db_entries.append({
                    "notion_id": db_id,
                    "title": str(getattr(db_node, "title", "") or "Untitled Database").strip(),
                    "parent_notion_id": parent_by_nid.get(db_id, ""),
                    "url": str(getattr(db_node, "url", "") or ""),
                })
                zip_new_db_nodes_map[db_id] = db_node

        if zip_new_db_entries:
            from src.db_triage import (
                _count_db_columns,
                _count_embedded_db_views,
                _database_has_rich_views,
            )
            from src.extractor import analyze_database_child_page_stats

            defaults_cfg_t = cfg.get("defaults") or {}
            static_max_rows = int(defaults_cfg_t.get("static_table_max_rows") or 100)
            static_max_cols = int(defaults_cfg_t.get("static_table_max_cols") or 15)
            existing_new_db_rows = load_new_db_triage_rows(new_db_triage_path)
            try:
                load_new_db_triage_modes(new_db_triage_path)
            except ValueError as ve:
                print(f"❌ エラー: {ve}")
                return 1
            emb_counts = _count_embedded_db_views(final_tree)

            def _probe_zip_new_db(nid_p: str) -> Dict[str, Any]:
                n_obj = zip_new_db_nodes_map[nid_p]
                stats_p = analyze_database_child_page_stats(n_obj)
                schema_p = (getattr(n_obj, "properties", None) or {}).get("schema") or {}
                has_rel = bool(
                    isinstance(schema_p, dict)
                    and any(isinstance(p, dict) and p.get("type") == "relation" for p in schema_p.values())
                )
                return {
                    "title": str(getattr(n_obj, "title", "") or ""),
                    "url": str(getattr(n_obj, "url", "") or ""),
                    "col_count": _count_db_columns(n_obj),
                    "total_rows": stats_p["total_rows"],
                    "row_count_capped": False,
                    "has_relation": has_rel,
                    "has_rich_views": _database_has_rich_views(n_obj),
                }

            triage_rows = build_new_db_triage_rows(
                zip_new_db_entries,
                probe_fn=_probe_zip_new_db,
                existing_rows=existing_new_db_rows,
                embedded_view_counts={
                    str(x["notion_id"]): int(emb_counts.get(str(x["notion_id"]), 0))
                    for x in zip_new_db_entries
                },
                static_max_rows=static_max_rows,
                static_max_cols=static_max_cols,
            )
            export_new_db_triage_csv(triage_rows, new_db_triage_path)
            zip_new_db_triage_modes = load_new_db_triage_modes(new_db_triage_path)
            auto_rows = [r for r in triage_rows if r["migration_mode"] in NEW_DB_AUTO_CREATE_MODES]
            skip_rows = [r for r in triage_rows if r["migration_mode"] == "skip"]
            manual_rows = [r for r in triage_rows if r["migration_mode"] not in NEW_DB_AUTO_CREATE_MODES and r["migration_mode"] != "skip"]
            print(f"📋 新規DBトリアージCSVを出力/更新しました: {new_db_triage_path}")
            print(
                f"   新規DB内訳: 自動移行={len(auto_rows)}件, skip={len(skip_rows)}件, "
                f"手動確認(manual)={len(manual_rows)}件"
            )
            if auto_rows:
                print("   ✅ 自動移行予定の新規DB:")
                for r in auto_rows:
                    print(f"      - [{r['db_title']}] mode={r['migration_mode']} ({r['total_rows']}行 x {r['col_count']}列) ID={r['db_id']}")
            if manual_rows:
                print("   ⚠️ [要個別確認] manual指定のため自動作成を保留する新規DB:")
                for r in manual_rows:
                    print(f"      - [{r['db_title']}] ({r['total_rows']}行 x {r['col_count']}列) ID={r['db_id']}")
                print("      👉 必要に応じて CSV の migration_mode を編集後、--apply を再実行してください。")
            for mr in manual_rows:
                mr_nid = str(mr["db_id"])
                if mr_nid not in triage_mode_overrides:
                    delta_skip_ids.add(mr_nid)
                    zip_manual_new_dbs.append({
                        "title": str(mr["db_title"]),
                        "notion_id": mr_nid,
                        "parent_notion_id": str(mr.get("parent_notion_id") or ""),
                        "url": str(mr.get("url") or ""),
                    })

        if not bool(getattr(args, "apply", False)):
            print("🛑 DRY-RUN（確認のみ）のため、差分サマリ出力のみで終了します。")
            if zip_new_db_entries:
                print(f"💡 必要に応じて {new_db_triage_path} の migration_mode を編集後、--apply で実行してください。")
            print("💡 実際に移行を実行するには --apply を付けて再実行してください。")
            return 0

    # 実行ごとのレポート出力先ディレクトリを用意
    run_ts = time.strftime("%Y%m%d_%H%M%S")
    report_dir = os.path.join(paths["runs_dir"], f"{run_ts}_{args.group_id}_{phase}_reports")
    os.makedirs(report_dir, exist_ok=True)
    extra_with_report = [*extra_args, "--debug-report-dir", report_dir]
    if use_delta_plan and delta_skip_ids:
        skip_file_path = os.path.join(paths["runs_dir"], f"{run_ts}_{args.group_id}_{phase}_skip_ids.json")
        os.makedirs(paths["runs_dir"], exist_ok=True)
        with open(skip_file_path, "w", encoding="utf-8") as sf:
            json.dump({"unchanged_ids": sorted(delta_skip_ids)}, sf, ensure_ascii=False, indent=2)
        extra_with_report.extend(["--skip-notion-ids-file", skip_file_path])
    if use_delta_plan and os.getenv("NOTION_TOKEN", "").strip() and not bool(getattr(args, "skip_attachments", False)):
        extra_with_report.append("--hydrate-missing-attachments-via-api")

    if use_delta_plan and zip_new_db_triage_modes:
        if any(m in (*NEW_DB_AUTO_CREATE_MODES, "skip") for m in zip_new_db_triage_modes.values()):
            zip_merged_triage_csv = os.path.join(paths["runs_dir"], f"{run_ts}_{args.group_id}_{phase}_merged_db_triage.csv")
            build_merged_db_triage_csv(zip_triage_csv_path, zip_new_db_triage_modes, zip_merged_triage_csv)
            for k_id, v_mode in zip_new_db_triage_modes.items():
                if v_mode in (*NEW_DB_AUTO_CREATE_MODES, "skip"):
                    triage_mode_overrides[k_id] = v_mode

    is_dry_run = not bool(getattr(args, "apply", False))
    cli_args = build_migrate_cli_args(
        project_dir=proj_dir,
        group_id=args.group_id,
        env=args.env,
        phase=phase,
        dry_run=is_dry_run,
        extra_args=extra_with_report,
        override_triage_csv=zip_merged_triage_csv,
    )
    migrate_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrate.py")
    cmd = [sys.executable, migrate_script, *cli_args]
    print(f"🚀 移行を実行します [{args.env}/{phase}]: {' '.join(cmd)}")

    t0 = time.time()
    proc = subprocess.run(cmd)
    wall_elapsed = time.time() - t0
    if proc.returncode != 0:
        print(f"❌ migrate.py が終了コード {proc.returncode} で終了しました。")
        return int(proc.returncode)

    if is_dry_run:
        print("💡 実際に移行を実行するには --apply を付けて再実行してください。")
        return 0

    # 既存DB維持モードの後処理: migrate.py 完了後に差分CSV添付＋詳細ページ/子ページ集約のページ更新を適用
    zip_manual_csv_dbs: List[Dict[str, Any]] = []
    zip_delta_failed_items: List[Dict[str, Any]] = []
    if use_delta_plan and deferred_zip_db_deltas and os.path.exists(paths["registry"]):
        try:
            from src.cancellation import CancellationManager
            from src.checkpoint import MigrationCheckpoint
            from src.importer import ConfluenceImporter
            from src.telemetry import SanitizedTelemetry

            group_space, default_parent_id, title_prefix = _resolve_env_space_and_parent(cfg, group, args.env)
            conf_url = os.getenv("CONFLUENCE_URL", "").strip()
            conf_api_url = os.getenv("CONFLUENCE_API_URL", "").strip()
            conf_user = os.getenv("CONFLUENCE_USERNAME", "").strip()
            conf_token = os.getenv("CONFLUENCE_API_TOKEN", "").strip()
            if conf_url and conf_user and conf_token:
                reg_after = load_registry_file(paths["registry"])
                reg_after_nodes = reg_after.get("nodes") or {}
                node_by_id_after = _index_nodes_by_id(final_tree)
                prev_nodes_after = (prev_snapshot or {}).get("nodes") or {}
                defaults_cfg = cfg.get("defaults") or {}
                cli_pw = getattr(args, "page_workers", None)
                zip_page_workers = max(1, int(cli_pw if cli_pw is not None else (defaults_cfg.get("page_workers") or 4)))
                agg_row_subpages = str(defaults_cfg.get("aggregate_row_subpages", True)).strip().lower() not in ("false", "0", "no")
                row_sub_max_blocks = int(defaults_cfg.get("row_subpage_max_blocks") or 50)
                imp_delta = ConfluenceImporter(
                    url=conf_url,
                    username=conf_user,
                    token=conf_token,
                    space_key=group_space,
                    checkpoint=MigrationCheckpoint(paths["checkpoint"]),
                    cancel_manager=CancellationManager(),
                    telemetry=SanitizedTelemetry(),
                    title_prefix=title_prefix,
                    metadata_template="",
                    registry_path=paths["registry"],
                    api_url=conf_api_url or None,
                    page_workers=zip_page_workers,
                    aggregate_row_subpages=agg_row_subpages,
                    row_subpage_max_blocks=row_sub_max_blocks,
                    allow_external_download=True,
                )
                imp_delta.converter.migration_map = imp_delta.migration_map
                if not getattr(imp_delta.converter, "id_to_title_map", None):
                    imp_delta.converter.id_to_title_map = {}
                notion_tok_delta = os.getenv("NOTION_TOKEN", "").strip()
                if notion_tok_delta:
                    try:
                        from src.delta_planner import hydrate_missing_attachments_via_api
                        from src.extractor import PageNode as _PN
                        _db_targets = [node_by_id_after[d_id] for d_id, _ in deferred_zip_db_deltas if d_id in node_by_id_after]
                        if _db_targets:
                            _tmp_root = _PN(id="__delta_att__", title="__delta_att__", node_type="page", children=_db_targets)
                            _tmp_root._is_virtual_container = True
                            hydrate_missing_attachments_via_api(_tmp_root, notion_tok_delta, skip_notion_ids=delta_skip_ids)
                    except Exception as _he:
                        print(f"⚠️ 差分レコード/集約子ページの添付補完をスキップしました: {_he}")
                for rn_id, rn_info in reg_after_nodes.items():
                    if isinstance(rn_info, dict) and rn_info.get("title"):
                        norm_rn = normalize_notion_id(rn_id) or rn_id
                        imp_delta.converter.id_to_title_map.setdefault(rn_id, rn_info["title"])
                        imp_delta.converter.id_to_title_map.setdefault(norm_rn, rn_info["title"])
                for db_id, rd in deferred_zip_db_deltas:
                    db_node = node_by_id_after.get(db_id)
                    if db_node is None:
                        continue
                    db_reg = reg_after_nodes.get(db_id) or {}
                    db_conf_id = str(db_reg.get("confluence_id") or "").strip()
                    if not db_conf_id:
                        continue
                    db_url = str(db_reg.get("url") or f"{conf_url.rstrip('/')}/spaces/{group_space}/database/{db_conf_id}")
                    p_nid = parent_by_nid.get(db_id, "")
                    p_reg = reg_after_nodes.get(p_nid) or {} if p_nid else {}
                    target_notice_pid = (
                        str(db_reg.get("wrapper_page_id") or "").strip()
                        or str(p_reg.get("confluence_id") or "").strip()
                        or str(db_reg.get("aggregated_detail_page_id") or "").strip()
                        or str(default_parent_id or "").strip()
                        or None
                    )
                    redo_cmd = f"python project.py redo-subtree {args.project_id} {args.group_id} --env {args.env} --subtree-id {db_id} --apply"
                    try:
                        st = apply_zip_db_delta_without_recreate(
                            client=imp_delta.client,
                            importer=imp_delta,
                            converter=imp_delta.converter,
                            db_node=db_node,
                            db_conf_id=db_conf_id,
                            db_url=db_url,
                            row_delta=rd,
                            plan=plan,
                            reg_nodes=reg_after_nodes,
                            space_key=group_space,
                            target_notice_page_id=target_notice_pid,
                            triage_mode=triage_mode_overrides.get(db_id),
                            prev_snapshot_rows=(prev_nodes_after.get(db_id) or {}).get("rows") or {},
                            reports_dir=report_dir,
                            redo_hint_cmd=redo_cmd,
                        )
                        print(
                            f"   ✅ 既存DB維持・差分更新完了 [{db_node.title}]: "
                            f"CSV={st['csv_rows']}行(添付={'OK' if st['csv_uploaded'] else 'スキップ/未添付'}), "
                            f"詳細更新={st['agg_replaced']}置換/{st['agg_appended']}追記, "
                            f"子ページ集約={st['subpages_updated']}更新/{st['subpages_created']}作成"
                        )
                        if not st.get("skipped_native_csv_for_page_db") and (st.get("csv_rows", 0) > 0 or st.get("schema_changed")):
                            zip_manual_csv_dbs.append({
                                "title": db_node.title,
                                "notion_id": db_id,
                                "db_url": db_url,
                                "reason": "schema_changed" if st.get("schema_changed") else "zip_delta_no_recreate",
                                "csv_rows": st.get("csv_rows", 0),
                                "csv_path": st.get("csv_path", ""),
                                "csv_uploaded": bool(st.get("csv_uploaded", False)),
                                "notice_page_id": target_notice_pid or "",
                                "agg_summary": f"詳細={st['agg_replaced']}置換/{st['agg_appended']}追記, 子ページ集約={st['subpages_updated']}更新/{st['subpages_created']}作成",
                                "redo_cmd": redo_cmd,
                            })
                    except Exception as db_err:
                        print(f"❌ 差分CSV添付・詳細ページ更新失敗 [{db_node.title}] ({db_id}): {db_err}")
                        zip_delta_failed_items.append({
                            "kind": "zip_db_delta",
                            "title": str(getattr(db_node, "title", "") or db_id),
                            "notion_id": str(db_id),
                            "error": str(db_err),
                        })
                reg_after["nodes"] = reg_after_nodes
                save_registry_file(paths["registry"], reg_after)
            else:
                print("⚠️ Confluence接続情報が未設定のため、差分CSV添付・詳細ページ更新をスキップしました。")
        except Exception as e:
            print(f"❌ 差分CSV添付・詳細ページ更新中にエラーが発生しました: {e}")
            zip_delta_failed_items.append({
                "kind": "zip_db_delta",
                "title": "ZIP差分DB後処理",
                "notion_id": str(args.group_id),
                "error": str(e),
            })

    mapping, result_elapsed = _load_migration_result_mapping("migration_result.json")
    elapsed_sec = result_elapsed or wall_elapsed
    errors_count, warnings_list = _collect_warnings_and_errors_from_report_dir(report_dir)
    if zip_delta_failed_items:
        errors_count += len(zip_delta_failed_items)
        for fi in zip_delta_failed_items:
            warnings_list.append(f"[{fi.get('kind')}] {fi.get('title')} ({fi.get('notion_id')}): {fi.get('error')}")
    created_nodes = _diff_created_nodes(pre_registry_ids, mapping)

    manifest_path = save_run_manifest(
        project_dir=proj_dir,
        env=args.env,
        group_id=args.group_id,
        phase=phase,
        created_nodes=created_nodes,
        elapsed_sec=elapsed_sec,
        errors_count=errors_count,
        warnings_count=len(warnings_list),
        warnings_list=warnings_list,
        delta_summary=delta_summary,
    )
    print(f"📝 実行マニフェストを保存しました: {manifest_path} (新規作成ノード: {len(created_nodes)}件)")

    if use_delta_plan:
        zip_report_path = os.path.join(paths["runs_dir"], f"{run_ts}_{args.group_id}_{phase}_delta_report.md")
        try:
            del_items = [
                {
                    "title": str((dn or {}).get("title") or ""),
                    "notion_id": str((dn or {}).get("notion_id") or ""),
                    "confluence_id": str((dn or {}).get("confluence_id") or ""),
                    "node_type": str((dn or {}).get("node_type") or ""),
                }
                for dn in (plan.deleted_nodes if "plan" in locals() and plan is not None else [])
            ]
            rpt_md = generate_delta_transfer_report_markdown(
                project_id=str(getattr(args, "project_id", "") or os.path.basename(proj_dir)),
                group_id=args.group_id,
                env=args.env,
                phase=phase,
                mode="zip-delta",
                elapsed_sec=elapsed_sec,
                delta_summary=delta_summary,
                manual_csv_dbs=zip_manual_csv_dbs,
                manual_new_dbs=zip_manual_new_dbs,
                failed_items=zip_delta_failed_items,
                deleted_nodes=del_items,
                auto_created_pages=[cn for cn in created_nodes if cn.get("node_type") != "database"],
                auto_created_dbs=[cn for cn in created_nodes if cn.get("node_type") == "database"],
                artifacts={
                    "実行マニフェスト": manifest_path,
                    "デバッグレポートディレクトリ": report_dir,
                    "新規DBトリアージCSV": new_db_triage_path if os.path.exists(new_db_triage_path) else "",
                },
            )
            save_delta_transfer_report(zip_report_path, rpt_md)
            print(
                f"📋 差分転送レポートを保存しました: {zip_report_path} "
                f"(要手動対応={len(zip_manual_csv_dbs) + len(zip_manual_new_dbs) + len(zip_delta_failed_items) + len(del_items)}件: "
                f"CSV手動インポート={len(zip_manual_csv_dbs)}, 新規DB手動={len(zip_manual_new_dbs)}, "
                f"失敗={len(zip_delta_failed_items)}, 削除検知={len(del_items)})"
            )
        except Exception as rpt_err:
            print(f"⚠️ 差分転送レポートの保存に失敗しました: {rpt_err}")

    # スナップショット保存 (pre / final)
    snap_tree = None
    if phase in ("pre", "final") and not zip_delta_failed_items:
        try:
            snap_tree = final_tree if final_tree is not None else _extract_group_tree(proj_dir, group, phase=phase)
            snapshot = build_tree_snapshot(snap_tree, migration_map=mapping, group_id=args.group_id)
            save_snapshot(paths["snapshot"], snapshot)
            print(f"📸 スナップショットを保存しました: {paths['snapshot']} ({len(snapshot['nodes'])}ノード)")
        except Exception as e:
            print(f"⚠️ スナップショット保存に失敗しました: {e}")
    elif zip_delta_failed_items:
        print(
            f"⚠️ 差分CSV添付・詳細ページ更新で {len(zip_delta_failed_items)} 件の失敗があるため、"
            "スナップショット更新をスキップしました（再実行時に差分を再検出します）。"
        )

    # Notion 移行済みマーク付与予定件数・推定時間の算出と出力 (pre完了時)
    if phase == "pre" and snap_tree is not None:
        try:
            merged_for_est = dict(mapping)
            if os.path.exists(paths["registry"]):
                reg_all = load_registry_file(paths["registry"]).get("nodes") or {}
                for k, v in reg_all.items():
                    nk = normalize_notion_id(k) or str(k)
                    if nk not in merged_for_est and isinstance(v, dict):
                        merged_for_est[nk] = v
            nm_cfg = cfg.get("notion_mark") or {}
            est = estimate_notion_mark_targets(
                snap_tree,
                merged_for_est,
                rate_limit_delay=float(nm_cfg.get("rate_limit_delay", 0.35)),
            )
            est_min = est["estimated_seconds"] / 60.0
            print(
                f"🏷️ Notion 移行済みマーク付与予定: 合計 {est['total']}件 "
                f"(通常ページ={est['pages']}, DB={est['databases']}, 外部参照DB行等={est['external_ref_rows']}) / "
                f"推定所要時間: 約 {est['estimated_seconds']:.1f} 秒 (約 {est_min:.1f} 分)"
            )
            update_group_fields(
                proj_dir,
                args.group_id,
                {
                    "estimated_mark_targets": str(est["total"]),
                    "estimated_mark_sec": f"{est['estimated_seconds']:.1f}",
                },
            )
        except Exception as e:
            print(f"⚠️ 移行済みマーク予定件数の算出に失敗しました: {e}")

    # テスト移行結果の自動フィードバック
    if args.env == "test":
        fb = record_test_run_feedback(
            project_dir=proj_dir,
            group_id=args.group_id,
            elapsed_sec=elapsed_sec,
            nodes_count=len(mapping),
            errors_count=errors_count,
            warnings_list=warnings_list,
            apply_triage_suggestions=bool(args.apply_triage_suggestions),
        )
        print(
            f"📋 groups.csv にテスト結果を自動反映しました "
            f"(状態={fb['group']['phase_status']}, 所要時間={elapsed_sec:.1f}s, "
            f"エラー={errors_count}, 警告={len(warnings_list)}, 413縮小DB={len(fb['detected_413'])})"
        )
        if fb["triage_updated"]:
            print(f"   🔧 db_triage.csv へ 413縮小DBの推奨注記を {fb['triage_updated']} 件反映しました。")

    # 本番事前転送のステータス更新
    if args.env == "prod" and phase == "pre" and not zip_delta_failed_items:
        update_group_fields(proj_dir, args.group_id, {"phase_status": "pre_transferred"})

    # 最終移行時の Notion 移行済みコールアウト付与（--no-notion-mark 時はスキップ、--defer-notion-mark 時はキュー保存）
    if phase == "final" and not zip_delta_failed_items:
        nm_cfg = cfg.get("notion_mark") or {}
        should_mark = bool(nm_cfg.get("enabled_on_final", True)) and not bool(args.no_notion_mark)
        should_defer_mark = bool(getattr(args, "defer_notion_mark", False)) or bool(nm_cfg.get("defer_by_default", False))
        if should_mark and should_defer_mark:
            mark_tree = final_tree if final_tree is not None else _extract_group_tree(proj_dir, group, phase="final")
            merged_map = dict(mapping)
            if os.path.exists(paths["registry"]):
                reg_all = load_registry_file(paths["registry"]).get("nodes") or {}
                for k, v in reg_all.items():
                    nk = normalize_notion_id(k) or str(k)
                    if nk not in merged_map and isinstance(v, dict):
                        merged_map[nk] = v
            targets = select_nodes_for_notion_mark(mark_tree, merged_map)
            pending_path = _get_pending_notion_marks_path(paths, args.group_id)
            _save_pending_notion_marks(pending_path, targets, group_id=args.group_id, env=args.env, phase=phase)
            print(
                f"⏭️ Notion 移行済みマーク付与をキューへ退避しました ({len(targets)} 件): {pending_path}\n"
                f"   次のグループの final 転送をすぐ開始できます。別ターミナルまたは後で次を実行してください:\n"
                f"   python project.py mark-notion {args.project_id} {args.group_id} --env {args.env} --apply"
            )
        elif should_mark:
            notion_token = os.getenv("NOTION_TOKEN", "").strip()
            if not notion_token:
                print("⚠️ NOTION_TOKEN が未設定のため、Notion 移行済みコールアウト付与をスキップします。")
            else:
                mark_tree = final_tree if final_tree is not None else _extract_group_tree(proj_dir, group, phase="final")
                # レジストリ全体＋今回mappingをマージしてURL参照元にする
                merged_map = dict(mapping)
                if os.path.exists(paths["registry"]):
                    reg_all = load_registry_file(paths["registry"]).get("nodes") or {}
                    for k, v in reg_all.items():
                        nk = normalize_notion_id(k) or str(k)
                        if nk not in merged_map and isinstance(v, dict):
                            merged_map[nk] = v
                targets = select_nodes_for_notion_mark(mark_tree, merged_map)
                mark_log_path = os.path.join(paths["runs_dir"], f"{run_ts}_{args.group_id}_final_mark.log")
                mark_log, cleanup_mark_log = _setup_project_run_logger(mark_log_path)
                try:
                    mark_log.info(f"Notion 移行済みマーク付与開始: 対象 {len(targets)} 件 (ログ: {mark_log_path})")
                    marker = NotionMigrationMarker(
                        notion_token=notion_token,
                        ledger_path=paths["notion_marked"],
                        callout_template=str(nm_cfg.get("callout_template") or ""),
                        rate_limit_delay=float(nm_cfg.get("rate_limit_delay", 0.35)),
                        workers=int(nm_cfg.get("workers") or 2),
                    )
                    stats = marker.mark_nodes(targets, group_id=args.group_id, dry_run=False)
                    mark_log.info(
                        f"🏷️ Notion 移行済みコールアウト付与完了: "
                        f"対象={stats['total']}, 付与={stats['marked']}, 既存スキップ={stats['skipped']}, 失敗={stats['failed']}"
                    )
                finally:
                    cleanup_mark_log()
        elif args.no_notion_mark:
            print("ℹ️ --no-notion-mark 指定のため、Notion 側コールアウト付与をスキップしました（Notion更新時刻を変更しません）。")

        if args.env == "prod" and not zip_delta_failed_items:
            update_group_fields(proj_dir, args.group_id, {"phase_status": "finalized"})

    if zip_delta_failed_items:
        print(
            f"❌ 差分CSV添付・詳細ページ更新で {len(zip_delta_failed_items)} 件のエラーが発生したため、異常終了します。"
            "レポートの「失敗した項目」を確認し、解消後に再実行してください。"
        )
        return 1

    return 0


def cmd_mark_notion(args: argparse.Namespace) -> int:
    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    cfg = load_project_config(proj_dir)
    nm_cfg = cfg.get("notion_mark") or {}
    apply_flag = bool(getattr(args, "apply", False))
    all_pending = bool(getattr(args, "all_pending", False))
    from_snapshot = bool(getattr(args, "from_snapshot", False))
    rate_delay = float(nm_cfg.get("rate_limit_delay", 0.35))
    raw_workers = getattr(args, "workers", None)
    eff_workers = max(1, int(raw_workers if raw_workers is not None else (nm_cfg.get("workers") or 2)))
    notion_token = os.getenv("NOTION_TOKEN", "").strip()

    if apply_flag and not notion_token:
        print("❌ NOTION_TOKEN が未設定です。")
        return 1

    if eff_workers > 4:
        print(
            f"⚠️ --workers {eff_workers} が指定されています。Notion API は平均 ~3 req/s の制限があるため、"
            f"共有レートリミッタ（間隔 {rate_delay:.2f}s）により実効上限は変わりません（推奨: 1〜4, 既定: 2）。"
        )

    base_paths = get_env_paths(proj_dir, args.env, args.group_id or "_tmp")
    runs_dir = base_paths["runs_dir"]

    target_group_ids: List[str] = []
    if all_pending or not args.group_id:
        if os.path.isdir(runs_dir):
            suffix = "_pending_notion_marks.json"
            for fn in sorted(os.listdir(runs_dir)):
                if fn.endswith(suffix) and os.path.isfile(os.path.join(runs_dir, fn)):
                    target_group_ids.append(fn[: -len(suffix)])
        if not target_group_ids:
            print(f"ℹ️ 保留中の Notion マーク付与キューはありません ({runs_dir})。")
            return 0
    else:
        target_group_ids = [args.group_id]

    cancel_event = threading.Event()
    interrupt_count = {"n": 0}
    installed_handlers = False
    orig_sigint = None
    orig_sigterm = None

    def _handle_stop(_signum: int, _frame: Any) -> None:
        interrupt_count["n"] += 1
        if interrupt_count["n"] == 1:
            cancel_event.set()
            print(
                "\n⏸️ 停止シグナルを受信しました。実行中のリクエスト完了後に台帳を保存して安全に停止します..."
                "（もう一度 Ctrl+C で強制終了）",
                flush=True,
            )
        else:
            print("\n⚠️ 強制終了します。", flush=True)
            raise KeyboardInterrupt

    if apply_flag:
        try:
            orig_sigint = signal.getsignal(signal.SIGINT)
            orig_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, _handle_stop)
            signal.signal(signal.SIGTERM, _handle_stop)
            installed_handlers = True
        except ValueError:
            installed_handlers = False

    any_failed = False
    try:
        for gid in target_group_ids:
            paths = get_env_paths(proj_dir, args.env, gid)
            pending_path = _get_pending_notion_marks_path(paths, gid)
            pending_data = None if from_snapshot else _load_pending_notion_marks(pending_path)
            targets: List[Dict[str, str]] = []
            source_label = ""
            if pending_data is not None:
                targets = [t for t in pending_data["targets"] if isinstance(t, dict) and t.get("notion_id") and t.get("confluence_url")]
                source_label = f"キューファイル ({pending_path})"
            else:
                snap = load_snapshot(paths["snapshot"])
                snap_nodes = (snap or {}).get("nodes") or {}
                reg_nodes = load_registry_file(paths["registry"]).get("nodes") or {} if os.path.exists(paths["registry"]) else {}
                if snap_nodes:
                    targets = _build_notion_mark_targets_from_maps(snap_nodes, transferred_map=reg_nodes)
                    source_label = f"スナップショット＋レジストリ ({paths['snapshot']})"
                elif reg_nodes:
                    targets = _build_notion_mark_targets_from_maps(reg_nodes)
                    source_label = f"レジストリ ({paths['registry']})"
                else:
                    print(f"⚠️ [{gid}] マーク対象ソース（キュー／スナップショット／レジストリ）が見つかりません。")
                    continue

            marker = NotionMigrationMarker(
                notion_token=notion_token or "dry-run",
                ledger_path=paths["notion_marked"],
                callout_template=str(nm_cfg.get("callout_template") or ""),
                rate_limit_delay=rate_delay,
                workers=eff_workers,
                cancel_event=cancel_event,
            )
            already_done = 0
            rem_requests = 0
            rem_targets = 0
            for item in targets:
                nid = normalize_notion_id(item["notion_id"]) or item["notion_id"]
                ent = marker._ledger.get(nid) or {}
                if ent.get("callout_block_id") or ent.get("mark_type") == "db_description":
                    already_done += 1
                else:
                    rem_targets += 1
                    rem_requests += 2 if item.get("node_type") == "database" else 1
            eff_interval = max(rate_delay, 0.45 / eff_workers)
            max_rps = (1.0 / eff_interval) if eff_interval > 0 else float(eff_workers)
            est_sec = rem_requests * eff_interval
            mode_lbl = "APPLY" if apply_flag else "DRY-RUN"
            print(
                f"🏷️ Notion 移行済みマーク付与 ({mode_lbl}) [group={gid}, env={args.env}]: "
                f"ソース={source_label}"
            )
            print(
                f"   対象={len(targets)} 件 (付与済みスキップ={already_done} 件, 残り={rem_targets} 件, "
                f"workers={eff_workers}, 想定上限~{max_rps:.2f} req/s, "
                f"推定所要={est_sec:.1f}s / 約 {est_sec / 60.0:.1f} 分)"
            )
            if not apply_flag:
                continue

            run_ts = time.strftime("%Y%m%d_%H%M%S")
            mark_log_path = os.path.join(paths["runs_dir"], f"{run_ts}_{gid}_mark_notion.log")
            mark_log, cleanup_mark_log = _setup_project_run_logger(mark_log_path)
            try:
                mark_log.info(
                    f"Notion 移行済みマーク付与開始: group={gid}, 対象={len(targets)} 件, "
                    f"workers={eff_workers}, rate_interval={rate_delay:.2f}s (ログ: {mark_log_path})"
                )
                stats = marker.mark_nodes(
                    targets,
                    group_id=gid,
                    dry_run=False,
                    workers=eff_workers,
                    cancel_event=cancel_event,
                )
                mark_log.info(
                    f"🏷️ Notion 移行済みマーク付与{'中断' if marker.last_cancelled else '完了'} [group={gid}]: "
                    f"対象={stats['total']}, 付与={stats['marked']}, 既存スキップ={stats['skipped']}, "
                    f"失敗={stats['failed']}"
                )
            finally:
                cleanup_mark_log()

            if marker.last_cancelled or cancel_event.is_set():
                rem_after = max(0, stats["total"] - (stats["marked"] + stats["skipped"] + stats["failed"]))
                resume_target = "--all-pending" if (all_pending or not args.group_id) else gid
                resume_cmd = (
                    f"python project.py mark-notion {args.project_id} "
                    f"{resume_target} --env {args.env} --workers {eff_workers} --apply"
                )
                print(
                    f"⏸️ [{gid}] 安全に停止しました（残り {rem_after} 件）。台帳は保存済み、キューも保持しています。\n"
                    f"   再開コマンド（--workers を変更して並行数を調整可能）:\n"
                    f"   {resume_cmd}"
                )
                return 130

            if stats["failed"] == 0:
                if pending_data is not None and os.path.exists(pending_path):
                    try:
                        os.remove(pending_path)
                        print(f"🧹 完了済みキューファイルを削除しました: {pending_path}")
                    except Exception:
                        pass
            else:
                any_failed = True
                print(
                    f"⚠️ [{gid}] {stats['failed']} 件の付与に失敗しました。"
                    f"キューは保持されているため、再実行すれば未付与分のみリトライします。"
                )
    finally:
        if installed_handlers:
            try:
                signal.signal(signal.SIGINT, orig_sigint)
                signal.signal(signal.SIGTERM, orig_sigterm)
            except ValueError:
                pass

    if not apply_flag:
        print("💡 実際に Notion へマークを付与するには --apply を付けて実行してください。")
    return 1 if any_failed else 0


def cmd_rollback(args: argparse.Namespace) -> int:
    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    apply_flag = bool(args.apply)
    skip_conf_del = bool(getattr(args, "skip_confluence_delete", False))
    conf_client = _build_confluence_client_from_env() if (apply_flag and not skip_conf_del) else None
    notion_token = os.getenv("NOTION_TOKEN", "").strip() if apply_flag else ""

    res = rollback_group(
        project_dir=proj_dir,
        env=args.env,
        group_id=args.group_id,
        phase=args.phase,
        apply=apply_flag,
        confluence_client=conf_client,
        notion_token=notion_token,
        skip_confluence_delete=skip_conf_del,
    )
    mode_label = "DRY-RUN (確認のみ)" if res["dry_run"] else "APPLY (実行完了)"
    print(f"↩️ ロールバック [{mode_label}] project={args.project_id} group={args.group_id} env={args.env} phase={args.phase}")
    print(f"   対象マニフェスト数: {res['manifests_matched']}")
    if res.get("skip_confluence_delete"):
        print(f"   Confluence削除: スキップ (--skip-confluence-delete, 対象参考={res['confluence_planned']}件)")
    else:
        print(
            f"   Confluence削除: 対象={res['confluence_planned']}, "
            f"削除済={res['confluence_deleted']}, 失敗={len(res['confluence_failed'])}"
        )
    if res["confluence_failed"]:
        for cf in res["confluence_failed"][:20]:
            print(f"     ⚠️ 削除失敗: [{cf.get('node_type')}] {cf.get('title')} (ID: {cf.get('confluence_id')})")
    nm = res["notion_unmark"]
    print(
        f"   Notionコールアウト削除: 対象={nm['planned']}, "
        f"削除済={nm['deleted']}, 失敗={nm['failed']}"
    )
    print(f"   レジストリ除去対象: {res['registry_removed_count']}件")
    if res["registry_backup_path"]:
        print(f"   レジストリバックアップ: {res['registry_backup_path']}")
    if res["removed_files"]:
        print(f"   削除ファイル: {', '.join(res['removed_files'])}")
    if res["dry_run"]:
        print("💡 実際に取り消しを実行するには --apply を付けて再実行してください。")
    return 0


def _collect_group_checkpoint_paths(paths: Dict[str, str], group_id: str) -> List[str]:
    """グループの通常・auto-split・過去retry用チェックポイントパスをすべて収集する。"""
    cp_main = paths.get("checkpoint") or ""
    cp_dir = os.path.dirname(os.path.abspath(cp_main)) if cp_main else ""
    candidates: List[str] = [cp_main] if cp_main else []
    if cp_dir and os.path.isdir(cp_dir):
        candidates.extend(sorted(glob.glob(os.path.join(cp_dir, f"{group_id}_checkpoint*.json"))))
        candidates.extend(sorted(glob.glob(os.path.join(cp_dir, f"{group_id}_retry_*.json"))))
    out: List[str] = []
    seen_abs: Set[str] = set()
    for p in candidates:
        if not p:
            continue
        ap = os.path.abspath(p)
        if ap in seen_abs:
            continue
        seen_abs.add(ap)
        out.append(p)
    return out


def _collect_subtree_descendant_ids(node: Any) -> Set[str]:
    """node 自身を除く全子孫ノードの正規化ID集合を返す。"""
    out: Set[str] = set()

    def _walk(cur: Any) -> None:
        for ch in (getattr(cur, "children", None) or []):
            cid = normalize_notion_id(getattr(ch, "id", "")) or str(getattr(ch, "id", "") or "")
            if cid:
                out.add(cid)
            _walk(ch)

    _walk(node)
    return out


_RE_REGISTRY_NODE_SUFFIX = re.compile(r"__(?:wrapper|details(?:__\d+)?|subpages)$")


def _strip_registry_node_suffix(nid: str) -> str:
    raw = str(nid or "").strip()
    return _RE_REGISTRY_NODE_SUFFIX.sub("", raw)


def _resolve_notion_id_from_confluence_id(
    query: str,
    reg_nodes: Dict[str, Any],
) -> Optional[Tuple[str, str]]:
    """Confluence ページ/DB ID から registry.json を逆引きし、(正規化Notion ID, タイトル) を返す。"""
    q_s = str(query or "").strip()
    if not q_s or not reg_nodes:
        return None
    direct_base: List[Tuple[str, str]] = []
    direct_suffixed: List[Tuple[str, str]] = []
    linked_hits: List[Tuple[str, str]] = []
    seen_base: Set[str] = set()

    for raw_k, ent in reg_nodes.items():
        if not isinstance(ent, dict):
            continue
        k_s = str(raw_k or "").strip()
        if not k_s:
            continue
        base_k = _strip_registry_node_suffix(k_s)
        norm_base = normalize_notion_id(base_k) or base_k
        is_suffixed = base_k != k_s
        title_s = str(ent.get("title") or "").strip()
        ent_cid = str(ent.get("confluence_id") or "").strip()

        if ent_cid == q_s:
            # 集約ページ内の複数行エントリ (aggregated_anchor あり) は DB 本体 / __details より優先度を下げる
            is_agg_member = bool(ent.get("aggregated_anchor") or ent.get("aggregated_page_title"))
            if not is_suffixed and not is_agg_member:
                if norm_base not in seen_base:
                    seen_base.add(norm_base)
                    direct_base.append((norm_base, title_s))
            elif is_suffixed:
                direct_suffixed.append((norm_base, title_s))
            continue

        if (
            str(ent.get("wrapper_page_id") or "").strip() == q_s
            or str(ent.get("aggregated_detail_page_id") or "").strip() == q_s
            or any(
                isinstance(pm, dict) and str(pm.get("confluence_id") or "").strip() == q_s
                for pm in (ent.get("aggregated_detail_pages") or [])
            )
        ):
            linked_hits.append((norm_base, title_s))

    for bucket in (direct_base, linked_hits, direct_suffixed):
        if bucket:
            return bucket[0]
    return None


def _resolve_redo_target_specs(
    group_tree: Any,
    queries: List[str],
    reg_nodes: Dict[str, Any],
    group_parent_id: str,
) -> List[Dict[str, Any]]:
    """指定された --subtree-id クエリ群（Notion ID / Confluence ID / 一意タイトル）をグループツリーから解決し、親Confluence IDと重複排除済み一覧を返す。"""
    raw_specs: List[Dict[str, Any]] = []
    seen_root_ids: Set[str] = set()
    for q in queries:
        try:
            target_node, parent_node = find_subtree_with_parent(group_tree, q)
        except ValueError as orig_err:
            # 1) __wrapper / __details / __subpages 付き Notion ID ならベース ID で再検索
            stripped_q = _strip_registry_node_suffix(q)
            if stripped_q and stripped_q != q:
                try:
                    target_node, parent_node = find_subtree_with_parent(group_tree, stripped_q)
                    print(f"ℹ️ サフィックス付きID '{q}' をベース Notion ID '{stripped_q}' として解決しました。")
                except ValueError:
                    target_node = None
                    parent_node = None
            else:
                target_node = None
                parent_node = None

            # 2) Confluence ID として registry.json から Notion ID へ逆引き
            if target_node is None:
                rev_hit = _resolve_notion_id_from_confluence_id(q, reg_nodes)
                if rev_hit is not None:
                    rev_nid, rev_title = rev_hit
                    try:
                        target_node, parent_node = find_subtree_with_parent(group_tree, rev_nid)
                        print(
                            f"ℹ️ Confluence ID '{q}' をレジストリから Notion ID '{rev_nid}'"
                            f"{f' [{rev_title}]' if rev_title else ''} へ逆引きしました。"
                        )
                    except ValueError:
                        raise ValueError(
                            f"Confluence ID '{q}' はレジストリ上で Notion ID '{rev_nid}'"
                            f"{f' [{rev_title}]' if rev_title else ''} に対応していますが、"
                            f"対象ZIPツリー内に見つかりません。"
                            f"（pre 転送後の追加ページの場合は --phase final を指定するか、対象グループを確認してください）"
                        )
                else:
                    raise orig_err
        t_nid = normalize_notion_id(getattr(target_node, "id", "")) or str(getattr(target_node, "id", "") or "")
        if t_nid in seen_root_ids:
            continue
        seen_root_ids.add(t_nid)
        is_group_top = parent_node is None or bool(getattr(parent_node, "_is_virtual_container", False))
        parent_warning = ""
        if is_group_top:
            resolved_parent_id = (group_parent_id or "").strip()
            parent_label = f"グループ親設定 ({resolved_parent_id or 'スペースルート'})"
        else:
            p_raw = str(getattr(parent_node, "id", "") or "")
            p_nid = normalize_notion_id(p_raw) or p_raw
            p_entry = reg_nodes.get(p_nid) or reg_nodes.get(p_raw)
            if isinstance(p_entry, dict) and str(p_entry.get("confluence_id") or "").strip():
                resolved_parent_id = str(p_entry["confluence_id"]).strip()
                parent_label = f"registry一致 [{getattr(parent_node, 'title', '')}] -> {resolved_parent_id}"
            else:
                resolved_parent_id = ""
                parent_label = f"registry未検出 [{getattr(parent_node, 'title', '')}] (タイトル自動解決フォールバック)"
                parent_warning = (
                    f"ZIP上の親ノード [{getattr(parent_node, 'title', '')}] (ID: {p_raw}) が "
                    f"registry.json に見つかりません。migrate.py 側でタイトル検索またはデフォルト親配置になります。"
                )
        raw_specs.append({
            "query": q,
            "target_node": target_node,
            "parent_node": parent_node,
            "target_id": t_nid or str(getattr(target_node, "id", "") or ""),
            "target_title": str(getattr(target_node, "title", "") or ""),
            "resolved_parent_id": resolved_parent_id,
            "parent_label": parent_label,
            "parent_warning": parent_warning,
            "descendant_ids": _collect_subtree_descendant_ids(target_node),
        })

    # 他ターゲット配下に包含されるサブツリー指定は重複ロールバック/再移行を避けるため除外
    all_strict_descendants: Set[str] = set()
    for spec in raw_specs:
        all_strict_descendants.update(spec["descendant_ids"])
    filtered: List[Dict[str, Any]] = []
    for spec in raw_specs:
        if spec["target_id"] in all_strict_descendants:
            print(
                f"ℹ️ [{spec['target_title']}] (ID: {spec['target_id']}) は別の指定サブツリー配下に含まれるため個別処理を省略します。"
            )
            continue
        filtered.append(spec)
    return filtered


def cmd_redo_subtree(args: argparse.Namespace) -> int:
    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    cfg = load_project_config(proj_dir)
    group = get_group(proj_dir, args.group_id)
    phase = args.phase or "pre"
    paths = get_env_paths(proj_dir, args.env, args.group_id)
    apply_flag = bool(args.apply)
    skip_rollback = bool(getattr(args, "skip_rollback", False))
    no_snapshot_sync = bool(getattr(args, "no_snapshot_sync", False))
    queries = normalize_subtree_queries(getattr(args, "subtree_id", None))
    if not queries:
        print("❌ --subtree-id が指定されていません。")
        return 1

    group_space, group_parent_id, _ = _resolve_env_space_and_parent(cfg, group, args.env)
    group_tree = _extract_group_tree(proj_dir, group, phase=phase)
    reg_nodes = (
        load_registry_file(paths["registry"], default_space_key=group_space).get("nodes") or {}
        if os.path.exists(paths["registry"])
        else {}
    )
    try:
        target_specs = _resolve_redo_target_specs(group_tree, queries, reg_nodes, group_parent_id)
    except ValueError as e:
        print(f"❌ サブツリー特定エラー: {e}")
        return 1
    if not target_specs:
        print("❌ 実行対象となるサブツリーがありません。")
        return 1

    delete_client = None
    if apply_flag and not skip_rollback:
        try:
            delete_client = _build_nonscope_confluence_client_from_env()
        except RuntimeError as e:
            print(f"❌ {e}")
            return 1

    mode_label = "APPLY" if apply_flag else "DRY-RUN"
    print(f"🔁 サブツリー再移行 ({mode_label}) [{args.env}/{phase}] グループ={args.group_id}:")
    for spec in target_specs:
        print(f"  - 対象: [{spec['target_title']}] (ID: {spec['target_id']}) / 配置親: {spec['parent_label']}")
        if spec["parent_warning"]:
            print(f"    ⚠️ {spec['parent_warning']}")

    # Step 1 のロールバック前に旧レジストリ状態を控え、再移行後の旧ID→新ID参照張り替えに使う
    pre_redo_reg_nodes: Dict[str, Any] = dict(reg_nodes)

    run_ts = time.strftime("%Y%m%d_%H%M%S")
    total_reverted_refs = 0
    total_revert_pages = 0

    # Step 1: サブツリー単位ロールバック（デフォルト実行、--skip-rollback 時のみ省略）
    if skip_rollback:
        print("⏭️ --skip-rollback 指定のため、Confluence削除およびレジストリ除去をスキップします。")
    else:
        cp_paths = _collect_group_checkpoint_paths(paths, args.group_id)
        primary_cp = cp_paths[0] if cp_paths else paths["checkpoint"]
        extra_cps = cp_paths[1:] if len(cp_paths) > 1 else []
        if apply_flag and os.path.exists(paths["registry"]):
            reg_backup_path = f"{paths['registry']}.bak_{run_ts}"
            shutil.copy2(paths["registry"], reg_backup_path)
            print(f"💾 レジストリをバックアップしました: {reg_backup_path}")

        for spec in target_specs:
            rb_res = rollback_subtree_migration(
                target_node=spec["target_node"],
                registry_path=paths["registry"],
                delete_client=delete_client,
                space_key=group_space,
                parent_node=spec["parent_node"],
                dry_run=not apply_flag,
                checkpoint_path=primary_cp,
                extra_checkpoint_paths=extra_cps,
            )
            rb_mode = "完了" if apply_flag else "予定(DRY-RUN)"
            print(f"🧹 サブツリー削除 [{spec['target_title']}] ({rb_mode}):")
            print(f"  • 削除対象ページ/DB : {len(rb_res['delete_targets'])} 件 (実行済: {rb_res['deleted_count']} 件)")
            for dt in rb_res["delete_targets"][:10]:
                print(f"     - [{'DB' if dt['is_database'] else 'Page'}] {dt['title']} (ID: {dt['confluence_id']})")
            if len(rb_res["delete_targets"]) > 10:
                print(f"     ... 他 {len(rb_res['delete_targets']) - 10} 件")
            print(
                f"  • 未展開ブロックへ戻した参照: {rb_res['reverted_refs_count']} 件 "
                f"(対象残存ページ: {rb_res['revert_pages_count']} 件)"
            )
            if rb_res.get("cleaned_checkpoints"):
                print(f"  • チェックポイント掃除: {len(rb_res['cleaned_checkpoints'])} ファイル更新")
            total_reverted_refs += int(rb_res.get("reverted_refs_count") or 0)
            total_revert_pages += int(rb_res.get("revert_pages_count") or 0)
            if rb_res["failed_deletes"]:
                print(f"  ❌ 削除失敗 ({len(rb_res['failed_deletes'])} 件) のため再移行を中断します:")
                for fd in rb_res["failed_deletes"]:
                    print(f"     - {fd['title']} ({fd['confluence_id']}): {fd['reason']}")
                return 1

    # ロールバック後のレジストリ既存IDを記録（今回作成分のマニフェスト差分算出用）
    post_rollback_reg_ids: Set[str] = set()
    if os.path.exists(paths["registry"]):
        reg_mid = load_registry_file(paths["registry"], default_space_key=group_space)
        for k in (reg_mid.get("nodes") or {}).keys():
            nk = normalize_notion_id(k) or str(k)
            post_rollback_reg_ids.add(nk)

    # Step 2: タイトルルール更新 + migrate.py --subtree-id で対象サブツリーのみ再移行
    ensure_project_title_rules_up_to_date(proj_dir, env=args.env, phase=phase)
    extra_args = _collect_migrate_extra_args(args)
    os.makedirs(paths["runs_dir"], exist_ok=True)
    report_dir = os.path.join(paths["runs_dir"], f"{run_ts}_{args.group_id}_{phase}_redo_reports")
    os.makedirs(report_dir, exist_ok=True)
    extra_with_report = [*extra_args, "--debug-report-dir", report_dir]
    if os.getenv("NOTION_TOKEN", "").strip() and "--hydrate-missing-attachments-via-api" not in extra_with_report:
        extra_with_report.append("--hydrate-missing-attachments-via-api")
    if not any(a == "--backward-resolve-scope" or a.startswith("--backward-resolve-scope=") for a in extra_with_report):
        extra_with_report.extend(["--backward-resolve-scope", "current_run"])

    # 同一の配置親ごとにバッチ化して実行（通常は1バッチ）
    parent_batches: Dict[str, List[Dict[str, Any]]] = {}
    for spec in target_specs:
        parent_batches.setdefault(spec["resolved_parent_id"], []).append(spec)

    cp_dir = os.path.dirname(os.path.abspath(paths["checkpoint"])) or os.path.join(paths["env_dir"], "checkpoints")
    os.makedirs(cp_dir, exist_ok=True)
    migrate_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrate.py")

    total_wall_elapsed = 0.0
    last_mapping: Dict[str, Dict[str, Any]] = {}
    multi_batch = len(parent_batches) > 1
    for b_idx, (parent_cid, specs_in_batch) in enumerate(parent_batches.items(), start=1):
        suffix = f"_b{b_idx}" if multi_batch else ""
        retry_cp = os.path.join(cp_dir, f"{args.group_id}_retry_{run_ts}{suffix}.json")
        cli_args = build_migrate_cli_args(
            project_dir=proj_dir,
            group_id=args.group_id,
            env=args.env,
            phase=phase,
            dry_run=not apply_flag,
            extra_args=extra_with_report,
            override_subtree_ids=[s["target_id"] for s in specs_in_batch],
            override_parent_id=parent_cid,
            override_checkpoint_path=retry_cp,
        )
        cmd = [sys.executable, migrate_script, *cli_args]
        batch_lbl = f" (バッチ {b_idx}/{len(parent_batches)})" if multi_batch else ""
        print(f"🚀 サブツリー再移行を実行します [{args.env}/{phase}]{batch_lbl}: {' '.join(cmd)}")
        t0 = time.time()
        proc = subprocess.run(cmd)
        total_wall_elapsed += time.time() - t0
        if proc.returncode != 0:
            print(f"❌ migrate.py が終了コード {proc.returncode} で終了しました。")
            return int(proc.returncode)
        if apply_flag:
            batch_map, _ = _load_migration_result_mapping("migration_result.json")
            for k, v in (batch_map or {}).items():
                nk = normalize_notion_id(k) or str(k)
                if isinstance(v, dict):
                    last_mapping[nk] = v

    if not apply_flag:
        print("💡 実際にサブツリーの削除と再移行を実行するには --apply を付けて再実行してください。")
        return 0

    # Step 3: マニフェスト保存 + pre_snapshot.json インプロセス同期
    reg_after_nodes: Dict[str, Any] = {}
    if os.path.exists(paths["registry"]):
        reg_after_nodes = load_registry_file(paths["registry"], default_space_key=group_space).get("nodes") or {}
    merged_after = dict(reg_after_nodes)
    for k, v in last_mapping.items():
        merged_after[k] = v

    created_nodes = _diff_created_nodes(post_rollback_reg_ids, merged_after)
    errors_count, warnings_list = _collect_warnings_and_errors_from_report_dir(report_dir)
    manifest_path = save_run_manifest(
        project_dir=proj_dir,
        env=args.env,
        group_id=args.group_id,
        phase=phase,
        created_nodes=created_nodes,
        elapsed_sec=total_wall_elapsed,
        errors_count=errors_count,
        warnings_count=len(warnings_list),
        warnings_list=warnings_list,
    )
    print(f"📝 実行マニフェストを保存しました: {manifest_path} (再作成ノード: {len(created_nodes)}件)")

    if no_snapshot_sync:
        print("⏭️ --no-snapshot-sync 指定のため、スナップショット更新をスキップしました。")
    elif phase in ("pre", "final"):
        try:
            snap_map = {
                (normalize_notion_id(k) or str(k)): v
                for k, v in reg_after_nodes.items()
                if isinstance(v, dict)
            }
            snapshot = build_tree_snapshot(group_tree, migration_map=snap_map, group_id=args.group_id)
            save_snapshot(paths["snapshot"], snapshot)
            print(f"📸 スナップショットを同期しました: {paths['snapshot']} ({len(snapshot['nodes'])}ノード)")
        except Exception as e:
            print(f"⚠️ スナップショット同期に失敗しました: {e}")

    if total_reverted_refs > 0:
        print(
            f"ℹ️ ロールバック時に他ページ上の参照 {total_reverted_refs} 件 ({total_revert_pages} ページ) を未展開ブロックへ差し戻しています。\n"
            f"   必要に応じて次回の差分移行 (phase final) または `python migrate.py --fix-unresolved-refs --registry {paths['registry']}` 等で再解決してください。"
        )

    # Step 4: resolved_references に履歴が無い通常リンク/埋め込みビューも含め、
    #         ツリー blocks 走査 + CQL 全文検索で旧 Confluence ID -> 新 Confluence ID を張り替える（DB/ページ共通）
    recreated_id_map: Dict[str, Tuple[str, str]] = {}
    recreated_nids: Set[str] = set()
    recreated_new_cids: Set[str] = set()
    for raw_nid, old_ent in pre_redo_reg_nodes.items():
        if not isinstance(old_ent, dict):
            continue
        old_cid = str(old_ent.get("confluence_id") or "").strip()
        if not old_cid:
            continue
        nk = normalize_notion_id(raw_nid) or str(raw_nid)
        new_ent = merged_after.get(nk) or merged_after.get(raw_nid)
        if not isinstance(new_ent, dict):
            continue
        new_cid = str(new_ent.get("confluence_id") or "").strip()
        new_url = str(new_ent.get("url") or "").strip()
        if new_cid and new_cid != old_cid:
            recreated_id_map[old_cid] = (new_cid, new_url)
            recreated_nids.add(nk)
            recreated_new_cids.add(new_cid)
        for aux_key in ("wrapper_page_id", "aggregated_detail_page_id"):
            old_aux = str(old_ent.get(aux_key) or "").strip()
            new_aux = str(new_ent.get(aux_key) or "").strip()
            if old_aux and new_aux and old_aux != new_aux:
                aux_url = str(new_ent.get("aggregated_detail_page_url") or "") if aux_key == "aggregated_detail_page_id" else ""
                recreated_id_map[old_aux] = (new_aux, aux_url)
                recreated_new_cids.add(new_aux)

    skip_ref_refresh = bool(getattr(args, "skip_ref_refresh", False))
    if skip_ref_refresh:
        print("⏭️ --skip-ref-refresh 指定のため、旧ID→新ID の参照張り替えをスキップします。")
    elif recreated_id_map:
        conf_url = os.getenv("CONFLUENCE_URL", "").strip()
        conf_api_url = os.getenv("CONFLUENCE_API_URL", "").strip()
        scoped_user = os.getenv("CONFLUENCE_SCOPED_USERNAME", "").strip()
        scoped_token = os.getenv("CONFLUENCE_SCOPED_API_TOKEN", "").strip()
        conf_user = scoped_user or os.getenv("CONFLUENCE_USERNAME", "").strip()
        conf_token = scoped_token or os.getenv("CONFLUENCE_API_TOKEN", "").strip()
        if conf_url and conf_user and conf_token:
            try:
                import threading as _th
                from src.importer import ConfluenceImporter

                if delete_client is not None:
                    imp_ref = ConfluenceImporter.__new__(ConfluenceImporter)
                    imp_ref.client = delete_client
                    imp_ref.space_key = group_space
                    imp_ref._lock = _th.RLock()
                    imp_ref.migration_map = {}
                else:
                    imp_ref = ConfluenceImporter(
                        url=conf_url,
                        username=conf_user,
                        token=conf_token,
                        space_key=group_space,
                        metadata_template="",
                        api_url=conf_api_url or None,
                    )
                imp_ref.external_migration_map = merged_after
                imp_ref._recreated_db_id_map = recreated_id_map
                imp_ref._recreated_db_notion_ids = recreated_nids
                ref_upd_cnt = imp_ref._refresh_recreated_db_references_on_skipped_pages(
                    updated_in_pass2_cids=recreated_new_cids,
                    root_node=group_tree,
                    progress_callback=lambda msg: print(f"   {msg}", flush=True),
                )
                print(
                    f"🔗 旧ID→新ID の参照張り替え完了: {ref_upd_cnt} ページ更新 "
                    f"(対象ノードID={len(recreated_id_map)}件, DB/ページ共通)"
                )
            except Exception as ref_err:
                print(f"⚠️ 旧ID→新ID の参照張り替えをスキップしました: {ref_err}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="project.py",
        description="Notion to Confluence 移行プロジェクト管理CLI",
    )
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ (デフォルト: projects)")
    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="移行プロジェクトを初期化")
    p_init.add_argument("project_id", help="プロジェクトID (例: fy2026_corp_mig)")
    p_init.add_argument("--test-space", default="", help="テスト移行先 Confluence スペースキー")
    p_init.add_argument("--prod-space", default="", help="本番移行先 Confluence スペースキー")
    p_init.add_argument("--test-parent-id", default="", help="テスト移行先の親ページID")
    p_init.add_argument("--prod-parent-id", default="", help="本番移行先の親ページID")
    p_init.set_defaults(func=cmd_init)

    # add-group
    p_add = sub.add_parser("add-group", help="エクスポートグループを groups.csv に追加")
    p_add.add_argument("project_id", help="プロジェクトID")
    p_add.add_argument("group_id", help="グループID (例: grp_sales)")
    p_add.add_argument("--name", default="", help="グループ表示名")
    p_add.add_argument("--planned-date", default="", help="本番移行予定日 (YYYY-MM-DD)")
    p_add.add_argument("--pre-exported-at", default="", help="事前エクスポート開始時刻 (ISO 8601 例: 2026-07-09T09:50:00+09:00)")
    p_add.add_argument("--source-type", choices=["zip_dir", "zip"], default="zip_dir", help="ソース種別")
    p_add.add_argument("--pre-source", default="", help="事前転送用ZIP/ディレクトリ相対パス")
    p_add.add_argument("--final-source", default="", help="最終転送用ZIP/ディレクトリ相対パス")
    p_add.add_argument("--subtree-ids", default="", help="対象サブツリーID (カンマ区切り)")
    p_add.add_argument("--exclude-child-subtrees", action="store_true", help="子サブツリーを除外")
    p_add.add_argument("--space", "--confluence-space", dest="space", default="", help="グループ固有の本番移行先 Confluence スペースキー")
    p_add.add_argument("--parent-id", "--confluence-parent-id", dest="parent_id", default="", help="グループ固有の本番移行先親ページID")
    p_add.add_argument("--test-space", default="", help="グループ固有のテスト移行先 Confluence スペースキー")
    p_add.add_argument("--test-parent-id", default="", help="グループ固有のテスト移行先親ページID")
    p_add.add_argument("--page-workers", type=int, default=None, help="ページ並列ワーカー数")
    p_add.add_argument("--max-db-create-cells", type=int, default=None, help="DB最大セル数上限")
    p_add.add_argument("--no-enrich", action="store_true", help="APIエンリッチを無効化")
    p_add.add_argument("--notes", default="", help="備考")
    p_add.set_defaults(func=cmd_add_group)

    # status
    p_st = sub.add_parser("status", help="プロジェクト全グループのステータスとテスト実績を表示")
    p_st.add_argument("project_id", help="プロジェクトID")
    p_st.set_defaults(func=cmd_status)

    # split-status
    p_ss = sub.add_parser(
        "split-status",
        help="auto-split のバッチ進捗・実行中ジョブ状態（チェックポイント含む）を確認する",
    )
    p_ss.add_argument("project_id", help="プロジェクトID")
    p_ss.add_argument("group_id", nargs="?", default=None, help="グループID（省略時は該当環境・フェーズの全グループ）")
    p_ss.add_argument("--env", choices=["test", "prod"], default="test", help="対象環境 (test または prod)")
    p_ss.add_argument("--phase", choices=["pre", "final"], default="pre", help="対象フェーズ (pre または final)")
    p_ss.add_argument("--all", action="store_true", help="全バッチ一覧を省略せず表示")
    p_ss.add_argument("--json", action="store_true", help="JSON形式で出力")
    p_ss.set_defaults(func=cmd_split_status)

    def _add_enrich_override_args(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument(
            "--enrich-skip-row-query",
            action="store_true",
            help="API補完時、DBごとのレコード全件再取得 (/databases/{id}/query) をスキップして高速化する",
        )
        subparser.add_argument(
            "--enrich-workers",
            type=int,
            default=None,
            help="API補完の並列ワーカー数 (migrate.py --enrich-workers へ転送)",
        )
        subparser.add_argument(
            "--enrich-rate-limit",
            type=float,
            default=None,
            help="API補完の1秒あたり最大リクエスト数 (migrate.py --enrich-rate-limit へ転送)",
        )
        subparser.add_argument(
            "--auto-static-table",
            action="store_true",
            help="小規模・未参照DBをネイティブDBではなく固定HTMLテーブル(static_table)として自動判定・移行する",
        )
        subparser.add_argument(
            "--static-table-max-rows",
            type=int,
            default=None,
            help="--auto-static-table の最大レコード行数上限 (既定: 100)",
        )
        subparser.add_argument(
            "--static-table-max-cols",
            type=int,
            default=None,
            help="--auto-static-table の最大カラム列数上限 (既定: 15)",
        )

    # triage
    p_tr = sub.add_parser("triage", help="グループのDBトリアージCSVを出力")
    p_tr.add_argument("project_id", help="プロジェクトID")
    p_tr.add_argument("group_id", help="グループID")
    p_tr.add_argument("--env", choices=["test", "prod"], default="test")
    p_tr.add_argument("--phase", choices=["pre", "final"], default="pre")
    _add_enrich_override_args(p_tr)
    p_tr.set_defaults(func=cmd_triage)

    # triage-set
    p_ts = sub.add_parser(
        "triage-set",
        help="階層パス・親DB・DBレコード配下・DB名パターンを条件に db_triage.csv の移行方式を一括設定する",
    )
    p_ts.add_argument("project_id", help="プロジェクトID")
    p_ts.add_argument("group_id", help="グループID")
    p_ts.add_argument("--phase", choices=["pre", "final"], default="pre", help="ソース参照フェーズ")
    p_ts.add_argument(
        "--mode",
        default="static_table",
        choices=["static_table", "csv_only", "aggregated", "individual", "skip", "consolidate"],
        help="一括設定する移行方式 (デフォルト: static_table)",
    )
    p_ts.add_argument("--subtree", action="append", default=[], help="配下に絞り込む祖先サブツリー(タイトル完全一致またはNotion ID。複数指定可)")
    p_ts.add_argument("--path-contains", action="append", default=[], help="祖先パスに含まれるべき文字列(複数指定時はAND一致)")
    p_ts.add_argument("--parent-db", action="append", default=[], help="祖先DBのタイトルまたはNotion ID(複数指定時はOR一致)")
    p_ts.add_argument("--under-db-row", action="store_true", help="DBレコード(database_row)配下に配置されたDBのみ対象(--parent-db併用時はそのDBの行配下に限定)")
    p_ts.add_argument("--title-exact", default=None, help="対象DBタイトルの完全一致指定")
    p_ts.add_argument("--title-contains", action="append", default=[], help="対象DBタイトルの部分一致文字列(複数指定時はAND一致)")
    p_ts.add_argument("--title-regex", default=None, help="対象DBタイトルの正規表現パターン")
    p_ts.add_argument("--max-rows", type=int, default=None, help="レコード行数上限フィルタ")
    p_ts.add_argument("--max-cols", type=int, default=None, help="カラム列数上限フィルタ")
    p_ts.add_argument("--exclude-referenced", action="store_true", help="他ページ埋め込みや他DBからのカラム参照があるDBを除外")
    p_ts.add_argument("--only-current-mode", action="append", default=[], help="現在この方式の行だけ更新する (例: aggregated)")
    p_ts.add_argument("--consolidate-target", default="", help="--mode consolidate 時の統合先DB ID")
    p_ts.add_argument("--max-db-create-cells", type=int, default=None, help="max_db_create_cells も同時に上書きする場合の数値")
    p_ts.add_argument("--no-step1-cache", action="store_true", help="Step 1 キャッシュを使わず ZIP から再解析")
    p_ts.add_argument("--apply", action="store_true", help="実際に db_triage.csv を書き換える (省略時は DRY-RUN)")
    p_ts.set_defaults(func=cmd_triage_set)

    # finalize-titles
    p_ft = sub.add_parser(
        "finalize-titles",
        help="全グループのtriage集計からスペース横断の重複タイトル(無題含む)を検出しID付与ルールを確定する",
    )
    p_ft.add_argument("project_id", help="プロジェクトID")
    p_ft.add_argument("--env", choices=["test", "prod"], default="test", help="対象環境 (test または prod)")
    p_ft.add_argument("--phase", choices=["pre", "final"], default="pre", help="ソース参照フェーズ")
    p_ft.add_argument(
        "--threshold",
        type=int,
        default=None,
        help="同一スペース内でIDサフィックス付与対象とする合計出現回数閾値 (デフォルト: 5)",
    )
    p_ft.set_defaults(func=cmd_finalize_titles)

    # run
    p_run = sub.add_parser("run", help="テスト移行・事前転送・最終差分移行を実行（デフォルトはDRY-RUN）")
    p_run.add_argument("project_id", help="プロジェクトID")
    p_run.add_argument("group_id", help="グループID")
    p_run.add_argument("--env", choices=["test", "prod"], required=True, help="実行環境 (test または prod)")
    p_run.add_argument("--phase", choices=["pre", "final"], default="pre", help="移行フェーズ (pre または final)")
    p_run.add_argument("--apply", action="store_true", help="実際に移行を実行する（省略時はDRY-RUN）")
    p_run.add_argument(
        "--no-notion-mark",
        action="store_true",
        help="最終移行時にNotion側コールアウト付与をスキップ（本番演習時にNotion更新時刻を変えたくない場合に使用）",
    )
    p_run.add_argument(
        "--defer-notion-mark",
        action="store_true",
        help="phase=final 時の Notion 移行済みマーク付与をキューファイルへ退避して即座に完了させる（後で `project.py mark-notion` で別プロセス実行）",
    )
    p_run.add_argument(
        "--apply-triage-suggestions",
        action="store_true",
        help="テスト移行で413縮小DBを検知した場合、db_triage.csvへ推奨注記を自動追記",
    )
    p_run.add_argument(
        "--via-api",
        action="store_true",
        help="ZIPを再取得せず、Notion API の更新時刻検索で差分のみ転送する（phase=pre 2回目以降・phase=final 対応。差分キャッシュ＋新規DBトリアージCSV連携）",
    )
    p_run.add_argument(
        "--refresh-delta",
        action="store_true",
        help="--via-api 時に保存済み差分キャッシュを破棄して Notion API から再スキャンする",
    )
    p_run.add_argument(
        "--strict-db-query",
        action="store_true",
        help="--via-api 時に検索インデックス遅延補完のため既存DB全件へ /v1/databases/{id}/query を追加実行する（既定はスキップ）",
    )
    p_run.add_argument(
        "--since",
        default="",
        help="--via-api 時の事前エクスポート開始時刻 (ISO 8601 例: 2026-07-09T09:50:00+09:00。groups.csvのpre_exported_at未入力時は必須)",
    )
    p_run.add_argument(
        "--allow-old-since",
        action="store_true",
        help="--since が30日以上前（または事前転送より14日以上前）の場合の安全停止を解除する",
    )
    p_run.add_argument(
        "--full",
        action="store_true",
        help="phase=pre で既存スナップショットが存在する場合でも、差分スキップせず全件フル転送を実行する",
    )
    p_run.add_argument(
        "--auto-split",
        action="store_true",
        help="1,000〜3,000ページ単位のサブツリーバッチへ自動分割し、進捗記録しながら順次実行する",
    )
    p_run.add_argument(
        "--split-min-pages",
        type=int,
        default=1000,
        help="--auto-split 時の1バッチあたり最小目標ページ数 (既定: 1000)",
    )
    p_run.add_argument(
        "--split-max-pages",
        type=int,
        default=3000,
        help="--auto-split 時の1バッチあたり最大目標ページ数 (既定: 3000)",
    )
    p_run.add_argument(
        "--reset-split",
        action="store_true",
        help="既存の自動分割進捗ファイルを破棄して最初から分割計画を作り直す",
    )
    p_run.add_argument(
        "--skip-attachments",
        action="store_true",
        help="軽量移行試験モード: 添付ファイル・画像・カバー・数式画像のアップロードを省略（--env test 専用、DB CSV添付は維持）",
    )
    p_run.add_argument(
        "--allow-skip-attachments-in-prod",
        action="store_true",
        help="本番環境 (--env prod) で --skip-attachments の安全ガードを明示解除する",
    )
    p_run.add_argument(
        "--backfill-in-step2",
        action="store_true",
        help="Step 2 Pass 1 の開始時に Notion API 補完 (api_backfill) をバックグラウンド並列実行し、完了したDBから順に Pass 1 へ投入する",
    )
    p_run.add_argument(
        "--backfill-workers",
        type=int,
        default=None,
        help="--backfill-in-step2 時の並列ワーカー数（migrate.py 既定: 4）",
    )
    p_run.add_argument(
        "--backfill-rate-limit",
        type=float,
        default=None,
        help="--backfill-in-step2 時の Notion API レート上限 req/s（migrate.py 既定: 3.0）",
    )
    p_run.add_argument(
        "--backfill-max-full-scan-rows",
        type=int,
        default=None,
        help="--backfill-in-step2 時の全件スキャン上限行数（migrate.py 既定: 1000）",
    )
    p_run.add_argument(
        "--page-workers",
        type=int,
        default=None,
        help="ページ並列ワーカー数（省略時は groups.csv / project.json の設定値）",
    )
    _add_enrich_override_args(p_run)
    p_run.set_defaults(func=cmd_run)

    # mark-notion
    p_mn = sub.add_parser(
        "mark-notion",
        help="退避したキューまたはスナップショットから Notion 移行済みマークを別プロセスで付与する（デフォルトはDRY-RUN）",
    )
    p_mn.add_argument("project_id", help="プロジェクトID")
    p_mn.add_argument("group_id", nargs="?", default=None, help="グループID（省略時は該当環境の全保留キューを順次処理）")
    p_mn.add_argument("--env", choices=["test", "prod"], required=True, help="対象環境 (test または prod)")
    p_mn.add_argument("--all-pending", action="store_true", help="保留中の全グループキューを順次処理する")
    p_mn.add_argument("--from-snapshot", action="store_true", help="キューを使わずスナップショット＋レジストリから対象を構築する")
    p_mn.add_argument(
        "--workers",
        type=int,
        default=None,
        help="並行ワーカー数（既定: project.json の notion_mark.workers または 2。推奨: 1〜4）",
    )
    p_mn.add_argument("--apply", action="store_true", help="実際に Notion へ移行済みマークを付与する（省略時はDRY-RUN）")
    p_mn.set_defaults(func=cmd_mark_notion)

    # rollback
    p_rb = sub.add_parser("rollback", help="本番演習・テスト移行の取り消し（デフォルトはDRY-RUN）")
    p_rb.add_argument("project_id", help="プロジェクトID")
    p_rb.add_argument("group_id", help="グループID")
    p_rb.add_argument("--env", choices=["test", "prod"], required=True, help="対象環境")
    p_rb.add_argument("--phase", choices=["final", "all"], default="all", help="取り消し対象フェーズ")
    p_rb.add_argument(
        "--skip-confluence-delete",
        action="store_true",
        help="Confluence 側のページ/DB削除と参照差し戻しAPIをスキップし、ローカル状態のみ初期化する（テストスペース作り直し向け）",
    )
    p_rb.add_argument("--apply", action="store_true", help="実際に削除・復元を実行する（省略時はDRY-RUN）")
    p_rb.set_defaults(func=cmd_rollback)

    # redo-subtree
    p_redo = sub.add_parser(
        "redo-subtree",
        help="完了済み環境の一部サブツリーだけを安全に削除・再移行し、スナップショットを同期する（デフォルトはDRY-RUN）",
    )
    p_redo.add_argument("project_id", help="プロジェクトID")
    p_redo.add_argument("group_id", help="グループID")
    p_redo.add_argument("--env", choices=["test", "prod"], required=True, help="対象環境 (test または prod)")
    p_redo.add_argument(
        "--subtree-id",
        action="extend",
        nargs="+",
        required=True,
        help="再移行するサブツリーの Notion ID、Confluence ページ/DB ID、または一意なタイトル（複数指定・カンマ区切り可）",
    )
    p_redo.add_argument("--phase", choices=["pre", "final"], default="pre", help="対象フェーズ (既定: pre)")
    p_redo.add_argument(
        "--skip-rollback",
        action="store_true",
        help="Confluence側の削除・レジストリ除去をスキップして再移行のみ実行する（既に手動削除済みの場合など）",
    )
    p_redo.add_argument(
        "--no-snapshot-sync",
        action="store_true",
        help="再移行後の pre_snapshot.json インプロセス同期をスキップする",
    )
    p_redo.add_argument(
        "--skip-ref-refresh",
        action="store_true",
        help="再移行後の旧ID→新ID 参照張り替え（CQL検索＋ページ本文更新）をスキップする",
    )
    p_redo.add_argument("--apply", action="store_true", help="実際に削除・再移行・スナップショット同期を実行する（省略時はDRY-RUN）")
    _add_enrich_override_args(p_redo)
    p_redo.set_defaults(func=cmd_redo_subtree)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        if getattr(args, "command", None) in ("run", "triage", "redo-subtree"):
            args.extra_args = unknown
        else:
            parser.error(f"unrecognized arguments: {' '.join(unknown)}")
    elif not hasattr(args, "extra_args"):
        args.extra_args = []
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
