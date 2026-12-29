#!/usr/bin/env python3
"""
redo-subtree の Step 4（旧 Confluence ID → 新 Confluence ID の参照張り替え）だけを
registry.json バックアップ（旧）と現在の registry.json（新）の差分から単体で再実行するスクリプト。

- デフォルトは DRY-RUN（更新予定ページを一覧表示するだけで Confluence は書き換えない）。
- 実際に更新する場合は --apply を明示する。
- migration_result.json / api_backfill / prod/ には一切触れないため、
  prod 転送の中断・再開の合間にも安全に実行できる。
"""

from __future__ import annotations

import argparse
import glob
import os
import sys
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from dotenv import load_dotenv

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.importer import ConfluenceClient, ConfluenceImporter  # noqa: E402
from src.project_manager import get_group, load_project_config, resolve_project_dir  # noqa: E402
from src.registry import load_registry_file, normalize_notion_id  # noqa: E402


class _RefRefreshClientProxy:
    """DRY-RUN や --skip-cql を透過的に制御しつつ、更新予定ページを記録するラッパー。"""

    def __init__(self, real_client: Any, apply: bool, skip_cql: bool = False) -> None:
        self._real = real_client
        self._apply = bool(apply)
        self._skip_cql = bool(skip_cql)
        self.planned_updates: List[Dict[str, Any]] = []

    def search_pages_containing_text(
        self,
        space_key: str,
        text: str,
        limit: int = 50,
        space_keys: Optional[List[str]] = None,
    ) -> List[str]:
        if self._skip_cql:
            return []
        return self._real.search_pages_containing_text(
            space_key,
            text,
            limit=limit,
            space_keys=space_keys,
        )

    def get_page_by_id(self, page_id: str, expand: str = "version,ancestors") -> Optional[Dict[str, Any]]:
        return self._real.get_page_by_id(page_id, expand=expand)

    def update_page(self, **kwargs: Any) -> Dict[str, Any]:
        rec = {
            "page_id": str(kwargs.get("page_id") or ""),
            "space_key": str(kwargs.get("space_key") or ""),
            "title": str(kwargs.get("title") or ""),
            "current_version": kwargs.get("current_version"),
        }
        self.planned_updates.append(rec)
        if not self._apply:
            return {"id": rec["page_id"], "dry_run": True}
        return self._real.update_page(**kwargs)


def build_recreated_id_map_from_registries(
    old_nodes: Dict[str, Any],
    new_nodes: Dict[str, Any],
) -> Tuple[Dict[str, Tuple[str, str]], Set[str], Set[str]]:
    """project.py redo-subtree Step 4 と同一ロジックで旧ID→新IDマップを構築する。"""
    recreated_id_map: Dict[str, Tuple[str, str]] = {}
    recreated_nids: Set[str] = set()
    recreated_new_cids: Set[str] = set()
    for raw_nid, old_ent in (old_nodes or {}).items():
        if not isinstance(old_ent, dict):
            continue
        old_cid = str(old_ent.get("confluence_id") or "").strip()
        if not old_cid:
            continue
        nk = normalize_notion_id(raw_nid) or str(raw_nid)
        new_ent = (new_nodes or {}).get(nk) or (new_nodes or {}).get(raw_nid)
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
    return recreated_id_map, recreated_nids, recreated_new_cids


def resolve_old_registry_path(env_dir: str, old_registry_arg: str) -> str:
    raw = str(old_registry_arg or "").strip()
    if raw and raw.lower() != "latest":
        return raw
    cands = sorted(glob.glob(os.path.join(env_dir, "registry.json.bak_*")))
    if not cands:
        raise FileNotFoundError(f"バックアップが見つかりません: {os.path.join(env_dir, 'registry.json.bak_*')}")
    return cands[-1]


def _build_confluence_client() -> ConfluenceClient:
    base_url = (os.getenv("CONFLUENCE_URL") or "").strip().rstrip("/")
    api_url = (os.getenv("CONFLUENCE_API_URL") or base_url).strip().rstrip("/")
    scoped_user = (os.getenv("CONFLUENCE_SCOPED_USERNAME") or "").strip()
    scoped_token = (os.getenv("CONFLUENCE_SCOPED_API_TOKEN") or "").strip()
    user = scoped_user or (os.getenv("CONFLUENCE_USERNAME") or "").strip()
    token = scoped_token or (os.getenv("CONFLUENCE_API_TOKEN") or "").strip()
    if not (base_url and user and token):
        raise RuntimeError("Confluence 認証情報が .env に不足しています (CONFLUENCE_URL / USERNAME / API_TOKEN)")
    return ConfluenceClient(api_url, user, token, web_url=base_url)


