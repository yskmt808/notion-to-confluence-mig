#!/usr/bin/env python3
"""
Step 1 ツリー（ZIP または Step 1 キャッシュ .pkl）上の配置パス・親DB・レコード配下・DB名パターンを
もとに、db_triage.csv の migration_mode（例: static_table）を一括設定するスタンドアロンツール。

使用例:
  python scripts/triage_set.py \\
    --zip-dir ./zips \\
    --db-triage reports/db_triage.csv \\
    --subtree "アーカイブ" \\
    --parent-db "案件管理DB" \\
    --under-db-row \\
    --title-exact "進捗確認" \\
    --mode static_table \\
    --apply
"""

from __future__ import annotations

import argparse
import glob
import os
import sys
from typing import List

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.db_triage import (
    VALID_DB_MODES,
    bulk_update_db_triage_csv,
    collect_db_location_index,
    filter_db_location_entries,
)
from src.extractor import extract_subtrees_container, normalize_subtree_queries
from src.html_extractor import MultiZipExtractor, expand_bundle_zips
from src.project_manager import format_bulk_triage_update_report
from src.step1_cache import default_step1_cache_path, load_step1_cache, save_step1_cache


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Step 1 ツリーの階層条件で db_triage.csv の移行方式を一括更新する",
    )
    src_group = parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--zip", dest="zip_paths", action="extend", nargs="+", help="Notion エクスポート ZIP")
    src_group.add_argument("--zip-dir", help="Notion エクスポート ZIP フォルダ")
    parser.add_argument("--db-triage", required=True, help="更新対象の db_triage.csv パス")
    parser.add_argument("--step1-cache", default=None, help="Step 1 キャッシュ (.pkl) パス")
    parser.add_argument("--no-step1-cache", action="store_true", help="Step 1 キャッシュを利用しない")
    parser.add_argument("--root-subtree-id", action="append", default=[], help="ZIP全体から切り出すルートサブツリー (migrate.py --subtree-id 相当)")
    parser.add_argument("--mode", default="static_table", choices=list(VALID_DB_MODES), help="設定する migration_mode")
    parser.add_argument("--subtree", action="append", default=[], help="対象祖先サブツリー (タイトルまたはID)")
    parser.add_argument("--path-contains", action="append", default=[], help="祖先パスに含まれる文字列 (AND)")
    parser.add_argument("--parent-db", action="append", default=[], help="親/祖先 DB のタイトルまたは ID (OR)")
    parser.add_argument("--under-db-row", action="store_true", help="DBレコード (database_row) 配下のDBのみ対象")
    parser.add_argument("--title-exact", default=None, help="DB タイトル完全一致")
    parser.add_argument("--title-contains", action="append", default=[], help="DB タイトル部分一致 (AND)")
    parser.add_argument("--title-regex", default=None, help="DB タイトル正規表現")
    parser.add_argument("--max-rows", type=int, default=None, help="最大行数上限フィルタ")
    parser.add_argument("--max-cols", type=int, default=None, help="最大列数上限フィルタ")
    parser.add_argument("--exclude-referenced", action="store_true", help="他ページ埋め込みや他DBからの参照があるDBを除外")
    parser.add_argument("--only-current-mode", action="append", default=[], help="現在この方式の行のみ更新 (例: aggregated)")
    parser.add_argument("--consolidate-target", default="", help="--mode consolidate 時の統合先 DB ID")
    parser.add_argument("--max-db-create-cells", type=int, default=None, help="max_db_create_cells も同時に上書きする数値")
    parser.add_argument("--apply", action="store_true", help="実際に CSV を書き換える (省略時は DRY-RUN)")

    args = parser.parse_args(argv)
    if args.zip_paths:
        raw_zips = list(args.zip_paths)
    else:
        raw_zips = sorted(glob.glob(os.path.join(args.zip_dir, "*.zip")))
        if not raw_zips:
            print(f"❌ ZIP ファイルが見つかりません: {args.zip_dir}", file=sys.stderr)
            return 1
    zip_files = expand_bundle_zips(raw_zips)

    tree = None
    cache_path = (
        None
        if args.no_step1_cache
        else (args.step1_cache or default_step1_cache_path(zip_files, enriched=False))
    )
    if cache_path:
        tree = load_step1_cache(cache_path, zip_files)
    if tree is None:
        tree = MultiZipExtractor(zip_paths=zip_files).extract_tree()
        if cache_path:
            save_step1_cache(cache_path, zip_files, tree)

    root_subs = normalize_subtree_queries(args.root_subtree_id)
    if root_subs:
        tree, _ = extract_subtrees_container(tree, root_subs)

    loc_index = collect_db_location_index(tree)
    matched = filter_db_location_entries(
        loc_index,
        subtree_queries=args.subtree,
        path_contains=args.path_contains,
        parent_db_queries=args.parent_db,
        under_db_row=bool(args.under_db_row),
        title_exact=args.title_exact,
        title_contains=args.title_contains,
        title_regex=args.title_regex,
        max_rows=args.max_rows,
        max_cols=args.max_cols,
        exclude_referenced=bool(args.exclude_referenced),
    )
    only_modes = {m.strip().lower() for m in (args.only_current_mode or []) if str(m).strip()}
    res = bulk_update_db_triage_csv(
        csv_path=args.db_triage,
        matched_entries=matched,
        target_mode=args.mode,
        only_current_modes=only_modes or None,
        consolidate_target=args.consolidate_target,
        max_db_create_cells=args.max_db_create_cells,
        apply=bool(args.apply),
    )
    print(format_bulk_triage_update_report(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
