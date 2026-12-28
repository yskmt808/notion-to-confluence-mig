#!/usr/bin/env python3
"""
--env test --skip-attachments（軽量移行試験）を複数グループに対して順次実行し、
全グループの成否・auto-split 残バッチ・エラー/警告件数を 1 つの集約レポートへまとめるラッパー。

特徴:
- 終了コードだけでなく auto_split_progress_*.json の pending / failed / running 残件も必ず検査し、
  途中のグループで未完了バッチが残っていれば INCOMPLETE（全体 exit code=1）として明示する。
- デフォルトは DRY-RUN。実際にテスト環境へ流す場合は --apply を付ける。
- 本番誤爆防止のため、環境は常に --env test 固定。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.auto_split import get_split_progress_path, load_split_progress  # noqa: E402
from src.project_manager import get_env_paths, load_groups, load_project_config, resolve_project_dir  # noqa: E402


def _parse_group_csv_arg(raw: str) -> List[str]:
    return [item.strip() for item in str(raw or "").split(",") if item.strip()]


def select_target_groups(
    all_groups: List[Dict[str, str]],
    include_ids: List[str],
    skip_ids: List[str],
) -> List[str]:
    available = [str(g.get("group_id") or "").strip() for g in all_groups if g.get("group_id")]
    if include_ids:
        missing = [gid for gid in include_ids if gid not in available]
        if missing:
            raise ValueError(f"groups.csv に存在しないグループIDが含まれています: {', '.join(missing)}")
        selected = list(include_ids)
    else:
        selected = list(available)
    skip_set = set(skip_ids)
    return [gid for gid in selected if gid not in skip_set]


def inspect_split_status(runs_dir: str, env: str, group_id: str, phase: str) -> Optional[Dict[str, Any]]:
    path = get_split_progress_path(runs_dir, env, group_id, phase)
    data = load_split_progress(path)
    if not data:
        return None
    batches = data.get("batches") or []
    counts = {"total": len(batches), "completed": 0, "pending": 0, "failed": 0, "running": 0, "other": 0}
    for b in batches:
        st = str((b or {}).get("status") or "").strip().lower()
        if st in counts:
            counts[st] += 1
        else:
            counts["other"] += 1
    counts["path"] = path
    return counts


def _collect_new_report_metrics(runs_dir: str, group_id: str, phase: str, started_ts: float) -> Dict[str, Any]:
    """今回のグループ実行中に生成された migration_issues_*.md からエラー/警告を集計する。"""
    pattern = os.path.join(runs_dir, f"*_{group_id}_{phase}*reports", "migration_issues_*.md")
    md_files = []
    for p in glob.glob(pattern):
        try:
            if os.path.getmtime(p) >= (started_ts - 2.0):
                md_files.append(p)
        except OSError:
            continue
    md_files.sort()

    errors_total = 0
    warnings_total = 0
    sample_errors: List[str] = []
    sample_warnings: List[str] = []
    p2_re = re.compile(r"Step 2 Pass2 失敗\*\*:\s*(\d+)")
    tel_err_re = re.compile(r"テレメトリ エラー\*\*:\s*(\d+)")
    warn_re = re.compile(r"移行中の警告\*\*:\s*(\d+)")

    for md_path in md_files:
        try:
            with open(md_path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        m_p2 = p2_re.search(text)
        m_te = tel_err_re.search(text)
        m_w = warn_re.search(text)
        if m_p2:
            errors_total += int(m_p2.group(1))
        if m_te:
            errors_total += int(m_te.group(1))
        if m_w:
            warnings_total += int(m_w.group(1))

        section = ""
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("## "):
                if "失敗" in s or "エラー" in s:
                    section = "err"
                elif "警告" in s:
                    section = "warn"
                else:
                    section = ""
                continue
            if s.startswith("- ") and section == "err" and len(sample_errors) < 5:
                sample_errors.append(s[2:][:180])
            elif s.startswith("- ") and section == "warn" and len(sample_warnings) < 5:
                sample_warnings.append(s[2:][:180])

    return {
        "report_files": md_files,
        "errors_count": errors_total,
        "warnings_count": warnings_total,
        "sample_errors": sample_errors,
        "sample_warnings": sample_warnings,
    }


def determine_group_status(
    returncode: int,
    apply_flag: bool,
    split_status: Optional[Dict[str, Any]],
) -> str:
    if returncode == 130:
        return "INTERRUPTED"
    if returncode != 0:
        return "FAILED"
    if apply_flag and split_status:
        incomplete = int(split_status.get("pending", 0)) + int(split_status.get("failed", 0)) + int(split_status.get("running", 0))
        if incomplete > 0:
            return "INCOMPLETE"
    return "OK" if apply_flag else "DRY_RUN"


def render_markdown_report(summary: Dict[str, Any]) -> str:
    lines: List[str] = [
        "# 軽量移行試験（`--env test --skip-attachments`）集約レポート",
        "",
        f"- **プロジェクト**: `{summary['project_id']}`",
        f"- **モード**: {'APPLY（実転送）' if summary['apply'] else 'DRY-RUN'} | **フェーズ**: `{summary['phase']}` | **auto-split**: {'ON' if summary['auto_split'] else 'OFF'} | **backfill-in-step2**: {'ON' if summary.get('backfill_in_step2') else 'OFF'}",
        f"- **開始 / 終了**: {summary['started_at']} / {summary['finished_at']}",
        f"- **総所要時間**: {summary['total_elapsed_sec']:.1f}s",
        f"- **総合判定**: **{summary['overall_status']}**",
        "",
        "## グループ別結果",
        "",
        "| グループ | 状態 | 終了コード | 所要(s) | Split進捗(完了/総数/残) | エラー | 警告 |",
        "|---|---|---:|---:|---|---:|---:|",
    ]
    for g in summary["groups"]:
        sp = g.get("split_status")
        if sp:
            rem = int(sp["pending"]) + int(sp["failed"]) + int(sp["running"])
            sp_s = f"{sp['completed']}/{sp['total']} (残={rem})"
        else:
            sp_s = "-"
        lines.append(
            f"| `{g['group_id']}` | **{g['status']}** | {g['returncode']} | {g['elapsed_sec']:.1f} | "
            f"{sp_s} | {g['errors_count']} | {g['warnings_count']} |"
        )

    issue_groups = [g for g in summary["groups"] if g["status"] in ("FAILED", "INCOMPLETE", "INTERRUPTED") or g["sample_errors"] or g["sample_warnings"]]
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

    ul = summary.get("undefined_links_scan")
    if ul is not None:
        ul_rc = ul.get("returncode")
        rc_note = f"`{ul_rc}`" if ul_rc == 0 else f"`{ul_rc}` (**失敗**)"
        lines.extend([
            "## UNDEFINED リンク事後スキャン",
            "",
            f"- 終了コード: {rc_note}",
        ])
        if ul.get("summary_lines"):
            for s in ul["summary_lines"]:
                lines.append(f"- {s}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _run_undefined_links_scan(project_id: str, base_dir: str, proj_dir: str = "") -> Dict[str, Any]:
    script_path = os.path.join(_REPO_ROOT, "scripts", "list_undefined_links.py")
    target_proj = proj_dir or resolve_project_dir(project_id, base_dir=base_dir)
    cmd = [
        sys.executable,
        script_path,
        "--project",
        target_proj,
        "--env",
        "test",
        "--refresh-cache",
    ]
    try:
        cfg = load_project_config(target_proj)
        test_space = str(((cfg.get("environments") or {}).get("test") or {}).get("confluence_space_key") or "").strip()
        if test_space:
            cmd.extend(["--space-key", test_space])
    except Exception:
        pass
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
    return {"returncode": rc, "summary_lines": summary_lines}


def _build_project_run_cmd(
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
        "test",
        "--phase",
        args.phase,
        "--skip-attachments",
    ]
    if args.full:
        cmd.append("--full")
    if args.auto_split:
        cmd.append("--auto-split")
        if args.split_min_pages is not None:
            cmd.extend(["--split-min-pages", str(args.split_min_pages)])
        if args.split_max_pages is not None:
            cmd.extend(["--split-max-pages", str(args.split_max_pages)])
    if getattr(args, "backfill_in_step2", False):
        cmd.append("--backfill-in-step2")
        if getattr(args, "backfill_workers", None) is not None:
            cmd.extend(["--backfill-workers", str(args.backfill_workers)])
        if getattr(args, "backfill_rate_limit", None) is not None:
            cmd.extend(["--backfill-rate-limit", str(args.backfill_rate_limit)])
        if getattr(args, "backfill_max_full_scan_rows", None) is not None:
            cmd.extend(["--backfill-max-full-scan-rows", str(args.backfill_max_full_scan_rows)])
    if args.apply:
        cmd.append("--apply")
    return cmd


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="軽量移行試験 (--env test --skip-attachments) の複数グループ一括実行・集約レポート")
    parser.add_argument("project_id", help="プロジェクト ID")
    parser.add_argument("--groups", default="", help="実行対象グループ ID（カンマ区切り、省略時は groups.csv 全件）")
    parser.add_argument("--skip-groups", default="", help="除外グループ ID（カンマ区切り）")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ（既定: projects）")
    parser.add_argument("--phase", choices=["pre", "final"], default="pre", help="移行フェーズ（既定: pre）")
    parser.add_argument("--auto-split", action="store_true", help="--auto-split を付けて各グループを実行")
    parser.add_argument("--split-min-pages", type=int, default=None, help="--auto-split 最小目標ページ数")
    parser.add_argument("--split-max-pages", type=int, default=None, help="--auto-split 最大目標ページ数")
    parser.add_argument("--full", action="store_true", help="--full を付けて全件フル転送を実行")
    parser.add_argument("--backfill-in-step2", action="store_true", help="--backfill-in-step2 を付けて Step 2 並列パイプラインで Notion API 補完を実行")
    parser.add_argument("--backfill-workers", type=int, default=None, help="--backfill-in-step2 時の並列ワーカー数（migrate.py 既定: 4）")
    parser.add_argument("--backfill-rate-limit", type=float, default=None, help="--backfill-in-step2 時の Notion API レート上限 req/s（migrate.py 既定: 3.0）")
    parser.add_argument("--backfill-max-full-scan-rows", type=int, default=None, help="--backfill-in-step2 時の全件スキャン上限行数（0で無制限、migrate.py 既定: 1000）")
    parser.add_argument("--finalize-titles", action="store_true", help="開始前に project.py finalize-titles --env test を実行")
    parser.add_argument("--scan-undefined-links", action="store_true", help="全グループ完了後に list_undefined_links.py --env test --refresh-cache を実行（--apply 時のみ）")
    parser.add_argument("--apply", action="store_true", help="実際にテスト環境へ転送する（省略時は DRY-RUN）")
    parser.add_argument("--stop-on-error", action="store_true", help="いずれかのグループで失敗/未完了が発生したら即停止する")
    parser.add_argument("--out-dir", default="", help="集約レポート出力ディレクトリ（既定: <project>/test/runs）")
    args = parser.parse_args(argv)

    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    all_groups = load_groups(proj_dir)
    target_groups = select_target_groups(
        all_groups,
        include_ids=_parse_group_csv_arg(args.groups),
        skip_ids=_parse_group_csv_arg(args.skip_groups),
    )
    if not target_groups:
        print("❌ 実行対象グループがありません。", file=sys.stderr)
        return 2

    started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    run_ts = time.strftime("%Y%m%d_%H%M%S")
    t_all = time.monotonic()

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
            "test",
            "--phase",
            args.phase,
        ]
        print(f"🏷️ finalize-titles を実行します: {' '.join(ft_cmd)}", flush=True)
        ft_proc = subprocess.run(ft_cmd)
        if ft_proc.returncode != 0:
            print(f"❌ finalize-titles が終了コード {ft_proc.returncode} で失敗しました。", file=sys.stderr)
            return int(ft_proc.returncode)

    print(
        f"🧪 軽量移行試験バッチ開始: project={args.project_id} | env=test | phase={args.phase} | "
        f"apply={bool(args.apply)} | groups={len(target_groups)}件 ({', '.join(target_groups)})",
        flush=True,
    )

    group_results: List[Dict[str, Any]] = []
    interrupted = False
    remaining_groups: List[str] = []
    for idx, gid in enumerate(target_groups, start=1):
        paths = get_env_paths(proj_dir, "test", gid)
        runs_dir = paths["runs_dir"]
        cmd = _build_project_run_cmd(args.project_id, gid, args)
        print(f"\n[{idx}/{len(target_groups)}] 🚀 {gid}: {' '.join(cmd)}", flush=True)
        g_wall_start = time.time()
        g_t0 = time.monotonic()
        try:
            proc = subprocess.run(cmd)
            rc = int(proc.returncode)
        except KeyboardInterrupt:
            rc = 130
            interrupted = True
        elapsed = time.monotonic() - g_t0

        split_status = inspect_split_status(runs_dir, "test", gid, args.phase)
        metrics = _collect_new_report_metrics(runs_dir, gid, args.phase, g_wall_start)
        status = determine_group_status(rc, bool(args.apply), split_status)

        rec: Dict[str, Any] = {
            "group_id": gid,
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
        print(
            f"[{idx}/{len(target_groups)}] 結果 {gid}: {status} (rc={rc}, "
            f"{elapsed:.1f}s, err={metrics['errors_count']}, warn={metrics['warnings_count']})",
            flush=True,
        )
        if interrupted or rc == 130:
            interrupted = True
            remaining_groups = list(target_groups[idx - 1:])
            print(f"\n🛑 Ctrl+C (exit 130) を検知したため {gid} で即座に中断しました（次グループへは進みません）。", flush=True)
            break
        if args.stop_on_error and status in ("FAILED", "INCOMPLETE"):
            print(f"🛑 --stop-on-error により {gid} で中断しました。", flush=True)
            break

    ul_scan: Optional[Dict[str, Any]] = None
    if args.scan_undefined_links and args.apply and not interrupted:
        print("\n🔎 UNDEFINED リンク事後スキャンを実行中...", flush=True)
        ul_scan = _run_undefined_links_scan(args.project_id, args.base_dir, proj_dir=proj_dir)

    has_issue = any(g["status"] in ("FAILED", "INCOMPLETE") for g in group_results)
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
        "env": "test",
        "phase": args.phase,
        "apply": bool(args.apply),
        "auto_split": bool(args.auto_split),
        "backfill_in_step2": bool(args.backfill_in_step2),
        "started_at": started_at,
        "finished_at": finished_at,
        "total_elapsed_sec": total_elapsed,
        "overall_status": overall_status,
        "groups": group_results,
        "remaining_groups": remaining_groups,
        "undefined_links_scan": ul_scan,
    }

    out_dir = args.out_dir or os.path.join(proj_dir, "test", "runs")
    os.makedirs(out_dir, exist_ok=True)
    md_path = os.path.join(out_dir, f"lightweight_test_summary_{run_ts}.md")
    json_path = os.path.join(out_dir, f"lightweight_test_summary_{run_ts}.json")
    md_text = render_markdown_report(summary)

    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md_text)
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    print("\n" + md_text)
    print(f"💾 集約レポート (MD)  : {md_path}")
    print(f"💾 集約レポート (JSON): {json_path}")

    if interrupted:
        resume_parts = [
            "python scripts/run_lightweight_test_batch.py",
            args.project_id,
            "--groups",
            ",".join(remaining_groups),
        ]
        if args.base_dir != "projects":
            resume_parts.extend(["--base-dir", args.base_dir])
        if args.phase != "pre":
            resume_parts.extend(["--phase", args.phase])
        if args.auto_split:
            resume_parts.append("--auto-split")
            if args.split_min_pages is not None:
                resume_parts.extend(["--split-min-pages", str(args.split_min_pages)])
            if args.split_max_pages is not None:
                resume_parts.extend(["--split-max-pages", str(args.split_max_pages)])
        if args.full:
            resume_parts.append("--full")
        if args.backfill_in_step2:
            resume_parts.append("--backfill-in-step2")
            if args.backfill_workers is not None:
                resume_parts.extend(["--backfill-workers", str(args.backfill_workers)])
            if args.backfill_rate_limit is not None:
                resume_parts.extend(["--backfill-rate-limit", str(args.backfill_rate_limit)])
            if args.backfill_max_full_scan_rows is not None:
                resume_parts.extend(["--backfill-max-full-scan-rows", str(args.backfill_max_full_scan_rows)])
        if args.scan_undefined_links:
            resume_parts.append("--scan-undefined-links")
        if args.stop_on_error:
            resume_parts.append("--stop-on-error")
        if args.apply:
            resume_parts.append("--apply")
        print(f"\n▶️ 再開コマンド:\n  {' '.join(resume_parts)}")
        return 130

    return 1 if has_issue else 0


if __name__ == "__main__":
    raise SystemExit(main())
