#!/usr/bin/env python3
"""サブツリー内で取り残されたページ（未移行ページ・タイトル列誤判定でスキップされたDBレコードページ）や
DBプロパティ（select/multi-select選択肢・ヘッダーメタデータ）指定漏れを検出し、復旧するスクリプト。

デフォルトは DRY-RUN（調査・レポート出力のみ）で動作し、--apply 指定時に復旧を実行します。
"""

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from dotenv import load_dotenv

from src.extractor import (
    PageNode,
    analyze_database_child_page_stats,
    database_row_has_substantive_body,
    extract_subtrees_container,
    is_empty_database_row,
    normalize_subtree_queries,
)
from src.html_extractor import HtmlZipExtractor, MultiZipExtractor, expand_bundle_zips
from src.importer import ConfluenceImporter
from src.registry import RegistryLock, load_registry_file, normalize_notion_id, save_registry_file


def scan_subtree_gaps(
    tree_root: PageNode,
    registry_nodes: Dict[str, Dict[str, Any]],
    converter: Any,
) -> Dict[str, List[Dict[str, Any]]]:
    """サブツリーを走査し、取り残されたページ・DBレコードページ漏れ・DBプロパティ漏れを検出する。"""
    missing_pages: List[Dict[str, Any]] = []
    missing_db_records: List[Dict[str, Any]] = []
    missing_db_properties: List[Dict[str, Any]] = []
    missing_db_wrappers: List[Dict[str, Any]] = []

    def _lookup(nid: str) -> Optional[Dict[str, Any]]:
        norm = normalize_notion_id(nid)
        return registry_nodes.get(nid) or registry_nodes.get(norm)

    def _walk(node: PageNode, parent_node: Optional[PageNode] = None) -> None:
        if getattr(node, "_is_virtual_container", False):
            for ch in (getattr(node, "children", None) or []):
                _walk(ch, parent_node=None)
            return

        ntype = getattr(node, "node_type", "page")
        if ntype == "archived":
            return

        reg_entry = _lookup(node.id)

        if ntype == "database":
            stats = analyze_database_child_page_stats(node)
            single_props, multi_props = converter.get_select_field_configurations(node)
            props = getattr(node, "properties", None) or {}
            has_header_meta = bool(
                str(props.get("_db_description") or "").strip()
                or getattr(node, "cover", None)
                or props.get("_db_has_explicit_icon")
                or (getattr(node, "icon", None) and node.icon != "🗄️")
            )

            if not reg_entry or not reg_entry.get("confluence_id"):
                missing_pages.append({
                    "notion_id": node.id,
                    "title": node.title,
                    "node_type": "database",
                    "parent_notion_id": parent_node.id if parent_node else None,
                    "body_rows": stats["body_rows"],
                    "total_rows": stats["total_rows"],
                })
            else:
                conf_db_id = str(reg_entry["confluence_id"])
                if not stats["skip_child_pages"] and stats["body_rows"] > 0:
                    has_details = bool(_lookup(f"{node.id}__details") or _lookup(f"{node.id}__details__1") or reg_entry.get("aggregated_detail_page_id"))
                    missing_rows = [
                        c for c in (node.children or [])
                        if not is_empty_database_row(c)
                        and database_row_has_substantive_body(c)
                        and not _lookup(c.id)
                    ]
                    if not has_details and missing_rows:
                        missing_db_records.append({
                            "notion_id": node.id,
                            "title": node.title,
                            "confluence_db_id": conf_db_id,
                            "body_rows": stats["body_rows"],
                            "total_rows": stats["total_rows"],
                            "missing_row_count": len(missing_rows),
                            "title_column": props.get("title_column") or "",
                        })

                if single_props or multi_props:
                    missing_db_properties.append({
                        "notion_id": node.id,
                        "title": node.title,
                        "confluence_db_id": conf_db_id,
                        "single_select_fields": single_props,
                        "multi_select_fields": multi_props,
                    })

                if has_header_meta and not _lookup(f"{node.id}__wrapper") and not reg_entry.get("wrapper_page_id"):
                    missing_db_wrappers.append({
                        "notion_id": node.id,
                        "title": node.title,
                        "confluence_db_id": conf_db_id,
                        "has_description": bool(str(props.get("_db_description") or "").strip()),
                        "has_cover": bool(getattr(node, "cover", None)),
                        "has_icon": bool(props.get("_db_has_explicit_icon") or (getattr(node, "icon", None) and node.icon != "🗄️")),
                    })

            # DB配下のネスト子ページで未移行のものも検出
            for row in (node.children or []):
                for sub in (getattr(row, "children", None) or []):
                    _walk(sub, parent_node=row)
            return

        if ntype == "page":
            if not reg_entry or not reg_entry.get("confluence_id"):
                missing_pages.append({
                    "notion_id": node.id,
                    "title": node.title,
                    "node_type": "page",
                    "parent_notion_id": parent_node.id if parent_node else None,
                })
            for ch in (getattr(node, "children", None) or []):
                _walk(ch, parent_node=node)

    _walk(tree_root, parent_node=None)
    return {
        "missing_pages": missing_pages,
        "missing_db_records": missing_db_records,
        "missing_db_properties": missing_db_properties,
        "missing_db_wrappers": missing_db_wrappers,
    }


