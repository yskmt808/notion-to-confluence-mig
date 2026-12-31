#!/usr/bin/env python3
"""
指定した Notion ID（またはタイトル）が、registry.json / checkpoint JSON / split_progress JSON 上で
どの状態になっているかを数行で簡潔に表示する診断スクリプト。

使い方例:
  python scripts/check_node_status.py <NOTION_ID> --project <project_id> --env prod
  python scripts/check_node_status.py <NOTION_ID> --project <project_id> --env prod --group <group_id>
  python scripts/check_node_status.py <NOTION_ID> --registry <registry.json> --checkpoint <checkpoint.json>
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from typing import Any, Dict, List, Optional

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.extractor import normalize_notion_id  # noqa: E402
from src.project_manager import resolve_project_dir  # noqa: E402


def _load_json(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception as exc:
        print(f"  ⚠️ 読込失敗: {path} ({exc})")
        return None


def _find_node_hits(nodes: Any, target_norm: str) -> List[tuple[str, Dict[str, Any]]]:
    hits: List[tuple[str, Dict[str, Any]]] = []
    if not isinstance(nodes, dict):
        return hits
    for k, v in nodes.items():
        if not isinstance(v, dict):
            continue
        kn = normalize_notion_id(v.get("notion_id") or k)
        if kn and kn == target_norm:
            hits.append((k, v))
    return hits


def inspect_registry(path: str, target_norm: str, same_title: str = "") -> None:
    print(f"\n[REGISTRY] {path}")
    if not os.path.exists(path):
        print("  (ファイルなし)")
        return
    data = _load_json(path)
    if not data:
        return
    nodes = data.get("nodes") or {}
    hits = _find_node_hits(nodes, target_norm)
    print(f"  ID一致: {len(hits)} 件 (総ノード={len(nodes)})")
    for k, v in hits:
        print(
            f"    - key={k} | title={v.get('title')!r} | type={v.get('node_type')} | "
            f"conf_id={v.get('confluence_id')} | space={v.get('space_key')} | url={v.get('url')}"
        )
    if same_title:
        st_cf = same_title.strip().casefold()
        t_hits = []
        for k, v in nodes.items():
            if not isinstance(v, dict):
                continue
            vt = str(v.get("title") or "").strip()
            vr = str(v.get("raw_title") or "").strip()
            if vt.casefold() == st_cf or vr.casefold() == st_cf:
                kn = normalize_notion_id(v.get("notion_id") or k)
                if kn != target_norm:
                    t_hits.append((k, v))
        if t_hits:
            print(f"  同名別ID ({same_title!r}): {len(t_hits)} 件")
            for k, v in t_hits[:10]:
                print(
                    f"    - id={k} | title={v.get('title')!r} | type={v.get('node_type')} | "
                    f"conf_id={v.get('confluence_id')} | space={v.get('space_key')}"
                )


def inspect_checkpoint(path: str, target_norm: str, only_hits: bool = False) -> bool:
    if not os.path.exists(path):
        if not only_hits:
            print(f"\n[CHECKPOINT] {path}\n  (ファイルなし)")
        return False
    data = _load_json(path)
    if not data:
        return False
    nodes = data.get("nodes") or {}
    hits = _find_node_hits(nodes, target_norm)
    if only_hits and not hits:
        return False
    print(f"\n[CHECKPOINT] {os.path.basename(path)} (status={data.get('status')}, total={len(nodes)})")
    print(f"  ID一致: {len(hits)} 件")
    for k, v in hits:
        print(
            f"    - key={k} | title={v.get('title')!r} | conf_id={v.get('confluence_id')} | "
            f"shell={v.get('shell_created')} | pass1={v.get('pass1_done')} | pass2={v.get('pass2_done')}"
        )
    return bool(hits)


def inspect_split_progress(path: str, target_norm: str) -> bool:
    data = _load_json(path)
    if not data:
        return False
    batches = data.get("batches") or []
    matched = []
    for idx, b in enumerate(batches, start=1):
        if not isinstance(b, dict):
            continue
        sids = [normalize_notion_id(x) for x in (b.get("subtree_ids") or [])]
        pid = normalize_notion_id(b.get("parent_notion_id") or "")
        if target_norm in sids or target_norm == pid:
            matched.append((idx, len(batches), b, target_norm in sids))
    if not matched:
        return False
    print(f"\n[SPLIT_PROGRESS] {os.path.basename(path)} (batches={len(batches)})")
    for idx, total, b, is_direct in matched:
        role = "subtree_id" if is_direct else "parent_notion_id"
        print(
            f"  - Batch {idx}/{total} [{role}] | status={b.get('status')} | "
            f"exclude_child={b.get('exclude_child_subtrees')} | "
            f"est_pages={b.get('estimated_pages')} | error={b.get('error') or '-'}"
        )
    return True


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="指定 Notion ID のレジストリ / チェックポイント / 分割進捗ステータス確認")
    parser.add_argument("project_id", nargs="?", default="", help="プロジェクト ID またはディレクトリパス（--registry のみ指定時は省略可）")
    parser.add_argument("notion_id", help="確認対象の Notion ID（ハイフン有無不問）")
    parser.add_argument("--env", choices=["test", "prod"], default="prod", help="対象環境（既定: prod）")
    parser.add_argument("--group", default="", help="対象グループ ID（チェックポイント・分割進捗の絞り込み）")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ（既定: projects）")
    parser.add_argument("--registry", default="", help="registry.json パス（直接指定）")
    parser.add_argument("--checkpoint", action="append", default=[], help="checkpoint JSON パス（直接指定・複数可）")
    parser.add_argument("--same-title", default="", help="同名別IDの参考検索タイトル（例: 課題）")
    args = parser.parse_args(argv)

    target_norm = normalize_notion_id(args.notion_id)
    if not target_norm:
        print(f"❌ 有効な Notion ID ではありません: {args.notion_id}", file=sys.stderr)
        return 2

    print(f"🔎 対象 Notion ID: {args.notion_id} (norm={target_norm})")

    reg_path = args.registry
    cp_paths: List[str] = list(args.checkpoint or [])
    split_paths: List[str] = []

    if args.project_id:
        proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
        env_dir = os.path.join(proj_dir, args.env)
        if not reg_path:
            reg_path = os.path.join(env_dir, "registry.json")
        cp_dir = os.path.join(env_dir, "checkpoints")
        runs_dir = os.path.join(env_dir, "runs")
        if os.path.isdir(cp_dir):
            pat = f"{args.group}*.json" if args.group else "*.json"
            cp_paths.extend(sorted(glob.glob(os.path.join(cp_dir, pat))))
        if os.path.isdir(runs_dir):
            pat = f"*{args.group}*split*.json" if args.group else "*split*.json"
            split_paths.extend(sorted(glob.glob(os.path.join(runs_dir, pat))))

    if reg_path:
        inspect_registry(reg_path, target_norm, same_title=args.same_title)

    cp_hits = 0
    explicit_cps = bool(args.checkpoint)
    for cp in cp_paths:
        if inspect_checkpoint(cp, target_norm, only_hits=(not explicit_cps)):
            cp_hits += 1
    if cp_paths and not explicit_cps and cp_hits == 0:
        print(f"\n[CHECKPOINT] {len(cp_paths)} ファイルを確認しましたが ID一致は 0 件でした。")

    sp_hits = 0
    for sp in split_paths:
        if inspect_split_progress(sp, target_norm):
            sp_hits += 1
    if split_paths and sp_hits == 0:
        print(f"\n[SPLIT_PROGRESS] {len(split_paths)} ファイルを確認しましたが該当バッチは 0 件でした。")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