def main(argv: Optional[List[str]] = None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(
        description="redo-subtree の Step 4（旧ID→新ID参照張り替え）を registry バックアップ差分から単体実行する",
    )
    parser.add_argument("project_id", help="プロジェクト ID")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ（既定: projects）")
    parser.add_argument("--env", choices=["test", "prod"], default="test", help="対象環境（既定: test）")
    parser.add_argument("--group", default="", help="対象グループ ID（任意: スペース既定値や --scan-tree に使用）")
    parser.add_argument(
        "--old-registry",
        default="latest",
        help="redo 前の旧 registry.json バックアップパス（既定: latest = 最新の registry.json.bak_*）",
    )
    parser.add_argument("--new-registry", default="", help="比較先の新 registry.json パス（既定: <project>/<env>/registry.json）")
    parser.add_argument("--space-keys", default="", help="CQL 検索対象スペースキーをカンマ区切りで限定（省略時は全関連スペース）")
    parser.add_argument("--skip-cql", action="store_true", help="CQL 全文検索を省略し、事前候補ページのみ検査する")
    parser.add_argument("--scan-tree", action="store_true", help="--group 指定時に ZIP ツリーを読み込んで blocks 参照ページも候補へ追加する")
    parser.add_argument("--phase", choices=["pre", "final"], default="pre", help="--scan-tree 時のフェーズ（既定: pre）")
    parser.add_argument("--apply", action="store_true", help="実際に Confluence ページを更新する（省略時は DRY-RUN）")
    args = parser.parse_args(argv)

    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    cfg = load_project_config(proj_dir)
    env_dir = os.path.join(proj_dir, args.env)
    new_reg_path = args.new_registry or os.path.join(env_dir, "registry.json")
    old_reg_path = resolve_old_registry_path(env_dir, args.old_registry)

    if not os.path.isfile(old_reg_path):
        print(f"❌ 旧レジストリが見つかりません: {old_reg_path}", file=sys.stderr)
        return 2
    if not os.path.isfile(new_reg_path):
        print(f"❌ 新レジストリが見つかりません: {new_reg_path}", file=sys.stderr)
        return 2

    env_cfg = ((cfg.get("environments") or {}).get(args.env) or {})
    default_space = str(env_cfg.get("confluence_space_key") or "").strip()
    group_tree = None
    if args.group:
        group = get_group(proj_dir, args.group)
        if args.env == "test":
            default_space = str(group.get("test_confluence_space_key") or default_space).strip()
        else:
            default_space = str(group.get("confluence_space_key") or default_space).strip()
        if args.scan_tree:
            import project as proj_cli
            print(f"📦 --scan-tree: グループ [{args.group}] のツリーを読み込み中 ({args.phase})...", flush=True)
            group_tree = proj_cli._extract_group_tree(proj_dir, group, phase=args.phase)

    old_nodes = load_registry_file(old_reg_path, default_space_key=default_space).get("nodes") or {}
    new_nodes = load_registry_file(new_reg_path, default_space_key=default_space).get("nodes") or {}
    recreated_id_map, recreated_nids, recreated_new_cids = build_recreated_id_map_from_registries(old_nodes, new_nodes)

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"🔗 旧ID→新ID 参照張り替え単体実行 ({mode}) [{args.project_id} / {args.env}]", flush=True)
    print(f"   旧レジストリ: {old_reg_path}", flush=True)
    print(f"   新レジストリ: {new_reg_path}", flush=True)
    print(f"   差分対象ノードID: {len(recreated_id_map)} 件", flush=True)
    if not recreated_id_map:
        print("✅ 旧ID→新ID の差分はありませんでした。")
        return 0

    for old_cid, (new_cid, _u) in list(recreated_id_map.items())[:10]:
        print(f"     - {old_cid} -> {new_cid}", flush=True)
    if len(recreated_id_map) > 10:
        print(f"     ... 他 {len(recreated_id_map) - 10} 件", flush=True)

    space_filter = [s.strip() for s in args.space_keys.split(",") if s.strip()]
    if space_filter:
        # external_migration_map 内の space_key を絞り込んで CQL 検索対象を限定する
        allowed = set(space_filter)
        ext_map = {
            k: v
            for k, v in new_nodes.items()
            if isinstance(v, dict) and str(v.get("space_key") or "").strip() in allowed
        }
        primary_space = space_filter[0]
    else:
        ext_map = new_nodes
        primary_space = default_space

    real_client = _build_confluence_client()
    proxy = _RefRefreshClientProxy(real_client, apply=bool(args.apply), skip_cql=bool(args.skip_cql))

    imp_ref = ConfluenceImporter.__new__(ConfluenceImporter)
    imp_ref.client = proxy
    imp_ref.space_key = primary_space
    imp_ref._lock = threading.RLock()
    imp_ref.migration_map = {}
    imp_ref.external_migration_map = ext_map
    imp_ref._recreated_db_id_map = recreated_id_map
    imp_ref._recreated_db_notion_ids = recreated_nids

    updated_cnt = imp_ref._refresh_recreated_db_references_on_skipped_pages(
        updated_in_pass2_cids=recreated_new_cids,
        root_node=group_tree,
        progress_callback=lambda msg: print(f"   {msg}", flush=True),
    )

    label = "更新完了" if args.apply else "更新予定 (DRY-RUN)"
    print(f"\n✅ {label}: {updated_cnt} ページ", flush=True)
    for rec in proxy.planned_updates[:30]:
        print(f"   - [{rec['space_key']}] {rec['title']} (ID: {rec['page_id']})", flush=True)
    if len(proxy.planned_updates) > 30:
        print(f"   ... 他 {len(proxy.planned_updates) - 30} ページ", flush=True)
    if not args.apply and updated_cnt > 0:
        print("💡 実際に反映するには --apply を付けて再実行してください。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