def apply_recovery(
    tree_root: PageNode,
    gaps: Dict[str, List[Dict[str, Any]]],
    importer: ConfluenceImporter,
    registry_path: str,
    parent_id: Optional[str] = None,
) -> Dict[str, int]:
    """検出された取り残しページ・DBレコードページ・DBプロパティ漏れを復旧する。"""
    counts = {
        "recovered_pages_and_dbs": 0,
        "recovered_db_detail_pages": 0,
        "updated_db_properties": 0,
    }

    node_by_id: Dict[str, PageNode] = {}

    def _index_nodes(n: PageNode) -> None:
        if not getattr(n, "_is_virtual_container", False):
            node_by_id[normalize_notion_id(n.id)] = n
        for ch in (getattr(n, "children", None) or []):
            _index_nodes(ch)

    _index_nodes(tree_root)

    # 1. 未移行ページ/DBの復旧（only_unmigrated=True のインポーターで既存をスキップしつつ不足分を作成）
    if gaps["missing_pages"] or gaps["missing_db_records"]:
        importer.import_tree(root_node=tree_root, parent_id=parent_id, overwrite=False)
        counts["recovered_pages_and_dbs"] = len(gaps["missing_pages"])

    # 2. 既存DBでレコードページだけ漏れていた場合の集約詳細ページ復旧
    for item in gaps["missing_db_records"]:
        db_node = node_by_id.get(normalize_notion_id(item["notion_id"]))
        conf_db_id = item["confluence_db_id"]
        if not db_node:
            continue
        body_children = [
            c for c in (db_node.children or [])
            if not is_empty_database_row(c) and database_row_has_substantive_body(c)
        ]
        if not body_children:
            continue
        agg_meta = importer._provision_aggregated_detail_pages(
            db_node=db_node,
            body_children=body_children,
            parent_id=conf_db_id,
            overwrite=False,
        )
        if agg_meta:
            counts["recovered_db_detail_pages"] += len(agg_meta)

    # 3. DBプロパティ（select/multi-select 選択肢）の反映
    for item in gaps["missing_db_properties"]:
        conf_db_id = item["confluence_db_id"]
        single_props = item.get("single_select_fields") or []
        multi_props = item.get("multi_select_fields") or []
        if single_props or multi_props:
            importer.client.update_database_field_options(
                conf_db_id,
                single_select_fields=single_props,
                multi_select_fields=multi_props,
            )
            counts["updated_db_properties"] += 1

    # レジストリへ反映
    if registry_path and os.path.exists(registry_path):
        reg_data = load_registry_file(registry_path, default_space_key=importer.space_key)
        for nid, minfo in (importer.migration_map or {}).items():
            if minfo.get("confluence_id"):
                reg_data.setdefault("nodes", {})[normalize_notion_id(nid) or nid] = minfo
        save_registry_file(registry_path, reg_data)

    return counts


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(
        description="サブツリー内の取り残しページ・DBレコードページ漏れ・DBプロパティ漏れを検出/復旧するスクリプト"
    )
    parser.add_argument("--zip", nargs="+", dest="zip_files", help="Notion Export ZIP ファイル")
    parser.add_argument("--zip-dir", type=str, help="Notion Export ZIP ディレクトリ")
    parser.add_argument("--subtree-id", nargs="+", help="調査・復旧対象のサブツリーIDまたはタイトル")
    parser.add_argument("--registry", required=True, help="移行済みレジストリ JSON パス")
    parser.add_argument("--confluence-parent-id", type=str, default=os.getenv("CONFLUENCE_PARENT_PAGE_ID") or None)
    parser.add_argument("--output-json", type=str, default="", help="検出結果レポートJSONの出力先")
    parser.add_argument("--apply", action="store_true", help="検出した取り残し・プロパティ漏れを実際に復旧する（未指定時はDRY-RUN）")
    args = parser.parse_args()

    zip_paths: List[str] = list(args.zip_files or [])
    if args.zip_dir and os.path.isdir(args.zip_dir):
        for fn in sorted(os.listdir(args.zip_dir)):
            if fn.lower().endswith(".zip"):
                zip_paths.append(os.path.join(args.zip_dir, fn))
    if not zip_paths:
        print("❌ --zip または --zip-dir で ZIP を指定してください。")
        return 1
    zip_paths = expand_bundle_zips(zip_paths)

    if len(zip_paths) == 1:
        tree = HtmlZipExtractor(zip_paths[0]).extract_tree()
    else:
        tree = MultiZipExtractor(zip_paths).extract_tree()

    queries = normalize_subtree_queries(args.subtree_id)
    if queries:
        tree, _ = extract_subtrees_container(tree, queries)

    conf_url = (os.getenv("CONFLUENCE_URL") or "").strip()
    conf_api_url = (os.getenv("CONFLUENCE_API_URL") or conf_url).strip()
    conf_user = (os.getenv("CONFLUENCE_SCOPED_USERNAME") or os.getenv("CONFLUENCE_USERNAME") or "").strip()
    conf_token = (os.getenv("CONFLUENCE_SCOPED_API_TOKEN") or os.getenv("CONFLUENCE_API_TOKEN") or "").strip()
    conf_space = (os.getenv("CONFLUENCE_SPACE_KEY") or "").strip()

    reg_data = load_registry_file(args.registry, default_space_key=conf_space)
    reg_nodes = reg_data.get("nodes", {})

    from src.converter import NotionToConfluenceConverter
    scan_conv = NotionToConfluenceConverter()
    gaps = scan_subtree_gaps(tree, reg_nodes, scan_conv)

    print("\n🔍 サブツリー取り残し・DBプロパティ漏れ調査結果")
    print("=" * 70)
    print(f"- 未移行ページ / DB         : {len(gaps['missing_pages'])} 件")
    for p in gaps["missing_pages"][:20]:
        print(f"    • [{p['node_type']}] {p['title']} (ID: {p['notion_id']})")
    print(f"- DBレコードページ漏れ      : {len(gaps['missing_db_records'])} 件")
    for d in gaps["missing_db_records"][:20]:
        print(f"    • {d['title']} (DB ID: {d['confluence_db_id']}, 本文あり: {d['body_rows']}/{d['total_rows']}, キー列: {d['title_column']})")
    print(f"- DBプロパティ(選択肢)対象  : {len(gaps['missing_db_properties'])} 件")
    print(f"- DBヘッダー(ラッパー)漏れ  : {len(gaps['missing_db_wrappers'])} 件")
    print("=" * 70)

    if args.output_json:
        os.makedirs(os.path.dirname(os.path.abspath(args.output_json)), exist_ok=True)
        with open(args.output_json, "w", encoding="utf-8") as f:
            json.dump(gaps, f, ensure_ascii=False, indent=2)
        print(f"💾 レポートを出力しました: {args.output_json}")

    if not args.apply:
        print("💡 DRY-RUN のため変更は行っていません。復旧を実行するには --apply を付けて再実行してください。")
        return 0

    if not conf_api_url or not conf_user or not conf_token or not conf_space:
        print("❌ --apply 実行には Confluence の環境変数設定が必要です。")
        return 1

    with RegistryLock(args.registry):
        importer = ConfluenceImporter(
            url=conf_url or conf_api_url,
            username=conf_user,
            token=conf_token,
            space_key=conf_space,
            api_url=conf_api_url,
            registry_path=args.registry,
            only_unmigrated=True,
        )
        res = apply_recovery(
            tree_root=tree,
            gaps=gaps,
            importer=importer,
            registry_path=args.registry,
            parent_id=args.confluence_parent_id,
        )
    print(f"✅ 復旧完了: {res}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
