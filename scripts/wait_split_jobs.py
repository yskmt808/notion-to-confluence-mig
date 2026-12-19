#!/usr/bin/env python3
"""
指定したグループ（複数可）の auto-split 全ジョブが完了するまで待機し、
完了したら正常終了（終了コード 0）するスクリプト。

使用例:
  # 1グループの完了待ち（30秒間隔で確認）
  python scripts/wait_split_jobs.py my_proj G1 --env prod

  # 複数グループの完了待ち（前工程の完了後に次コマンドを実行）
  python scripts/wait_split_jobs.py my_proj G1 G2 --env prod && python project.py run my_proj G3 --env prod --auto-split --apply

  # 失敗時に即終了 / タイムアウト指定
  python scripts/wait_split_jobs.py my_proj G1 --env prod --interval 15 --timeout 3600 --fail-on-failed
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.auto_split import (
    get_split_progress_path,
    load_split_progress,
    summarize_split_progress,
)
from src.project_manager import get_env_paths, resolve_project_dir


def _inspect_group_status(
    proj_dir: str,
    env: str,
    phase: str,
    group_id: str,
) -> Dict[str, Any]:
    """指定グループの auto-split 進捗を1回だけ取得して状態辞書を返す。"""
    runs_dir = os.path.join(proj_dir, env, "runs")
    progress_path = get_split_progress_path(runs_dir, env, group_id, phase)
    if not os.path.exists(progress_path):
        return {
            "group_id": group_id,
            "overall_status": "missing",
            "progress_path": progress_path,
            "total_batches": 0,
            "counts": {"completed": 0, "running": 0, "failed": 0, "pending": 0},
            "completed_estimated_pages": 0,
            "total_pages": 0,
            "batches": [],
        }

    data = load_split_progress(progress_path)
    if not data:
        return {
            "group_id": group_id,
            "overall_status": "unreadable",
            "progress_path": progress_path,
            "total_batches": 0,
            "counts": {"completed": 0, "running": 0, "failed": 0, "pending": 0},
            "completed_estimated_pages": 0,
            "total_pages": 0,
            "batches": [],
        }

    base_cp = get_env_paths(proj_dir, env, group_id)["checkpoint"]
    return summarize_split_progress(data, base_checkpoint_path=base_cp, progress_path=progress_path)


def _format_group_one_liner(summary: Dict[str, Any]) -> str:
    gid = summary.get("group_id", "")
    st = summary.get("overall_status", "unknown")
    if st in ("missing", "unreadable"):
        label = "進捗ファイル待ち" if st == "missing" else "読込再試行中"
        return f"{gid}: {st} ({label})"

    counts = summary.get("counts") or {}
    total_b = int(summary.get("total_batches") or 0)
    done_b = int(counts.get("completed") or 0)
    total_p = int(summary.get("total_pages") or 0)
    done_p = int(summary.get("completed_estimated_pages") or 0)
    pct = (done_p / total_p * 100.0) if total_p > 0 else (100.0 if st == "completed" else 0.0)

    cp_note = ""
    for b in summary.get("batches") or []:
        if b.get("status") in ("running", "failed") and isinstance(b.get("checkpoint"), dict):
            cp = b["checkpoint"]
            cp_note = (
                f", Job{b.get('index')}/{total_b} "
                f"P1:{cp.get('pass1_completed', 0)}/P2:{cp.get('pass2_completed', 0)}"
            )
            break

    return f"{gid}: {st} {done_b}/{total_b} ({pct:.1f}%{cp_note})"


def wait_for_split_groups(
    proj_dir: str,
    group_ids: List[str],
    *,
    env: str = "test",
    phase: str = "pre",
    interval_sec: float = 30.0,
    timeout_sec: float = 0.0,
    fail_on_failed: bool = False,
    quiet: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    print_fn: Callable[[str], None] = print,
) -> Tuple[int, List[Dict[str, Any]]]:
    """全グループの auto-split ジョブが completed になるまで待機する。"""
    unique_groups: List[str] = []
    for g in group_ids:
        gs = str(g).strip()
        if gs and gs not in unique_groups:
            unique_groups.append(gs)

    if not unique_groups:
        print_fn("❌ 監視対象のグループIDを1つ以上指定してください。")
        return 1, []

    interval = max(0.1, float(interval_sec))
    timeout = max(0.0, float(timeout_sec))
    start_mono = monotonic_fn()
    last_snapshot = ""

    while True:
        summaries = [_inspect_group_status(proj_dir, env, phase, gid) for gid in unique_groups]
        line = " | ".join(_format_group_one_liner(s) for s in summaries)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not quiet or line != last_snapshot:
            print_fn(f"[{ts}] {line}")
            last_snapshot = line

        all_completed = all(
            s.get("overall_status") == "completed" and int(s.get("total_batches") or 0) > 0
            for s in summaries
        )
        if all_completed:
            print_fn(f"✅ 指定グループの全ジョブが完了しました ({env}/{phase}): {', '.join(unique_groups)}")
            return 0, summaries

        if fail_on_failed:
            failed_groups = [s.get("group_id", "") for s in summaries if s.get("overall_status") == "failed"]
            if failed_groups:
                print_fn(f"❌ 失敗状態のグループを検知したため終了します: {', '.join(failed_groups)}")
                return 1, summaries

        elapsed = monotonic_fn() - start_mono
        if timeout > 0 and elapsed >= timeout:
            print_fn(f"⏰ タイムアウト ({timeout:.0f}秒) に達しました: {line}")
            return 124, summaries

        wait_s = interval
        if timeout > 0:
            wait_s = min(wait_s, max(0.0, timeout - elapsed))
        sleep_fn(wait_s)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="指定したグループの auto-split 全ジョブが完了するまで待機し、正常終了する",
    )
    parser.add_argument("project_id", help="プロジェクトID")
    parser.add_argument("group_ids", nargs="+", help="監視対象のグループID (複数指定可)")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト格納ディレクトリ (既定: projects)")
    parser.add_argument("--env", choices=["test", "prod"], default="test", help="対象環境 (既定: test)")
    parser.add_argument("--phase", choices=["pre", "final"], default="pre", help="対象フェーズ (既定: pre)")
    parser.add_argument("--interval", type=float, default=30.0, help="確認間隔秒 (既定: 30)")
    parser.add_argument("--timeout", type=float, default=0.0, help="最大待機秒数 (0で無制限。既定: 0)")
    parser.add_argument(
        "--fail-on-failed",
        action="store_true",
        help="いずれかのグループが failed になったら待機を打ち切り終了コード 1 で終了する",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="進捗状態に変化があったときのみログを出力する",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    try:
        rc, _ = wait_for_split_groups(
            proj_dir=proj_dir,
            group_ids=args.group_ids,
            env=args.env,
            phase=args.phase,
            interval_sec=args.interval,
            timeout_sec=args.timeout,
            fail_on_failed=args.fail_on_failed,
            quiet=args.quiet,
        )
        return rc
    except KeyboardInterrupt:
        print("\n🛑 Ctrl+C により待機を中断しました。")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
