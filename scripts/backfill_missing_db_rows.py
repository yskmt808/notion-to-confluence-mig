#!/usr/bin/env python3
"""
デフォルトビュー・フィルタによって詳細 HTML がエクスポート ZIP から欠落した DB 行を、
Notion API から全件確定チェック＆取得してプロジェクト共通ディレクトリ
(`projects/<project_id>/api_backfill/`) に保存するスクリプト（Phase A）。

特徴:
- デフォルトは DRY-RUN（/query で対象 DB・欠落行数・DEFERRED_LARGE_DB を確認）。
- --apply で実際に本文有無チェック・保存を実行（途中中断・再開対応）。
- 2 回目以降は `meta.json` の `last_edited_time` 比較で変更・新規行のみ取得。
- `db_triage.csv` の `skip` / `csv_only` / `consolidate` は自動除外（`static_table` は検査対象に含める）。
- 欠落行が `--max-full-scan-rows`（既定: 1000）を超える巨大 DB は `DEFERRED_LARGE_DB` として保留。
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.api_backfill import (  # noqa: E402
    BACKFILL_VERSION,
    DEFAULT_MAX_FULL_SCAN_ROWS,
    NotionBackfillClient,
    _write_json_atomic,
    backfill_database_rows,
    collect_backfill_candidate_dbs,
    get_api_backfill_dir,
)
from src.db_triage import load_db_triage_overrides  # noqa: E402
from src.extractor import extract_subtrees_container  # noqa: E402
from src.html_extractor import MultiZipExtractor, close_cached_zip_handles  # noqa: E402
from src.project_manager import (  # noqa: E402
    load_groups,
    resolve_group_source,
    resolve_project_dir,
)


def _select_groups(all_groups: List[Dict[str, str]], raw_groups: str) -> List[Dict[str, str]]:
    if not raw_groups:
        return list(all_groups)
    wanted = {g.strip() for g in raw_groups.split(",") if g.strip()}
    return [g for g in all_groups if g.get("group_id") in wanted]


def _resolve_zip_list(src_flag: str, src_path: str) -> List[str]:
    if src_flag == "--zip":
        return [src_path]
    if os.path.isdir(src_path):
        return sorted(
            os.path.join(src_path, n)
            for n in os.listdir(src_path)
            if n.lower().endswith(".zip") and not n.startswith(".")
        )
    return []


def main(argv: Optional[List[str]] = None) -> int:
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    for noisy in ("urllib3", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    parser = argparse.ArgumentParser(description="フィルタ欠落 DB 行の Notion API 補完・共有キャッシュ収集 (Phase A)")
    parser.add_argument("project_id", help="プロジェクト ID")
    parser.add_argument("--groups", default="", help="対象グループ ID（カンマ区切り、省略時は全グループ）")
    parser.add_argument("--phase", choices=["pre", "final"], default="pre", help="対象ソースフェーズ（既定: pre）")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ（既定: projects）")
    parser.add_argument("--only-db", action="append", default=[], help="対象 DB をタイトル部分一致 / Notion ID で絞り込み（複数指定可）")
    parser.add_argument(
        "--max-full-scan-rows",
        type=int,
        default=DEFAULT_MAX_FULL_SCAN_ROWS,
        help=f"1DBあたりの未確認欠落行チェック上限（超過DBは DEFERRED_LARGE_DB として保留。0で無制限、既定: {DEFAULT_MAX_FULL_SCAN_ROWS}）",
    )
    parser.add_argument("--rate-limit", type=float, default=3.0, help="Notion API レート上限 req/s（既定: 3.0）")
    parser.add_argument("--workers", type=int, default=4, help="行・子ページ取得の並行ワーカー数（既定: 4、1で直列）")
    parser.add_argument("--fetch-comments", action="store_true", help="本文あり行のコメントも取得する")
    parser.add_argument("--notion-token", default="", help="Notion API トークン（未指定時は環境変数 NOTION_TOKEN）")
    parser.add_argument("--apply", action="store_true", help="実際に本文有無チェック・キャッシュ保存を実行する（省略時は DRY-RUN）")
    args = parser.parse_args(argv)

    token = (args.notion_token or os.getenv("NOTION_TOKEN") or "").strip()
    if not token:
        print("❌ NOTION_TOKEN 環境変数または --notion-token が必要です。", file=sys.stderr)
        return 2

    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    backfill_dir = get_api_backfill_dir(proj_dir)
    groups = _select_groups(load_groups(proj_dir), args.groups)
    if not groups:
        print("❌ 対象グループが見つかりません。", file=sys.stderr)
        return 2

    client = NotionBackfillClient(token=token, rate_limit=args.rate_limit)
    client.show_heartbeat = True
    all_results: List[Dict[str, Any]] = []
    deferred_dbs: List[Dict[str, Any]] = []
    t_all = time.monotonic()

    eff_workers = max(1, int(args.workers))
    print(
        f"🚀 api_backfill 開始: project={args.project_id} | mode={'APPLY' if args.apply else 'DRY-RUN'} | "
        f"workers={eff_workers} | rate={args.rate_limit}/s | "
        f"max_full_scan_rows={args.max_full_scan_rows} | groups={len(groups)}件 | 保存先={backfill_dir}",
        flush=True,
    )
    if eff_workers >= 2 and args.rate_limit <= 3.0:
        print(
            f"ℹ️ ヒント: 全ワーカー合算のレート上限が --rate-limit {args.rate_limit}/s に制限されています。"
            f"429 が出ない範囲で --rate-limit 6〜10 を指定すると並行取得で高速化できます。",
            flush=True,
        )

    for g in groups:
        gid = str(g.get("group_id") or "")
        src_flag, src_path = resolve_group_source(proj_dir, g, phase=args.phase)
        zip_files = _resolve_zip_list(src_flag, src_path)
        if not zip_files:
            print(f"\n[{gid}] ⚠️ ZIP が見つからないためスキップ: {src_path}", flush=True)
            continue

        triage_rel = (g.get("db_triage_csv") or f"triage/{gid}_db_triage.csv").strip()
        triage_abs = triage_rel if os.path.isabs(triage_rel) else os.path.abspath(os.path.join(proj_dir, triage_rel))
        db_mode_overrides: Dict[str, str] = {}
        if os.path.exists(triage_abs):
            try:
                db_mode_overrides = load_db_triage_overrides(triage_abs)
            except Exception as exc:
                print(f"[{gid}] ⚠️ db_triage.csv 読込失敗 ({exc})", flush=True)

        print(f"\n[{gid}] ZIP 解析中 ({len(zip_files)} ファイル)...", flush=True)
        try:
            extractor = MultiZipExtractor(zip_files)
            root_node = extractor.extract_tree()
            subtree_raw = (g.get("subtree_ids") or "").strip()
            if subtree_raw:
                queries = [s.strip() for s in subtree_raw.split(",") if s.strip()]
                root_node, _ = extract_subtrees_container(root_node, queries)
        finally:
            close_cached_zip_handles()

        cands = collect_backfill_candidate_dbs(
            root_node,
            db_mode_overrides=db_mode_overrides,
            only_db_queries=args.only_db or None,
        )
        print(f"[{gid}] 補完候補 DB (詳細HTML欠落行あり・skip/csv_only/consolidate除く, static_tableは対象): {len(cands)} 件", flush=True)

        for idx, cand in enumerate(cands, start=1):
            print(
                f"  [{idx}/{len(cands)}] {cand['title']} (ZIP={cand['total_rows']}行, HTMLなし={cand['without_html_rows']}行) ...",
                flush=True,
            )
            try:
                res = backfill_database_rows(
                    cand,
                    backfill_dir=backfill_dir,
                    client=client,
                    max_full_scan_rows=max(0, int(args.max_full_scan_rows)),
                    dry_run=not args.apply,
                    fetch_comments=bool(args.fetch_comments),
                    show_progress=True,
                    workers=max(1, int(args.workers)),
                )
            except KeyboardInterrupt:
                print("\n🛑 Ctrl+C で中断しました。保存済み進捗があるため、同じコマンドを再実行すると続きから再開できます。", flush=True)
                return 130
            res["group_id"] = gid
            all_results.append(res)
            if res["status"] == "DEFERRED_LARGE_DB":
                deferred_dbs.append(res)
            print(
                f"    -> {res['status']} | API={res['api_row_count']}行 | ZIP未一致={res['missing_count']} | "
                f"キャッシュ済={res['cached_unchanged']} | 子補完={res.get('children_backfill_count', 0)} | "
                f"要取得={res['to_fetch_count']} | 本文あり保存={res['fetched_body_rows']} | "
                f"子ノード保存={res.get('fetched_child_nodes', 0)} | 空行={res['fetched_empty_rows']} | "
                f"エラー={res['error_rows']} | 所要={res.get('elapsed_sec', 0.0):.1f}s",
                flush=True,
            )

    if args.apply:
        manifest_path = os.path.join(backfill_dir, "manifest.json")
        _write_json_atomic(
            manifest_path,
            {
                "version": BACKFILL_VERSION,
                "project_id": args.project_id,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "total_api_requests": client.request_count,
                "elapsed_sec": round(time.monotonic() - t_all, 2),
                "databases": all_results,
            },
        )
        print(f"\n💾 マニフェストを保存しました: {manifest_path}")

    print("\n" + "=" * 72)
    print(
        f"サマリー ({'APPLY' if args.apply else 'DRY-RUN'}): "
        f"対象DB={len(all_results)} | 保留(巨大DB)={len(deferred_dbs)} | "
        f"総API要求={client.request_count} | 所要={time.monotonic() - t_all:.1f}s"
    )
    if deferred_dbs:
        print("\n⚠️ 巨大 DB のため保留しました（--max-full-scan-rows 超過）:")
        for d in deferred_dbs:
            print(f"  - [{d['group_id']}] {d['title']} (要取得={d['to_fetch_count']}行, id={d['db_id']})")
        print("  対応: ① Notion でデフォルトビューのフィルタを解除して個別再エクスポート、または ② --max-full-scan-rows 0 を指定して再実行")
    if not args.apply:
        print("💡 実際に取得・保存するには --apply を付けて再実行してください。")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
