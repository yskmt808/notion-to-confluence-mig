#!/usr/bin/env python3
"""
指定したグループの --via-api 実行ログ（および run_manifest.json）から
新規作成されたページ／DBの Notion ID を抽出し、
registry.json（および任意の checkpoint.json / pre_snapshot.json）から安全に削除するヘルパースクリプト。

デフォルトは DRY-RUN（確認のみ）。実際にファイルを書き換える場合は --apply を指定する。
書き換え前は各ファイルの .bak_<タイムスタンプ> バックアップを自動作成する。
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.atomic_io import atomic_write_text
from src.delta_planner import load_snapshot, save_snapshot
from src.extractor import normalize_notion_id
from src.importer import ConfluenceClient
from src.project_manager import get_env_paths, list_group_manifests, resolve_project_dir
from src.registry import load_registry_file, save_registry_file

_RE_NEW_PAGE_START = re.compile(
    r"新規ページ作成中:\s*\[(?P<title>.*)\]\s*\((?P<nid>[0-9a-fA-F-]+),\s*parent=(?P<parent>[^)]+)\)"
)
_RE_NEW_PAGE_DONE = re.compile(
    r"新規作成完了:\s*\[(?P<title>.*)\]\s*\((?P<nid>[0-9a-fA-F-]+)\s*->\s*(?P<cid>[^)]+)\)"
)
_RE_NEW_DB_START = re.compile(
    r"新規DB抽出・作成開始:\s*\[(?P<title>.*)\]\s*\((?P<nid>[0-9a-fA-F-]+),\s*mode=(?P<mode>[^,)]+)(?:\s*\([^)]*\))?,\s*parent=(?P<parent>[^)]+)\)"
)
_RE_NEW_DB_DONE = re.compile(
    r"新規DB作成完了:\s*\[(?P<title>.*)\]\s*\((?P<nid>[0-9a-fA-F-]+)\s*->\s*(?P<cid>[^,)]+)(?:,\s*mode=(?P<mode>[^)]+))?\)"
)
_RE_TOP_LEVEL_WARN = re.compile(
    r"新規(?:DB|ページ)\s*\[(?P<title>.*)\]\s*\((?P<nid>[0-9a-fA-F-]+)\)\s*の親ページを特定できないためスペース最上位に配置します"
)


def find_latest_via_api_log(runs_dir: str, group_id: str, phase: str = "final") -> Optional[str]:
    """runs_dir から指定グループ・フェーズの最新 *_via_api.log を返す。"""
    if not os.path.isdir(runs_dir):
        return None
    suffixes = (
        [f"_{group_id}_{phase}_via_api.log"]
        if phase in ("pre", "final")
        else [f"_{group_id}_final_via_api.log", f"_{group_id}_pre_via_api.log"]
    )
    candidates = [
        fn for fn in os.listdir(runs_dir)
        if any(fn.endswith(sfx) for sfx in suffixes) and os.path.isfile(os.path.join(runs_dir, fn))
    ]
    if not candidates:
        return None
    candidates.sort()
    return os.path.join(runs_dir, candidates[-1])


def parse_via_api_log_created_nodes(log_path: str) -> Dict[str, Dict[str, str]]:
    """*_via_api.log から新規作成されたページ/DBのメタ情報（正規化 nid -> dict）を抽出する。"""
    pending_parent: Dict[str, str] = {}
    pending_mode: Dict[str, str] = {}
    top_level_nids: Set[str] = set()
    created: Dict[str, Dict[str, str]] = {}

    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m_tw = _RE_TOP_LEVEL_WARN.search(line)
            if m_tw:
                nid = normalize_notion_id(m_tw.group("nid")) or m_tw.group("nid")
                top_level_nids.add(nid)
                pending_parent[nid] = "None"
                continue

            m_ps = _RE_NEW_PAGE_START.search(line)
            if m_ps:
                nid = normalize_notion_id(m_ps.group("nid")) or m_ps.group("nid")
                pending_parent[nid] = m_ps.group("parent").strip()
                continue

            m_ds = _RE_NEW_DB_START.search(line)
            if m_ds:
                nid = normalize_notion_id(m_ds.group("nid")) or m_ds.group("nid")
                pending_parent[nid] = m_ds.group("parent").strip()
                pending_mode[nid] = m_ds.group("mode").strip()
                continue

            m_dd = _RE_NEW_DB_DONE.search(line)
            if m_dd:
                nid = normalize_notion_id(m_dd.group("nid")) or m_dd.group("nid")
                p_val = pending_parent.get(nid, "")
                created[nid] = {
                    "notion_id": nid,
                    "confluence_id": m_dd.group("cid").strip(),
                    "title": m_dd.group("title").strip(),
                    "node_type": "database",
                    "mode": (m_dd.group("mode") or pending_mode.get(nid) or "").strip(),
                    "parent": p_val,
                    "is_top_level": "true" if (nid in top_level_nids or p_val in ("", "None")) else "false",
                    "url": "",
                }
                continue

            m_pd = _RE_NEW_PAGE_DONE.search(line)
            if m_pd:
                nid = normalize_notion_id(m_pd.group("nid")) or m_pd.group("nid")
                p_val = pending_parent.get(nid, "")
                created[nid] = {
                    "notion_id": nid,
                    "confluence_id": m_pd.group("cid").strip(),
                    "title": m_pd.group("title").strip(),
                    "node_type": "page",
                    "mode": "",
                    "parent": p_val,
                    "is_top_level": "true" if (nid in top_level_nids or p_val in ("", "None")) else "false",
                    "url": "",
                }

    return created


def parse_manifest_created_nodes(manifest_path: str) -> Dict[str, Dict[str, str]]:
    """run_manifest.json の created_nodes から正規化 nid -> dict を抽出する。"""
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
        out[nid] = {
            "notion_id": nid,
            "confluence_id": str(item.get("confluence_id") or "").strip(),
            "title": str(item.get("title") or "").strip(),
            "node_type": str(item.get("node_type") or "").strip(),
            "mode": "",
            "parent": "",
            "is_top_level": "false",
            "url": str(item.get("url") or "").strip(),
        }
    return out


def _matches_target_key(key: str, target_nids: Set[str], include_suffixes: bool = True) -> bool:
    """レジストリ/チェックポイント/スナップショットのキーが対象 Notion ID に一致するか判定する。"""
    if not key:
        return False
    base = key
    if include_suffixes and "__" in key:
        base = key.split("__", 1)[0]
    norm_base = normalize_notion_id(base) or base
    return norm_base in target_nids


def _backup_file(path: str, ts: str) -> str:
    bak_path = f"{path}.bak_{ts}"
    shutil.copy2(path, bak_path)
    return bak_path


def cleanup_via_api_targets(
    *,
    registry_path: str,
    target_nids: Set[str],
    checkpoint_path: Optional[str] = None,
    snapshot_path: Optional[str] = None,
    apply: bool = False,
) -> Dict[str, Any]:
    """対象 Notion ID 群を registry / checkpoint / snapshot から抽出（apply=True でバックアップ後に削除）する。"""
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    result: Dict[str, Any] = {
        "registry_removed_keys": [],
        "checkpoint_removed_keys": [],
        "snapshot_removed_keys": [],
        "backups": [],
    }

    if registry_path and os.path.isfile(registry_path):
        reg_data = load_registry_file(registry_path)
        reg_nodes = reg_data.get("nodes") or {}
        rem_keys = sorted(k for k in reg_nodes.keys() if _matches_target_key(str(k), target_nids, include_suffixes=True))
        result["registry_removed_keys"] = rem_keys
        if apply and rem_keys:
            result["backups"].append(_backup_file(registry_path, ts))
            for k in rem_keys:
                reg_nodes.pop(k, None)
            reg_data["nodes"] = reg_nodes
            save_registry_file(registry_path, reg_data)

    if checkpoint_path and os.path.isfile(checkpoint_path):
        with open(checkpoint_path, "r", encoding="utf-8") as f:
            cp_data = json.load(f)
        cp_nodes = cp_data.get("nodes") if isinstance(cp_data, dict) else None
        if isinstance(cp_nodes, dict):
            rem_cp_keys = sorted(k for k in cp_nodes.keys() if _matches_target_key(str(k), target_nids, include_suffixes=True))
            result["checkpoint_removed_keys"] = rem_cp_keys
            if apply and rem_cp_keys:
                result["backups"].append(_backup_file(checkpoint_path, ts))
                for k in rem_cp_keys:
                    cp_nodes.pop(k, None)
                cp_data["nodes"] = cp_nodes
                atomic_write_text(
                    checkpoint_path,
                    json.dumps(cp_data, ensure_ascii=False, indent=2),
                    prefix=".checkpoint_",
                    suffix=".tmp",
                    encoding="utf-8",
                )

    if snapshot_path and os.path.isfile(snapshot_path):
        snap_data = load_snapshot(snapshot_path)
        if snap_data is not None:
            snap_nodes = snap_data.get("nodes") or {}
            rem_snap_keys = sorted(k for k in snap_nodes.keys() if _matches_target_key(str(k), target_nids, include_suffixes=False))
            result["snapshot_removed_keys"] = rem_snap_keys
            if apply and rem_snap_keys:
                result["backups"].append(_backup_file(snapshot_path, ts))
                for k in rem_snap_keys:
                    snap_nodes.pop(k, None)
                snap_data["nodes"] = snap_nodes
                save_snapshot(snapshot_path, snap_data)

    return result


def _build_delete_client_from_env() -> ConfluenceClient:
    """Confluence 削除用に Classic 認証情報 (CONFLUENCE_USERNAME / CONFLUENCE_API_TOKEN) で ConfluenceClient を構築する。"""
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except Exception:
        pass
    conf_url = os.getenv("CONFLUENCE_URL", "").strip()
    conf_api_url = os.getenv("CONFLUENCE_API_URL", "").strip()
    user = os.getenv("CONFLUENCE_USERNAME", "").strip()
    token = os.getenv("CONFLUENCE_API_TOKEN", "").strip()
    base_url = conf_url or conf_api_url
    if not base_url or not user or not token:
        raise RuntimeError(
            "Confluence 削除には Classic 認証情報 (CONFLUENCE_USERNAME / CONFLUENCE_API_TOKEN) と "
            "CONFLUENCE_URL が .env に必要です。"
        )
    return ConfluenceClient(base_url, user, token, web_url=base_url)


def collect_confluence_delete_targets(
    selected: List[Dict[str, str]],
    registry_path: str,
) -> List[Dict[str, str]]:
    """
    selected と registry.json から Confluence 削除対象 (confluence_id 重複排除済み) を構築する。
    static_table / csv_only 作成DB は実体が Confluence page のため node_type を registry 優先で判定し、
    紐づく __wrapper / __details キーの Confluence ID も含める（子ページ・詳細ページ → 本体の順）。
    """
    reg_nodes: Dict[str, Any] = {}
    if registry_path and os.path.isfile(registry_path):
        reg_nodes = load_registry_file(registry_path).get("nodes") or {}

    target_nids = {info["notion_id"] for info in selected if info.get("notion_id")}
    selected_by_nid = {info["notion_id"]: info for info in selected if info.get("notion_id")}

    seen_cids: Set[str] = set()
    aux_targets: List[Dict[str, str]] = []
    main_targets: List[Dict[str, str]] = []

    def _add(cid: str, ntype: str, title: str, nid: str, is_aux: bool) -> None:
        cid_s = str(cid or "").strip()
        if not cid_s or cid_s in seen_cids:
            return
        seen_cids.add(cid_s)
        item = {
            "notion_id": nid,
            "confluence_id": cid_s,
            "node_type": ntype,
            "title": title,
        }
        if is_aux:
            aux_targets.append(item)
        else:
            main_targets.append(item)

    # 1) registry.json 上の対象キーおよび __wrapper / __details 付随ページを先に収集
    for k, ent in reg_nodes.items():
        if not isinstance(ent, dict):
            continue
        ks = str(k)
        if not _matches_target_key(ks, target_nids, include_suffixes=True):
            continue
        is_aux = "__" in ks
        base = ks.split("__", 1)[0] if is_aux else ks
        norm_base = normalize_notion_id(base) or base
        sel = selected_by_nid.get(norm_base) or {}
        mode_l = (sel.get("mode") or "").strip().lower()
        ent_type = str(ent.get("node_type") or "").strip().lower()
        if not ent_type:
            if is_aux or mode_l in ("static_table", "csv_only"):
                ent_type = "page"
            else:
                ent_type = (sel.get("node_type") or "page").strip().lower()
        _add(
            cid=str(ent.get("confluence_id") or ""),
            ntype=("database" if ent_type == "database" else "page"),
            title=str(ent.get("title") or sel.get("title") or ks),
            nid=norm_base,
            is_aux=is_aux,
        )

    # 2) registry.json に未掲載だがログ/マニフェストにある confluence_id を補完
    for info in selected:
        cid = str(info.get("confluence_id") or "").strip()
        if not cid:
            continue
        mode_l = (info.get("mode") or "").strip().lower()
        ntype = "page" if mode_l in ("static_table", "csv_only") else (info.get("node_type") or "page").lower()
        _add(
            cid=cid,
            ntype=("database" if ntype == "database" else "page"),
            title=str(info.get("title") or ""),
            nid=info["notion_id"],
            is_aux=False,
        )

    # 付随ページ（__wrapper / __details）→ 本体の順に削除
    return aux_targets + main_targets


def delete_confluence_targets(
    delete_client: Any,
    targets: List[Dict[str, str]],
) -> Dict[str, Any]:
    """Confluence API v2 で対象ページ/DBを順次削除する（404は既削除として成功扱い）。"""
    deleted = 0
    already_deleted = 0
    failed = 0
    failed_nids: Set[str] = set()
    total = len(targets)

    for idx, t in enumerate(targets, start=1):
        cid = t["confluence_id"]
        ntype = t["node_type"]
        title = t.get("title") or ""
        try:
            ok = delete_client.delete_database(cid) if ntype == "database" else delete_client.delete_page(cid)
            status = getattr(delete_client, "last_delete_status", None)
            if ok:
                deleted += 1
                print(f"  [{idx}/{total}] ✅ 削除完了 [{ntype}] {title} (ID={cid})")
            elif status == 404:
                already_deleted += 1
                print(f"  [{idx}/{total}] ℹ️ 既削除(404) [{ntype}] {title} (ID={cid})")
            else:
                failed += 1
                if t.get("notion_id"):
                    failed_nids.add(t["notion_id"])
                print(f"  [{idx}/{total}] ❌ 削除失敗 [{ntype}] {title} (ID={cid}, HTTP={status})")
        except Exception as e:
            failed += 1
            if t.get("notion_id"):
                failed_nids.add(t["notion_id"])
            print(f"  [{idx}/{total}] ❌ 削除エラー [{ntype}] {title} (ID={cid}): {e}")

    return {
        "total": total,
        "deleted": deleted,
        "already_deleted": already_deleted,
        "failed": failed,
        "failed_nids": failed_nids,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="指定グループの最新 --via-api 実行ログ（または run_manifest.json）から新規作成IDを抽出し、レジストリ等から削除する。"
    )
    p.add_argument("project_id", help="プロジェクトID")
    p.add_argument("group_id", help="グループID")
    p.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ (既定: projects)")
    p.add_argument("--env", choices=["test", "prod"], required=True, help="実行環境 (test / prod)")
    p.add_argument("--phase", choices=["pre", "final", "all"], default="final", help="参照するフェーズ (既定: final)")
    p.add_argument("--log-path", default="", help="明示指定する *_via_api.log パス（省略時は最新を自動選択）")
    p.add_argument("--manifest-path", default="", help="明示指定する run_manifest.json パス（省略時は最新を自動選択）")
    p.add_argument(
        "--types",
        default="all",
        help="対象種別フィルタ: all / db / page（カンマ区切り可、既定: all）",
    )
    p.add_argument(
        "--only-top-level",
        action="store_true",
        help="ログ上で親ページ未特定（parent=None / 最上位配置）と記録された要素のみを対象にする",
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

    log_path = args.log_path.strip() or (find_latest_via_api_log(paths["runs_dir"], args.group_id, phase=args.phase) or "")
    manifest_path = args.manifest_path.strip()
    if not manifest_path:
        manifests = list_group_manifests(
            proj_dir,
            args.env,
            args.group_id,
            phase=(None if args.phase == "all" else args.phase),
        )
        if manifests:
            manifest_path = str(manifests[-1].get("_manifest_path") or "").strip()

    if not log_path and not manifest_path:
        print(
            f"❌ 対象の --via-api ログおよび run_manifest.json が見つかりません ({paths['runs_dir']})",
            file=sys.stderr,
        )
        return 1

    merged: Dict[str, Dict[str, str]] = {}
    if manifest_path and os.path.isfile(manifest_path):
        print(f"📄 マニフェスト参照: {manifest_path}")
        merged.update(parse_manifest_created_nodes(manifest_path))
    if log_path and os.path.isfile(log_path):
        print(f"📄 ログ参照: {log_path}")
        log_nodes = parse_via_api_log_created_nodes(log_path)
        for nid, l_info in log_nodes.items():
            if nid in merged:
                merged[nid] = {
                    **merged[nid],
                    **{k: v for k, v in l_info.items() if v},
                }
            else:
                merged[nid] = l_info

    # フィルタ適用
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

    target_nids = {info["notion_id"] for info in selected}
    delete_targets: List[Dict[str, str]] = []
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
            f"--env {args.env} --phase {args.phase if args.phase != 'all' else 'final'} --via-api --apply"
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
