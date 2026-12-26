#!/usr/bin/env python3
"""
指定したグループの ZIP 差分転送レポート（*_delta_report.md）および
対応する run_manifest.json から新規作成されたページ／DB の Notion ID を抽出し、
registry.json（および任意の checkpoint.json / pre_snapshot.json）から安全に削除するヘルパースクリプト。

デフォルトは DRY-RUN（確認のみ）。実際にファイルを書き換える場合は --apply を指定する。
書き換え前は各ファイルの .bak_<タイムスタンプ> バックアップを自動作成する。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Set

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.cleanup_via_api_registry import (
    _build_delete_client_from_env,
    cleanup_via_api_targets,
    collect_confluence_delete_targets,
    delete_confluence_targets,
)
from src.extractor import normalize_notion_id
from src.project_manager import get_env_paths, list_group_manifests, resolve_project_dir

# generate_delta_transfer_report_markdown() の各セクション行
_RE_REPORT_TOP_LEVEL = re.compile(
    r"^- \[ \]\s*\[(?P<ntype>[^\]]+)\]\s*\*\*(?P<title>.*)\*\*\s*"
    r"\(Notion:\s*`(?P<nid>[^`]+)`\s*/\s*Confluence:\s*`(?P<cid>[^`]+)`"
)
_RE_REPORT_NEW_PAGE = re.compile(
    r"^-\s*\*\*(?P<title>.*)\*\*\s*\(`(?P<nid>[^`]+)`\s*->\s*`(?P<cid>[^`]+)`"
    r"(?:,\s*parent=`(?P<parent>[^`]*)`)?\)"
)
_RE_REPORT_NEW_DB = re.compile(
    r"^-\s*\*\*(?P<title>.*)\*\*\s*\(`(?P<nid>[^`]+)`\s*->\s*`(?P<cid>[^`]+)`"
    r"(?:,\s*mode=`(?P<mode>[^`]*)`)?(?:,\s*parent=`(?P<parent>[^`]*)`)?\)"
)


def find_latest_zip_delta_report(runs_dir: str, group_id: str, phase: str = "final") -> Optional[str]:
    """runs_dir から指定グループ・フェーズの最新 *_delta_report.md を返す。"""
    if not os.path.isdir(runs_dir):
        return None
    suffixes = (
        [f"_{group_id}_{phase}_delta_report.md"]
        if phase in ("pre", "final")
        else [f"_{group_id}_final_delta_report.md", f"_{group_id}_pre_delta_report.md"]
    )
    candidates = [
        fn for fn in os.listdir(runs_dir)
        if any(fn.endswith(sfx) for sfx in suffixes) and os.path.isfile(os.path.join(runs_dir, fn))
    ]
    if not candidates:
        return None
    candidates.sort()
    return os.path.join(runs_dir, candidates[-1])


def find_manifest_for_zip_delta_report(report_path: str) -> Optional[str]:
    """*_delta_report.md に対応する同一実行タイムスタンプの run_manifest.json を返す。"""
    if not report_path:
        return None
    base = os.path.basename(report_path)
    if not base.endswith("_delta_report.md"):
        return None
    run_dir_name = base[: -len("_delta_report.md")]
    cand = os.path.join(os.path.dirname(report_path), run_dir_name, "run_manifest.json")
    return cand if os.path.isfile(cand) else None


def parse_zip_delta_manifest_created_nodes(manifest_path: str) -> Dict[str, Dict[str, str]]:
    """
    run_manifest.json の created_nodes から正規化 nid -> dict を抽出する。
    同一 notion_id に対する wrapper ページエントリが DB 本体エントリを上書きしないように保護する。
    """
    out: Dict[str, Dict[str, str]] = {}
    with open(manifest_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    for item in (data.get("created_nodes") or []):
        if not isinstance(item, dict):
            continue
        raw_nid = str(item.get("notion_id") or "").strip()
        if not raw_nid or "__" in raw_nid:
            continue
        nid = normalize_notion_id(raw_nid) or raw_nid
        title = str(item.get("title") or "").strip()
        ntype = str(item.get("node_type") or "").strip()
        if nid in out and title.endswith(" (wrapper)") and ntype.lower() == "page":
            continue
        out[nid] = {
            "notion_id": nid,
            "confluence_id": str(item.get("confluence_id") or "").strip(),
            "title": title,
            "node_type": ntype,
            "mode": "",
            "parent": "",
            "is_top_level": "false",
            "url": str(item.get("url") or "").strip(),
        }
    return out


def parse_zip_delta_report_created_nodes(report_path: str) -> Dict[str, Dict[str, str]]:
    """*_delta_report.md から新規作成ページ/DB および最上位配置要素のメタ情報を抽出する。"""
    created: Dict[str, Dict[str, str]] = {}
    section = ""
    with open(report_path, "r", encoding="utf-8", errors="replace") as f:
        for raw_line in f:
            line = raw_line.strip()
            if line.startswith("## ") or line.startswith("### "):
                if "親ページ未特定のためスペース最上位に配置された要素" in line:
                    section = "top_level"
                elif line.startswith("### 新規作成ページ"):
                    section = "new_pages"
                elif line.startswith("### 新規作成DB"):
                    section = "new_dbs"
                else:
                    section = ""
                continue
            if not section or not line.startswith("- "):
                continue

            if section == "top_level":
                m = _RE_REPORT_TOP_LEVEL.search(line)
                if not m:
                    continue
                nid = normalize_notion_id(m.group("nid")) or m.group("nid").strip()
                if not nid or "__" in nid:
                    continue
                existing = created.get(nid) or {}
                created[nid] = {
                    "notion_id": nid,
                    "confluence_id": m.group("cid").strip() or existing.get("confluence_id", ""),
                    "title": m.group("title").strip() or existing.get("title", ""),
                    "node_type": m.group("ntype").strip().lower() or existing.get("node_type", ""),
                    "mode": existing.get("mode", ""),
                    "parent": "最上位",
                    "is_top_level": "true",
                    "url": existing.get("url", ""),
                }
            elif section == "new_pages":
                m = _RE_REPORT_NEW_PAGE.search(line)
                if not m:
                    continue
                nid = normalize_notion_id(m.group("nid")) or m.group("nid").strip()
                if not nid or "__" in nid:
                    continue
                parent = (m.group("parent") or "").strip()
                is_top = parent in ("", "最上位", "None")
                existing = created.get(nid) or {}
                created[nid] = {
                    "notion_id": nid,
                    "confluence_id": m.group("cid").strip(),
                    "title": m.group("title").strip(),
                    "node_type": existing.get("node_type") or "page",
                    "mode": existing.get("mode", ""),
                    "parent": parent or existing.get("parent", ""),
                    "is_top_level": "true" if (is_top or existing.get("is_top_level") == "true") else "false",
                    "url": existing.get("url", ""),
                }
            elif section == "new_dbs":
                m = _RE_REPORT_NEW_DB.search(line)
                if not m:
                    continue
                nid = normalize_notion_id(m.group("nid")) or m.group("nid").strip()
                if not nid or "__" in nid:
                    continue
                parent = (m.group("parent") or "").strip()
                is_top = parent in ("", "最上位", "None")
                existing = created.get(nid) or {}
                created[nid] = {
                    "notion_id": nid,
                    "confluence_id": m.group("cid").strip(),
                    "title": m.group("title").strip(),
                    "node_type": "database",
                    "mode": (m.group("mode") or existing.get("mode") or "").strip(),
                    "parent": parent or existing.get("parent", ""),
                    "is_top_level": "true" if (is_top or existing.get("is_top_level") == "true") else "false",
                    "url": existing.get("url", ""),
                }
    return created


def _find_latest_zip_manifest(
    proj_dir: str,
    env: str,
    group_id: str,
    phase: str,
    runs_dir: str,
) -> Optional[str]:
    """via-api レポートと対になっていない最新の run_manifest.json を返す。"""
    manifests = list_group_manifests(
        proj_dir,
        env,
        group_id,
        phase=(None if phase == "all" else phase),
    )
    for m in reversed(manifests):
        mp = str(m.get("_manifest_path") or "").strip()
        if not mp:
            continue
        run_dir_name = os.path.basename(os.path.dirname(mp))
        via_api_rpt = os.path.join(runs_dir, f"{run_dir_name}_via_api_report.md")
        via_api_log = os.path.join(runs_dir, f"{run_dir_name}_via_api.log")
        if os.path.isfile(via_api_rpt) or os.path.isfile(via_api_log):
            continue
        return mp
    return None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="指定グループの最新 ZIP 差分転送レポート（または run_manifest.json）から新規作成IDを抽出し、レジストリ等から削除する。"
    )
    p.add_argument("project_id", help="プロジェクトID")
    p.add_argument("group_id", help="グループID")
    p.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ (既定: projects)")
    p.add_argument("--env", choices=["test", "prod"], required=True, help="実行環境 (test / prod)")
    p.add_argument("--phase", choices=["pre", "final", "all"], default="final", help="参照するフェーズ (既定: final)")
    p.add_argument("--report-path", default="", help="明示指定する *_delta_report.md パス（省略時は最新を自動選択）")
    p.add_argument("--manifest-path", default="", help="明示指定する run_manifest.json パス（省略時は最新を自動選択）")
    p.add_argument(
        "--types",
        default="all",
        help="対象種別フィルタ: all / db / page（カンマ区切り可、既定: all）",
    )
    p.add_argument(
        "--only-top-level",
        action="store_true",
        help="レポート上で親ページ未特定（最上位配置）と記録された要素のみを対象にする",
    )
    p.add_argument(
        "--only-id",
        action="append",
        default=[],
        help="対象とする Notion ID を絞り込む（複数指定可）",
    )
    p.add_argument(
        "--delete-confluence",
        action="store_true",
        help="Confluence 側の対象ページ/DB（__wrapper / __details 含む）も API v2 で削除する（--apply 併用時のみ実行）",
    )
    p.add_argument("--no-checkpoint", action="store_true", help="checkpoint.json からの削除を行わない")
    p.add_argument("--no-snapshot", action="store_true", help="pre_snapshot.json からの削除を行わない")
    p.add_argument("--apply", action="store_true", help="実際にバックアップを作成して削除を実行する（省略時は DRY-RUN）")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    paths = get_env_paths(proj_dir, args.env, args.group_id)

    report_path = args.report_path.strip() or (
        find_latest_zip_delta_report(paths["runs_dir"], args.group_id, phase=args.phase) or ""
    )
    manifest_path = args.manifest_path.strip()
    if not manifest_path and report_path:
        manifest_path = find_manifest_for_zip_delta_report(report_path) or ""
    if not manifest_path:
        manifest_path = _find_latest_zip_manifest(proj_dir, args.env, args.group_id, args.phase, paths["runs_dir"]) or ""

    if not report_path and not manifest_path:
        print(
            f"❌ 対象の ZIP 差分転送レポート（*_delta_report.md）および run_manifest.json が見つかりません ({paths['runs_dir']})",
            file=sys.stderr,
        )
        return 1

    merged: Dict[str, Dict[str, str]] = {}
    if manifest_path and os.path.isfile(manifest_path):
        print(f"📄 マニフェスト参照: {manifest_path}")
        merged.update(parse_zip_delta_manifest_created_nodes(manifest_path))
    if report_path and os.path.isfile(report_path):
        print(f"📄 レポート参照: {report_path}")
        report_nodes = parse_zip_delta_report_created_nodes(report_path)
        for nid, r_info in report_nodes.items():
            if nid in merged:
                merged[nid] = {
                    **merged[nid],
                    **{k: v for k, v in r_info.items() if v},
                }
            else:
                merged[nid] = r_info

    raw_types = {t.strip().lower() for t in (args.types or "all").split(",") if t.strip()}
    allow_all_types = "all" in raw_types
    allow_db = allow_all_types or "db" in raw_types or "database" in raw_types
    allow_page = allow_all_types or "page" in raw_types
    only_ids = {normalize_notion_id(x) or x for x in (args.only_id or []) if x.strip()}

    selected: List[Dict[str, str]] = []
    for nid, info in sorted(merged.items()):
        ntype = (info.get("node_type") or "").lower()
        if ntype == "database" and not allow_db:
            continue
        if ntype != "database" and not allow_page:
            continue
        if args.only_top_level and info.get("is_top_level") != "true":
            continue
        if only_ids and nid not in only_ids:
            continue
        selected.append(info)

    if not selected:
        print("ℹ️ 条件に一致する新規作成ノードはありませんでした。")
        return 0

    mode_label = "APPLY（実行）" if args.apply else "DRY-RUN（確認のみ）"
    print(f"\n🎯 抽出結果 ({mode_label}): {len(selected)} 件")
    for idx, info in enumerate(selected, start=1):
        p_info = f", parent={info['parent']}" if info.get("parent") else ""
        m_info = f", mode={info['mode']}" if info.get("mode") else ""
        print(
            f"  {idx:2d}. [{info.get('node_type') or '?'}] {info.get('title') or '(無題)'} "
            f"| Notion ID={info['notion_id']} | Confluence ID={info.get('confluence_id') or '-'}{m_info}{p_info}"
        )

    target_nids: Set[str] = {info["notion_id"] for info in selected}
    if args.delete_confluence:
        delete_targets = collect_confluence_delete_targets(selected, paths["registry"])
        print(f"\n🗑️ Confluence 削除対象 ({mode_label}): {len(delete_targets)} 件")
        for idx, dt in enumerate(delete_targets, start=1):
            print(f"  {idx:2d}. [{dt['node_type']}] {dt['title'] or '(無題)'} (Confluence ID={dt['confluence_id']})")
        if args.apply and delete_targets:
            try:
                delete_client = _build_delete_client_from_env()
            except RuntimeError as e:
                print(f"❌ {e}", file=sys.stderr)
                return 1
            del_res = delete_confluence_targets(delete_client, delete_targets)
            print(
                f"📊 Confluence 削除結果: 対象={del_res['total']}, 削除={del_res['deleted']}, "
                f"既削除(404)={del_res['already_deleted']}, 失敗={del_res['failed']}"
            )
            if del_res["failed_nids"]:
                target_nids -= del_res["failed_nids"]
                print(
                    f"⚠️ 削除失敗した Notion ID {len(del_res['failed_nids'])} 件は "
                    f"registry/checkpoint/snapshot から除外せずに保持します。"
                )

    res = cleanup_via_api_targets(
        registry_path=paths["registry"],
        target_nids=target_nids,
        checkpoint_path=(None if args.no_checkpoint else paths["checkpoint"]),
        snapshot_path=(None if args.no_snapshot else paths["snapshot"]),
        apply=bool(args.apply),
    )

    print("\n🧹 削除対象キー集計:")
    print(f"  • registry.json     : {len(res['registry_removed_keys'])} キー ({paths['registry']})")
    if not args.no_checkpoint:
        print(f"  • checkpoint.json   : {len(res['checkpoint_removed_keys'])} キー ({paths['checkpoint']})")
    if not args.no_snapshot:
        print(f"  • pre_snapshot.json : {len(res['snapshot_removed_keys'])} キー ({paths['snapshot']})")

    if args.apply:
        if res["backups"]:
            print("\n💾 バックアップ作成済み:")
            for bp in res["backups"]:
                print(f"  - {bp}")
        print("\n✅ レジストリ等の削除が完了しました。")
        rerun_cmd = (
            f"python project.py run {args.project_id} {args.group_id} "
            f"--env {args.env} --phase {args.phase if args.phase != 'all' else 'final'} --apply"
        )
        if args.delete_confluence:
            print(f"👉 続けて再実行できます:\n   {rerun_cmd}")
        else:
            print(f"👉 Confluence UI 上で上記の Confluence ID を削除したあと、再実行してください:\n   {rerun_cmd}")
    else:
        print("\n💡 上記の内容で削除を実行するには --apply を付けて再実行してください。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
