#!/usr/bin/env python3
"""
移行レポート (migration_issues_*.md) から、ネイティブ DB 作成失敗により
csv_only ページへフォールバックした DB を抽出し、再移行 (redo-subtree) コマンドを出力する。

前提・動作:
- db_triage.csv で手動に csv_only が指定された DB は自動除外する。
- registry.json 上で既に node_type=database として再作成済みの DB は ALREADY_FIXED として除外する。
- デフォルトは対象一覧と DRY-RUN / --apply の redo-subtree コマンドを表示するのみ（破壊操作は行わない）。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Set

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.db_triage import load_db_triage_overrides  # noqa: E402
from src.project_manager import load_groups, resolve_project_dir  # noqa: E402
from src.registry import load_registry_file, normalize_notion_id  # noqa: E402

_FALLBACK_RE = re.compile(
    r"Failed to create native Confluence Database for \[(?P<title>.+?)\] "
    r"\(ID:\s*(?P<db_id>[^)]+)\)\s*\((?P<reason>.*)\)\.\s*"
    r"Falling back to csv_only Confluence page\."
)
_DATE_ERR_RE = re.compile(r"(?:\bdate\b|日付|'start':|datetime|yyyy-mm-dd)", re.IGNORECASE)


def _infer_group_from_report_path(report_path: str, known_group_ids: List[str]) -> str:
    parent_name = os.path.basename(os.path.dirname(report_path))
    # 例: 20261229_010000_G1_pre_batch001_reports
    sorted_gids = sorted((g for g in known_group_ids if g), key=len, reverse=True)
    for gid in sorted_gids:
        if f"_{gid}_" in parent_name:
            return gid
    return ""


def _is_date_error_reason(reason: str) -> bool:
    return bool(_DATE_ERR_RE.search(str(reason or "")))


def find_csv_only_fallbacks(
    proj_dir: str,
    env: str = "test",
    only_group: Optional[str] = None,
    only_date_errors: bool = False,
) -> List[Dict[str, Any]]:
    groups = load_groups(proj_dir)
    known_gids = [str(g.get("group_id") or "").strip() for g in groups if g.get("group_id")]

    reg_path = os.path.join(proj_dir, env, "registry.json")
    reg_nodes: Dict[str, Any] = {}
    if os.path.exists(reg_path):
        reg_nodes = (load_registry_file(reg_path).get("nodes") or {})

    manual_csv_only_by_group: Dict[str, Set[str]] = {}
    for g in groups:
        gid = str(g.get("group_id") or "").strip()
        if not gid:
            continue
        triage_rel = (g.get("db_triage_csv") or f"triage/{gid}_db_triage.csv").strip()
        triage_abs = triage_rel if os.path.isabs(triage_rel) else os.path.join(proj_dir, triage_rel)
        if os.path.exists(triage_abs):
            try:
                ov = load_db_triage_overrides(triage_abs)
                manual_csv_only_by_group[gid] = {
                    normalize_notion_id(k) or k
                    for k, m in ov.items()
                    if str(m or "").strip().lower() == "csv_only"
                }
            except Exception:
                manual_csv_only_by_group[gid] = set()

    runs_dir = os.path.join(proj_dir, env, "runs")
    md_files = sorted(glob.glob(os.path.join(runs_dir, "*_reports", "migration_issues_*.md")))

    # 最新レポート優先で同一 DB の重複を集約
    by_db_norm: Dict[str, Dict[str, Any]] = {}
    for md_path in md_files:
        gid = _infer_group_from_report_path(md_path, known_gids)
        if only_group and gid != only_group:
            continue
        try:
            with open(md_path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        for line in text.splitlines():
            m = _FALLBACK_RE.search(line)
            if not m:
                continue
            title = m.group("title").strip()
            raw_id = m.group("db_id").strip()
            reason = m.group("reason").strip()
            norm_id = normalize_notion_id(raw_id) or raw_id
            is_date_err = _is_date_error_reason(reason)

            reg_entry = reg_nodes.get(norm_id) or reg_nodes.get(raw_id) or {}
            reg_type = str(reg_entry.get("node_type") or "").strip().lower()
            conf_id = str(reg_entry.get("confluence_id") or "").strip()

            if norm_id in manual_csv_only_by_group.get(gid, set()):
                status = "MANUAL_CSV_ONLY"
            elif reg_type == "database":
                status = "ALREADY_FIXED"
            else:
                status = "NEEDS_REDO"

            by_db_norm[norm_id] = {
                "group_id": gid,
                "db_id": raw_id,
                "norm_id": norm_id,
                "title": title,
                "reason": reason,
                "is_date_error": is_date_err,
                "status": status,
                "confluence_id": conf_id,
                "registry_node_type": reg_type,
                "report_path": md_path,
            }

    results = list(by_db_norm.values())
    if only_date_errors:
        results = [r for r in results if r["is_date_error"]]
    results.sort(key=lambda r: (r["group_id"], r["status"], r["title"]))
    return results


def build_redo_commands(
    project_id: str,
    env: str,
    findings: List[Dict[str, Any]],
    skip_attachments: bool = False,
) -> List[str]:
    by_group: Dict[str, List[str]] = {}
    for r in findings:
        if r.get("status") != "NEEDS_REDO" or not r.get("group_id"):
            continue
        by_group.setdefault(r["group_id"], []).append(r["db_id"])
    cmds: List[str] = []
    extra = " --skip-attachments" if (skip_attachments and env == "test") else ""
    for gid in sorted(by_group.keys()):
        ids_csv = ",".join(by_group[gid])
        cmds.append(
            f".venv/bin/python project.py redo-subtree {project_id} {gid} "
            f"--env {env} --subtree-id {ids_csv}{extra} --apply"
        )
    return cmds


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="csv_only フォールバックDBの検出と redo-subtree コマンド生成")
    parser.add_argument("project_id", help="プロジェクトID")
    parser.add_argument("--env", choices=["test", "prod"], default="test", help="対象環境（既定: test）")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ（既定: projects）")
    parser.add_argument("--group", default="", help="特定グループのみ対象")
    parser.add_argument("--only-date-errors", action="store_true", help="日付フォーマット系エラーのみ抽出")
    parser.add_argument("--skip-attachments", action="store_true", help="redo-subtree コマンドに --skip-attachments を付与（--env test 時）")
    parser.add_argument("--json", action="store_true", help="JSON 形式で出力")
    args = parser.parse_args(argv)

    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    findings = find_csv_only_fallbacks(
        proj_dir=proj_dir,
        env=args.env,
        only_group=(args.group.strip() or None),
        only_date_errors=bool(args.only_date_errors),
    )
    redo_cmds = build_redo_commands(
        project_id=args.project_id,
        env=args.env,
        findings=findings,
        skip_attachments=bool(args.skip_attachments),
    )

    if args.json:
        print(json.dumps({"findings": findings, "redo_commands": redo_cmds}, ensure_ascii=False, indent=2))
        return 0

    if not findings:
        print("✅ 該当する csv_only フォールバック DB は見つかりませんでした。")
        return 0

    print(f"🔎 csv_only フォールバック DB 検出結果: {len(findings)} 件 (env={args.env})")
    for r in findings:
        date_tag = " [DATE]" if r["is_date_error"] else ""
        print(
            f"  - [{r['status']}]{date_tag} group={r['group_id'] or '?'} | [{r['title']}] "
            f"(ID: {r['db_id']}, conf={r['confluence_id'] or '-'}, reg_type={r['registry_node_type'] or '-'})"
        )
        print(f"    原因: {r['reason'][:220]}")

    if redo_cmds:
        print("\n🔁 再移行コマンド（まず --apply を外して DRY-RUN 確認推奨）:")
        for c in redo_cmds:
            print(f"  {c}")
    else:
        print("\nℹ️ 再移行対象 (NEEDS_REDO) はありません。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
