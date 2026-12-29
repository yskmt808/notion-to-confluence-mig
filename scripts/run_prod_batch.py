#!/usr/bin/env python3
"""
本番移行 (--env prod) を複数グループに対して安全に順次実行し、
進捗の永続化・安全な中断/再開・スペース別 UNDEFINED リンク事後スキャン・集約レポート生成を行うラッパー。

主な特徴:
- デフォルトは DRY-RUN。実際に本番転送を行う場合は --apply を明示する。
- 環境は常に --env prod 固定（--skip-attachments は一切付与しない）。
- <project>/prod/runs/prod_batch_progress_<phase>.json にグループ単位の進捗をアトミック保存し、
  再実行時は完了済みグループ（かつ auto-split 未完了バッチなし）を自動スキップして安全に再開する。
- Ctrl+C (KeyboardInterrupt) または子プロセス exit 130 で次グループへ進まず即座に中断・保存し、再開コマンドを表示する。
- デフォルトではいずれかのグループが FAILED / INCOMPLETE になった時点で即停止する（継続は --continue-on-error）。
- --scan-undefined-links 指定時は、対象グループが使用する全ユニーク本番スペースを個別にスキャンする。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.run_lightweight_test_batch import (  # noqa: E402
    _collect_new_report_metrics,
    _parse_group_csv_arg,
    determine_group_status,
    inspect_split_status,
    select_target_groups,
)
from src.atomic_io import atomic_write_text  # noqa: E402
from src.project_manager import (  # noqa: E402
    get_env_paths,
    load_groups,
    load_project_config,
    resolve_project_dir,
)


def get_prod_batch_progress_path(proj_dir: str, phase: str) -> str:
    return os.path.join(proj_dir, "prod", "runs", f"prod_batch_progress_{phase}.json")


def load_prod_batch_progress(path: str) -> Dict[str, Any]:
    if not os.path.isfile(path):
        return {"version": 1, "groups": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("groups"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"version": 1, "groups": {}}


def save_prod_batch_progress(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, payload)


def _resolve_prod_space_key(cfg: Dict[str, Any], group_row: Dict[str, str]) -> str:
    g_sp = str(group_row.get("confluence_space_key") or "").strip()
    if g_sp:
        return g_sp
    return str(((cfg.get("environments") or {}).get("prod") or {}).get("confluence_space_key") or "").strip()


def _is_split_complete(split_status: Optional[Dict[str, Any]]) -> bool:
    if not split_status:
        return True
    incomplete = (
        int(split_status.get("pending", 0))
        + int(split_status.get("failed", 0))
        + int(split_status.get("running", 0))
    )
    return incomplete == 0


def _build_project_prod_run_cmd(
    project_id: str,
    group_id: str,
    args: argparse.Namespace,
) -> List[str]:
    proj_script = os.path.join(_REPO_ROOT, "project.py")
    cmd = [
        sys.executable,
        proj_script,
        "--base-dir",
        args.base_dir,
        "run",
        project_id,
        group_id,
        "--env",
        "prod",
        "--phase",
        args.phase,
    ]
    if args.full:
        cmd.append("--full")
    if args.via_api:
        cmd.append("--via-api")
    if args.page_workers is not None:
        cmd.extend(["--page-workers", str(args.page_workers)])
    if args.auto_split:
        cmd.append("--auto-split")
        if args.split_min_pages is not None:
            cmd.extend(["--split-min-pages", str(args.split_min_pages)])
        if args.split_max_pages is not None:
            cmd.extend(["--split-max-pages", str(args.split_max_pages)])
    if args.backfill_in_step2:
        cmd.append("--backfill-in-step2")
        if args.backfill_workers is not None:
            cmd.extend(["--backfill-workers", str(args.backfill_workers)])
        if args.backfill_rate_limit is not None:
            cmd.extend(["--backfill-rate-limit", str(args.backfill_rate_limit)])
        if args.backfill_max_full_scan_rows is not None:
            cmd.extend(["--backfill-max-full-scan-rows", str(args.backfill_max_full_scan_rows)])
    if args.apply:
        cmd.append("--apply")
    return cmd


def _build_resume_cmd(args: argparse.Namespace) -> str:
    parts = [
        ".venv/bin/python scripts/run_prod_batch.py",
        args.project_id,
    ]
    if args.groups:
        parts.extend(["--groups", args.groups])
    if args.skip_groups:
        parts.extend(["--skip-groups", args.skip_groups])
    if getattr(args, "planned_date", ""):
        parts.extend(["--planned-date", args.planned_date])
    if args.base_dir != "projects":
        parts.extend(["--base-dir", args.base_dir])
    if args.phase != "pre":
        parts.extend(["--phase", args.phase])
    if args.full:
        parts.append("--full")
    if args.via_api:
        parts.append("--via-api")
    if args.page_workers is not None:
        parts.extend(["--page-workers", str(args.page_workers)])
    if args.auto_split:
        parts.append("--auto-split")
        if args.split_min_pages is not None:
            parts.extend(["--split-min-pages", str(args.split_min_pages)])
        if args.split_max_pages is not None:
            parts.extend(["--split-max-pages", str(args.split_max_pages)])
    if args.backfill_in_step2:
        parts.append("--backfill-in-step2")
        if args.backfill_workers is not None:
            parts.extend(["--backfill-workers", str(args.backfill_workers)])
        if args.backfill_rate_limit is not None:
            parts.extend(["--backfill-rate-limit", str(args.backfill_rate_limit)])
        if args.backfill_max_full_scan_rows is not None:
            parts.extend(["--backfill-max-full-scan-rows", str(args.backfill_max_full_scan_rows)])
    if args.scan_undefined_links:
        parts.append("--scan-undefined-links")
    if args.continue_on_error:
        parts.append("--continue-on-error")
    if args.apply:
        parts.append("--apply")
    return " ".join(parts)


def _run_undefined_links_scan_for_space(proj_dir: str, space_key: str) -> Dict[str, Any]:
    script_path = os.path.join(_REPO_ROOT, "scripts", "list_undefined_links.py")
    cmd = [
        sys.executable,
        script_path,
        "--project",
        proj_dir,
        "--env",
        "prod",
        "--space-key",
        space_key,
        "--refresh-cache",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    rc = int(proc.returncode)
    summary_lines = [
        line.strip()
        for line in combined.splitlines()
        if any(k in line for k in ("有効 UNDEFINED リンク", "AUTO_FIX_", "AMBIGUOUS", "CANDIDATE_", "NOT_FOUND", "FALSE_POSITIVE_"))
    ][:20]
    if rc != 0 and not summary_lines:
        err_lines = [line.strip() for line in ((proc.stderr or "") + "\n" + (proc.stdout or "")).splitlines() if line.strip()]
        summary_lines = err_lines[-10:]
    return {"space_key": space_key, "returncode": rc, "summary_lines": summary_lines}


def render_prod_markdown_report(summary: Dict[str, Any]) -> str:
    lines: List[str] = [
        "# 本番移行（`--env prod`）バッチ実行レポート",
        "",
        f"- **プロジェクト**: `{summary['project_id']}`",
        (
            f"- **モード**: {'APPLY（本番実転送）' if summary['apply'] else 'DRY-RUN'} | "
            f"**フェーズ**: `{summary['phase']}` | **auto-split**: {'ON' if summary['auto_split'] else 'OFF'} | "
            f"**backfill-in-step2**: {'ON' if summary.get('backfill_in_step2') else 'OFF'} | "
            f"**via-api**: {'ON' if summary.get('via_api') else 'OFF'}"
        ),
        f"- **開始 / 終了**: {summary['started_at']} / {summary['finished_at']}",
        f"- **総所要時間**: {summary['total_elapsed_sec']:.1f}s",
        f"- **総合判定**: **{summary['overall_status']}**",
        f"- **進捗ファイル**: `{summary.get('progress_path', '')}`",
        "",
        "## グループ別結果",
        "",
        "| グループ | スペース | 状態 | 終了コード | 所要(s) | Split進捗(完了/総数/残) | エラー | 警告 |",
        "|---|---|---|---:|---:|---|---:|---:|",
    ]
    for g in summary["groups"]:
        sp = g.get("split_status")
        if sp:
            rem = int(sp["pending"]) + int(sp["failed"]) + int(sp["running"])
            sp_s = f"{sp['completed']}/{sp['total']} (残={rem})"
        else:
            sp_s = "-"
        rc_s = "-" if g.get("returncode") is None else str(g["returncode"])
        lines.append(
            f"| `{g['group_id']}` | `{g.get('space_key') or '-'}` | **{g['status']}** | {rc_s} | "
            f"{float(g.get('elapsed_sec') or 0.0):.1f} | {sp_s} | {int(g.get('errors_count') or 0)} | {int(g.get('warnings_count') or 0)} |"
        )

    issue_groups = [
        g for g in summary["groups"]
        if g["status"] in ("FAILED", "INCOMPLETE", "INTERRUPTED") or g.get("sample_errors") or g.get("sample_warnings")
    ]
    if issue_groups:
        lines.extend(["", "## 注意・確認が必要なグループ詳細", ""])
        for g in issue_groups:
            lines.append(f"### `{g['group_id']}` ({g['status']})")
            sp = g.get("split_status")
            if sp and (sp["pending"] or sp["failed"] or sp["running"]):
                lines.append(
                    f"- 未完了バッチ: pending={sp['pending']}, failed={sp['failed']}, running={sp['running']} (`{sp['path']}`)"
                )
            for err in g.get("sample_errors") or []:
                lines.append(f"- [ERR] {err}")
            for warn in g.get("sample_warnings") or []:
                lines.append(f"- [WARN] {warn}")
            lines.append("")

    ul_scans = summary.get("undefined_links_scans") or []
    if ul_scans:
        lines.extend(["## UNDEFINED リンク事後スキャン（本番スペース別）", ""])
        for ul in ul_scans:
            ul_rc = ul.get("returncode")
            rc_note = f"`{ul_rc}`" if ul_rc == 0 else f"`{ul_rc}` (**失敗**)"
            lines.append(f"### Space: `{ul.get('space_key')}` (終了コード: {rc_note})")
            for s in ul.get("summary_lines") or []:
                lines.append(f"- {s}")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="本番移行 (--env prod) の複数グループ安全順次実行・中断再開ラッパー")
    parser.add_argument("project_id", help="プロジェクト ID")
    parser.add_argument("--groups", default="", help="実行対象グループ ID（カンマ区切り、省略時は groups.csv 全件）")
    parser.add_argument("--skip-groups", default="", help="除外グループ ID（カンマ区切り）")
    parser.add_argument("--planned-date", default="", help="groups.csv の planned_date で対象グループを絞り込む（YYYY-MM-DD、カンマ区切り複数指定可）")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ（既定: projects）")
    parser.add_argument("--phase", choices=["pre", "final"], default="pre", help="移行フェーズ（既定: pre）")
    parser.add_argument("--auto-split", action="store_true", help="--auto-split を付けて各グループを実行")
    parser.add_argument("--split-min-pages", type=int, default=None, help="--auto-split 最小目標ページ数")
    parser.add_argument("--split-max-pages", type=int, default=None, help="--auto-split 最大目標ページ数")
    parser.add_argument("--full", action="store_true", help="--full を付けて全件フル転送を実行")
    parser.add_argument("--via-api", action="store_true", help="--via-api を付けて Notion API 差分転送を実行（主に final 用）")
    parser.add_argument("--page-workers", type=int, default=None, help="ページ並列ワーカー数（project.py / migrate.py へ転送、省略時はプロジェクト/グループ設定値）")
    parser.add_argument("--backfill-in-step2", action="store_true", help="--backfill-in-step2 を付けて Step 2 並列パイプラインで未キャッシュ欠落行を補完")
    parser.add_argument("--backfill-workers", type=int, default=None, help="--backfill-in-step2 時の並列ワーカー数（migrate.py 既定: 4）")
    parser.add_argument("--backfill-rate-limit", type=float, default=None, help="--backfill-in-step2 時の Notion API レート上限 req/s（migrate.py 既定: 3.0）")
    parser.add_argument("--backfill-max-full-scan-rows", type=int, default=None, help="--backfill-in-step2 時の全件スキャン上限行数（0で無制限、migrate.py 既定: 1000）")
    parser.add_argument("--finalize-titles", action="store_true", help="開始前に project.py finalize-titles --env prod を実行")
    parser.add_argument("--scan-undefined-links", action="store_true", help="全グループ正常完了後に、対象の全ユニーク本番スペースを list_undefined_links.py でスキャン")
    parser.add_argument("--continue-on-error", action="store_true", help="失敗/未完了が発生しても後続グループを継続実行する（既定は即停止）")
    parser.add_argument("--reset-progress", action="store_true", help="prod_batch_progress_*.json を初期化して最初から実行する")
    parser.add_argument("--apply", action="store_true", help="実際に本番環境へ転送する（省略時は DRY-RUN）")
    parser.add_argument("--out-dir", default="", help="集約レポート出力ディレクトリ（既定: <project>/prod/runs）")
    args = parser.parse_args(argv)
    if args.page_workers is not None and args.page_workers < 1:
        parser.error("--page-workers must be >= 1")

    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    cfg = load_project_config(proj_dir)
    all_groups = load_groups(proj_dir)
    group_map = {str(g.get("group_id") or "").strip(): g for g in all_groups if g.get("group_id")}
    target_groups = select_target_groups(
        all_groups,
        include_ids=_parse_group_csv_arg(args.groups),
        skip_ids=_parse_group_csv_arg(args.skip_groups),
    )
    planned_dates = set(_parse_group_csv_arg(args.planned_date))
    if planned_dates:
        target_groups = [
            gid for gid in target_groups
            if str(group_map[gid].get("planned_date") or "").strip() in planned_dates
        ]
    if not target_groups:
        print("❌ 実行対象グループがありません。", file=sys.stderr)
        return 2

    progress_path = get_prod_batch_progress_path(proj_dir, args.phase)
    progress = {"version": 1, "project_id": args.project_id, "phase": args.phase, "groups": {}} if args.reset_progress else load_prod_batch_progress(progress_path)
    progress.setdefault("groups", {})
    progress["project_id"] = args.project_id
    progress["phase"] = args.phase

    started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    run_ts = time.strftime("%Y%m%d_%H%M%S")
    t_all = time.monotonic()

    # 事前確認サマリー（移行先スペースを必ず明示）
    pw_info = f" | page_workers={args.page_workers}" if args.page_workers is not None else ""
    print(
        f"🚢 本番移行バッチ開始: project={args.project_id} | env=prod | phase={args.phase} | "
        f"apply={bool(args.apply)} | groups={len(target_groups)}件{pw_info}",
        flush=True,
    )
    for gid in target_groups:
        sp = _resolve_prod_space_key(cfg, group_map[gid]) or "(未設定)"
        pdate = str(group_map[gid].get("planned_date") or "").strip() or "-"
        prev_st = str((progress["groups"].get(gid) or {}).get("status") or "pending")
        print(f"  - {gid}: space={sp} | planned_date={pdate} (前回状態={prev_st})", flush=True)

    if args.finalize_titles:
        proj_script = os.path.join(_REPO_ROOT, "project.py")
        ft_cmd = [
            sys.executable,
            proj_script,
            "--base-dir",
            args.base_dir,
            "finalize-titles",
            args.project_id,
            "--env",
            "prod",
            "--phase",
            args.phase,
        ]
        print(f"\n🏷️ finalize-titles (prod) を実行します: {' '.join(ft_cmd)}", flush=True)
        ft_proc = subprocess.run(ft_cmd)
        if ft_proc.returncode != 0:
            print(f"❌ finalize-titles が終了コード {ft_proc.returncode} で失敗しました。", file=sys.stderr)
            return int(ft_proc.returncode)

    group_results: List[Dict[str, Any]] = []
    distinct_spaces: List[str] = []
    interrupted = False
    stopped_on_error = False

    for idx, gid in enumerate(target_groups, start=1):
        g_row = group_map[gid]
        space_key = _resolve_prod_space_key(cfg, g_row)
        if space_key and space_key not in distinct_spaces:
            distinct_spaces.append(space_key)
        paths = get_env_paths(proj_dir, "prod", gid)
        runs_dir = paths["runs_dir"]

        prev_entry = progress["groups"].get(gid) or {}
        prev_split = inspect_split_status(runs_dir, "prod", gid, args.phase)
        if (
            args.apply
            and not args.reset_progress
            and str(prev_entry.get("status") or "").upper() == "COMPLETED"
            and _is_split_complete(prev_split)
        ):
            print(f"\n[{idx}/{len(target_groups)}] ⏭️ {gid} (space={space_key or '-'}): 完了済みのためスキップ", flush=True)
            group_results.append({
                "group_id": gid,
                "space_key": space_key,
                "status": "SKIPPED_DONE",
                "returncode": 0,
                "elapsed_sec": 0.0,
                "split_status": prev_split,
                "errors_count": 0,
                "warnings_count": 0,
                "sample_errors": [],
                "sample_warnings": [],
                "report_files": [],
            })
            continue

        cmd = _build_project_prod_run_cmd(args.project_id, gid, args)
        print(f"\n[{idx}/{len(target_groups)}] 🚀 {gid} (space={space_key or '-'}): {' '.join(cmd)}", flush=True)

        if args.apply:
            progress["groups"][gid] = {
                **prev_entry,
                "space_key": space_key,
                "status": "RUNNING",
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            }
            save_prod_batch_progress(progress_path, progress)

        g_wall_start = time.time()
        g_t0 = time.monotonic()
        try:
            proc = subprocess.run(cmd)
            rc = int(proc.returncode)
        except KeyboardInterrupt:
            rc = 130
            interrupted = True
        elapsed = time.monotonic() - g_t0

        split_status = inspect_split_status(runs_dir, "prod", gid, args.phase)
        metrics = _collect_new_report_metrics(runs_dir, gid, args.phase, g_wall_start)
        status = determine_group_status(rc, bool(args.apply), split_status)
        if status == "OK":
            prog_status = "COMPLETED"
        else:
            prog_status = status

        rec: Dict[str, Any] = {
            "group_id": gid,
            "space_key": space_key,
            "status": status,
            "returncode": rc,
            "elapsed_sec": round(elapsed, 2),
            "split_status": split_status,
            "errors_count": metrics["errors_count"],
            "warnings_count": metrics["warnings_count"],
            "sample_errors": metrics["sample_errors"],
            "sample_warnings": metrics["sample_warnings"],
            "report_files": metrics["report_files"],
        }
        group_results.append(rec)

        if args.apply:
            progress["groups"][gid] = {
                "space_key": space_key,
                "status": prog_status,
                "returncode": rc,
                "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "elapsed_sec": round(elapsed, 2),
                "errors_count": metrics["errors_count"],
                "warnings_count": metrics["warnings_count"],
                "split_status": split_status,
            }
            save_prod_batch_progress(progress_path, progress)

        print(
            f"[{idx}/{len(target_groups)}] 結果 {gid}: {status} (rc={rc}, "
            f"{elapsed:.1f}s, err={metrics['errors_count']}, warn={metrics['warnings_count']})",
            flush=True,
        )
        if interrupted or rc == 130:
            interrupted = True
            print(f"\n🛑 Ctrl+C (exit 130) を検知したため {gid} で即座に中断しました（進捗保存済み）。", flush=True)
            break
        if status in ("FAILED", "INCOMPLETE") and not args.continue_on_error:
            stopped_on_error = True
            print(f"\n🛑 {gid} が {status} のため後続グループを停止しました（--continue-on-error 未指定）。", flush=True)
            break

    has_issue = any(g["status"] in ("FAILED", "INCOMPLETE") for g in group_results)
    ul_scans: List[Dict[str, Any]] = []
    if args.scan_undefined_links and args.apply and not interrupted and not has_issue:
        for sp_key in distinct_spaces:
            print(f"\n🔎 UNDEFINED リンク事後スキャン (prod / space={sp_key}) を実行中...", flush=True)
            ul_scans.append(_run_undefined_links_scan_for_space(proj_dir, sp_key))

    if interrupted:
        overall_status = "INTERRUPTED"
    elif has_issue:
        overall_status = "FAIL"
    else:
        overall_status = "OK" if args.apply else "DRY_RUN"

    finished_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    total_elapsed = round(time.monotonic() - t_all, 2)

    summary = {
        "project_id": args.project_id,
        "env": "prod",
        "phase": args.phase,
        "apply": bool(args.apply),
        "auto_split": bool(args.auto_split),
        "backfill_in_step2": bool(args.backfill_in_step2),
        "via_api": bool(args.via_api),
        "started_at": started_at,
        "finished_at": finished_at,
        "total_elapsed_sec": total_elapsed,
        "overall_status": overall_status,
        "progress_path": progress_path,
        "groups": group_results,
        "undefined_links_scans": ul_scans,
    }

    out_dir = args.out_dir or os.path.join(proj_dir, "prod", "runs")
    os.makedirs(out_dir, exist_ok=True)
    md_path = os.path.join(out_dir, f"prod_batch_summary_{args.phase}_{run_ts}.md")
    json_path = os.path.join(out_dir, f"prod_batch_summary_{args.phase}_{run_ts}.json")
    md_text = render_prod_markdown_report(summary)
    atomic_write_text(md_path, md_text)
    atomic_write_text(json_path, json.dumps(summary, ensure_ascii=False, indent=2) + "\n")

    print("\n" + md_text)
    print(f"💾 集約レポート (MD)  : {md_path}")
    print(f"💾 集約レポート (JSON): {json_path}")
    if args.apply:
        print(f"💾 進捗ファイル       : {progress_path}")

    if interrupted or stopped_on_error:
        print(f"\n▶️ 安全に再開するコマンド（完了済みグループは自動スキップ）:\n  {_build_resume_cmd(args)}")
        return 130 if interrupted else 1

    return 1 if has_issue else 0


if __name__ == "__main__":
    raise SystemExit(main())
