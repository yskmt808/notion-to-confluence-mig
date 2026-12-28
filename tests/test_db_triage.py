"""DB移行方式トリアージ (--db-triage / --import-db-triage) の単体・結合テスト (TCK_00037)。"""

import contextlib
import io
import os
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import MagicMock, patch

import migrate
from src.db_triage import (
    collect_db_triage_rows,
    collect_static_table_candidate_ids,
    export_db_triage_csv,
    format_db_triage_table,
    load_db_triage_overrides,
)
from src.extractor import PageNode, count_migratable_nodes
from src.importer import ConfluenceImporter
try:
    from tests.storage_xml_helper import assert_valid_storage_xml
except ImportError:
    from storage_xml_helper import assert_valid_storage_xml


def _row(rid: str, title: str, has_body: bool = False, block_count: int = 1) -> PageNode:
    blocks = (
        [{"id": f"b-{rid}-{i}", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": f"text {i}"}]}} for i in range(block_count)]
        if has_body
        else []
    )
    return PageNode(
        id=rid,
        title=title,
        node_type="database_row",
        properties={"名前": {"type": "title", "value": title}},
        blocks=blocks,
    )


class TestDbTriage(unittest.TestCase):
    def test_collect_export_load_and_invalid_mode(self):
        db_small = PageNode(
            id="aaaa0000-0000-0000-0000-000000000001",
            title="議事録DB",
            node_type="database",
            children=[_row("r1", "定例1", has_body=True, block_count=3)],
        )
        db_large = PageNode(
            id="aaaa0000-0000-0000-0000-000000000002",
            title="巨大ログDB",
            node_type="database",
            children=[_row(f"rl{i}", f"Log-{i}", has_body=(i < 10), block_count=2) for i in range(300)],
        )
        root = PageNode(
            id="root-1",
            title="Root",
            node_type="page",
            blocks=[
                {"type": "child_database", "is_linked_database": True, "database_id": "aaaa0000-0000-0000-0000-000000000001"},
                {"type": "link_to_page", "link_to_page": {"database_id": "aaaa0000-0000-0000-0000-000000000001"}},
            ],
            children=[db_small, db_large],
        )

        rows = collect_db_triage_rows(root, individual_db_child_threshold=5)
        self.assertEqual(len(rows), 2)
        self.assertNotIn("parent_path", rows[0])
        self.assertEqual(rows[0]["migration_mode"], "individual")
        self.assertEqual(rows[0]["embedded_view_count"], 2)
        self.assertIn("小規模DB", rows[0]["recommendation"])
        self.assertEqual(rows[1]["migration_mode"], "aggregated")
        self.assertEqual(rows[1]["total_rows"], 300)
        self.assertEqual(rows[1]["total_body_blocks"], 20)
        self.assertEqual(rows[1]["embedded_view_count"], 0)
        self.assertIn("大規模DB注意", rows[1]["recommendation"])
        self.assertNotIn("static_table", rows[1]["recommendation"])

        table_str = format_db_triage_table(rows)
        self.assertIn("議事録DB", table_str)
        self.assertIn("埋め込み: 2件", table_str)
        self.assertIn("巨大ログDB", table_str)

        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = os.path.join(tmpdir, "triage.csv")
            export_db_triage_csv(rows, csv_path)
            loaded = load_db_triage_overrides(csv_path)
            self.assertEqual(loaded["aaaa0000000000000000000000000001"], "individual")
            self.assertEqual(loaded["aaaa0000000000000000000000000002"], "aggregated")

            bad_csv = os.path.join(tmpdir, "bad.csv")
            with open(bad_csv, "w", encoding="utf-8") as f:
                f.write("db_id,migration_mode\naaaa0000000000000000000000000001,invalid_mode\n")
            with self.assertRaises(ValueError):
                load_db_triage_overrides(bad_csv)

            static_csv = os.path.join(tmpdir, "static_table.csv")
            with open(static_csv, "w", encoding="utf-8") as f:
                f.write("db_id,migration_mode\naaaa0000000000000000000000000001,static_table\n")
            static_loaded = load_db_triage_overrides(static_csv)
            self.assertEqual(static_loaded["aaaa0000000000000000000000000001"], "static_table")

    def test_count_and_importer_mode_overrides_skip_and_aggregated(self):
        db_skip = PageNode(
            id="db-skip-id",
            title="除外DB",
            node_type="database",
            children=[_row("rs1", "Row S1", has_body=True)],
        )
        db_agg = PageNode(
            id="db-agg-id",
            title="集約DB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}}},
            children=[_row("ra1", "Row A1", has_body=True)],
        )
        root = PageNode(id="root-1", title="Root", node_type="page", children=[db_skip, db_agg])

        overrides = {"db-skip-id": "skip", "db-agg-id": "aggregated"}
        # Root(1) + 除外DB(0) + 集約DB本体(1) + 集約ページ(1) = 3
        self.assertEqual(count_migratable_nodes(root, db_mode_overrides=overrides), 3)

        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None
        mock_client.get_database_views.return_value = [{"id": "v1", "name": "すべてのデータ", "type": "table"}]
        mock_client.get_database_entries.return_value = []
        created_pages = []

        def fake_create_page(space_key, title, body, parent_id=None):
            pid = f"p_{len(created_pages) + 1}"
            created_pages.append({"id": pid, "title": title, "parent_id": parent_id, "body": body})
            return {"id": pid, "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"}}

        mock_client.create_page.side_effect = fake_create_page
        mock_client.create_database.return_value = {"id": "db_1", "_links": {"webui": "/spaces/D/database/db_1"}}
        mock_client.get_page_by_id.return_value = {"id": "p_1", "version": {"number": 1}}

        mock_dashboard = MagicMock()
        importer = ConfluenceImporter(
            "https://example.atlassian.net/wiki",
            "user",
            "tok",
            space_key="D",
            dashboard=mock_dashboard,
            db_mode_overrides=overrides,
        )
        importer.client = mock_client

        mapping = importer.import_tree(root, parent_id="parent-0", overwrite=False)

        mock_dashboard.start.assert_called_once_with(3)
        mock_client.create_database.assert_called_once()
        created_titles = [p["title"] for p in created_pages]
        self.assertEqual(created_titles, ["Root", "集約DB - 詳細ページ一覧"])
        self.assertNotIn("db-skip-id", mapping)
        self.assertIn("db-agg-id", mapping)

    def test_cli_dry_run_db_triage_option_b_and_import_db_triage(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = os.path.join(tmpdir, "sample.zip")
            db_id = "bbbb0000000000000000000000000001"
            rid = "cccc0000000000000000000000000001"
            entries = {
                "Root aaaa0000000000000000000000000001.html": (
                    "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Root</title></head>"
                    "<body><header><h1 class='page-title'>Root</h1></header>"
                    f"<div class='page-body'><a href='MyDB%20{db_id}.csv'>MyDB</a></div></body></html>"
                ),
                f"Root/MyDB {db_id}.csv": ("\ufeff名前,メモ\nRow1,memo\n").encode("utf-8"),
                f"Root/MyDB/Row1 {rid}.html": (
                    "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Row1</title></head>"
                    "<body><header><h1 class='page-title'>Row1</h1></header>"
                    "<div class='page-body'><p>詳細本文</p></div></body></html>"
                ),
            }
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for k, v in entries.items():
                    zf.writestr(k, v.encode("utf-8") if isinstance(v, str) else v)

            orig_cwd = os.getcwd()
            os.chdir(tmpdir)
            try:
                # 1. 通常の --dry-run ではトリアージ表・CSVを出力しない (案B)
                buf_plain = io.StringIO()
                with patch("sys.argv", ["migrate.py", "--zip", zip_path, "--dry-run", "--no-dashboard"]), \
                     contextlib.redirect_stdout(buf_plain):
                    migrate.main()
                self.assertNotIn("[DB Triage]", buf_plain.getvalue())
                self.assertFalse(os.path.exists(os.path.join(tmpdir, "reports", "db_triage.csv")))

                # 2. --dry-run --db-triage 指定時はテーブル表示＆CSV出力
                triage_csv = os.path.join(tmpdir, "custom_triage.csv")
                buf_triage = io.StringIO()
                with patch("sys.argv", ["migrate.py", "--zip", zip_path, "--dry-run", "--no-dashboard", "--db-triage", triage_csv]), \
                     contextlib.redirect_stdout(buf_triage):
                    migrate.main()
                self.assertIn("[DB Triage]", buf_triage.getvalue())
                self.assertTrue(os.path.exists(triage_csv))

                # 3. 出力したCSVを skip に編集して --import-db-triage で読み込めること
                with open(triage_csv, "r", encoding="utf-8-sig") as f:
                    content = f.read().replace(",aggregated,", ",skip,")
                with open(triage_csv, "w", encoding="utf-8-sig") as f:
                    f.write(content)

                buf_imp = io.StringIO()
                with patch("sys.argv", ["migrate.py", "--zip", zip_path, "--dry-run", "--no-dashboard", "--import-db-triage", triage_csv]), \
                     contextlib.redirect_stdout(buf_imp):
                    migrate.main()
                self.assertIn("DBトリアージ上書き定義を読み込みました", buf_imp.getvalue())
            finally:
                os.chdir(orig_cwd)

    def test_page_embed_prefers_uuid_over_same_name_database(self):
        """page (node_type=page) として移行された埋め込みが同名別DBに奪われないこと"""
        from src.converter import NotionToConfluenceConverter
        from src.extractor import PageNode

        conv = NotionToConfluenceConverter()
        conv.migration_map = {
            "4157be77-284d-8021-b09e-f9e9a1a7475d": {
                "node_type": "database",
                "title": "同じ名前",
                "url": "https://example.atlassian.net/wiki/spaces/S/database/7110696",
                "views": {},
            },
            "4167be77-284d-8019-9cbe-e3bfa907e63e": {
                "node_type": "page",
                "title": "同じ名前 (2)",
                "url": "https://example.atlassian.net/wiki/spaces/S/pages/7045206",
            },
        }
        page = PageNode(
            id="parent-1",
            title="親ページ",
            node_type="page",
            blocks=[
                {
                    "id": "4167be77-284d-8019-9cbe-e3bfa907e63e",
                    "type": "child_database",
                    "is_linked_database": True,
                    "database_id": "4167be77-284d-8019-9cbe-e3bfa907e63e",
                    "data_sources": [{"name": "同じ名前", "id": "4167be77-284d-8019-9cbe-e3bfa907e63e"}],
                    "views": [{"name": "同じ名前", "type": "table"}],
                }
            ],
        )
        html_out = conv.generate_page_content(page)
        self.assertIn('ac:name="include"', html_out)
        self.assertIn('ri:content-title="同じ名前 (2)"', html_out)
        self.assertNotIn("7110696", html_out)
        self.assertNotIn('ri:content-title="同じ名前"', html_out)

    def test_html_extractor_resolves_short_uuid_db_row_directory(self):
        """同名DB衝突時にNotionが生成する `<DB名> <先頭4桁>-<末尾4桁>/` 配下の行HTMLを正しく読み込むこと"""
        import zipfile
        from src.html_extractor import HtmlZipExtractor
        from src.importer import database_row_has_substantive_body

        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = os.path.join(tmpdir, "short_uuid_db.zip")
            db1_id = "4157be77284d8021b09ef9e9a1a7475d"
            db2_id = "4167be77284d80199cbee3bfa907e63e"
            row_id = "41d7be77284d8079a310e1733e48a15a"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr(
                    "親ページ 4137be77284d801d9fcfc13c0989f376.html",
                    '<html><body><article><header><h1 class="page-title">親ページ</h1></header><div class="page-body"></div></article></body></html>',
                )
                zf.writestr(
                    f"親ページ/同じ名前 {db1_id}.csv",
                    "名前\nItemA\n",
                )
                zf.writestr(
                    f"親ページ/同じ名前 {db2_id}.csv",
                    "名前\nraw6\n",
                )
                zf.writestr(
                    f"親ページ/同じ名前 4167-e63e/raw6 {row_id}.html",
                    f'<html><head><title>raw6</title></head><body><article id="{row_id}" class="page"><header><h1 class="page-title">raw6</h1></header><div class="page-body"><p>詳細テスト</p></div></article></body></html>',
                )

            tree = HtmlZipExtractor(zip_path).extract_tree()
            db2 = next(c for c in tree.children if c.node_type == "database" and c.id.replace("-", "") == db2_id)
            self.assertEqual(len(db2.children), 1)
            self.assertEqual(len(db2.children[0].blocks), 1)
            self.assertTrue(database_row_has_substantive_body(db2.children[0]))

    def test_column_referenced_db_recommends_individual_mode(self):
        """レコード子ページが他DBのカラム値として参照されている場合、DBトリアージの推奨がindividualになること"""
        ref_row_id = "11111111-1111-1111-1111-111111111111"
        db_target_rows = [_row(ref_row_id, "参照される行", has_body=True)] + [
            _row(f"11111111-1111-1111-1111-11111111{i:04x}", f"Row-{i}", has_body=True)
            for i in range(2, 36)
        ]
        db_target = PageNode(
            id="aaaa0000-0000-0000-0000-000000000010",
            title="参照先DB",
            node_type="database",
            children=db_target_rows,
        )
        db_caller_row = _row("22222222-2222-2222-2222-222222222222", "呼出元行", has_body=False)
        db_caller_row.properties["関連"] = {
            "type": "relation",
            "relations": [{"id": ref_row_id, "text": "参照される行"}],
        }
        db_caller = PageNode(
            id="aaaa0000-0000-0000-0000-000000000020",
            title="呼出元DB",
            node_type="database",
            children=[db_caller_row],
        )
        db_unreferenced = PageNode(
            id="aaaa0000-0000-0000-0000-000000000030",
            title="独立標準DB",
            node_type="database",
            children=[
                _row(f"33333333-3333-3333-3333-33333333{i:04x}", f"Plain-{i}", has_body=True)
                for i in range(1, 36)
            ],
        )
        root = PageNode(id="root-ref-triage", title="Root", node_type="page", children=[db_target, db_caller, db_unreferenced])

        triage_rows = {r["db_title"]: r for r in collect_db_triage_rows(root)}
        self.assertIn("individual推奨", triage_rows["参照先DB"]["recommendation"])
        self.assertEqual(triage_rows["独立標準DB"]["recommendation"], "✅ 標準 (aggregated推奨)")

    def test_db_triage_consolidate_csv_roundtrip_and_duplicate_hint(self):
        """同名DBが複数ある場合にconsolidate候補が提示され、CSVでconsolidate/consolidate_targetを読み込めること"""
        from src.db_triage import load_db_triage_consolidations

        db1 = PageNode(id="11111111-1111-1111-1111-111111111111", title="案件管理", node_type="database", children=[_row("r1", "A")])
        db2 = PageNode(id="22222222-2222-2222-2222-222222222222", title="案件管理", node_type="database", children=[_row("r2", "B")])
        root = PageNode(id="root-c", title="Root", node_type="page", children=[db1, db2])

        rows = collect_db_triage_rows(root)
        self.assertTrue(all("consolidate候補" in r["recommendation"] for r in rows))

        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = os.path.join(tmpdir, "triage.csv")
            rows[1]["migration_mode"] = "consolidate"
            rows[1]["consolidate_target"] = rows[0]["db_id"]
            export_db_triage_csv(rows, csv_path)

            overrides = load_db_triage_overrides(csv_path)
            consolidations = load_db_triage_consolidations(csv_path)
            self.assertEqual(overrides["22222222222222222222222222222222"], "consolidate")
            self.assertEqual(
                consolidations["22222222222222222222222222222222"],
                "11111111111111111111111111111111",
            )

    def test_apply_db_consolidations_selects_newest_per_title_and_unions_deleted_rows(self):
        """統合時に同一タイトル行はlast_edited_timeが最新のものを採用し、片方にしか無い削除済みレコードも和集合で残すこと"""
        from src.db_triage import apply_db_consolidations
        from src.extractor import count_migratable_nodes

        r_old = PageNode(
            id="row-old",
            title="共通タスク",
            node_type="database_row",
            last_edited_time="2026-01-01T00:00:00.000Z",
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "古い本文"}]}}],
        )
        r_new = PageNode(
            id="row-new",
            title="共通タスク",
            node_type="database_row",
            last_edited_time="2026-05-01T00:00:00.000Z",
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "新しい本文"}]}}],
        )
        r_deleted_in_target = PageNode(
            id="row-only-in-copy",
            title="コピー元で残っていたタスク",
            node_type="database_row",
            last_edited_time="2026-02-01T00:00:00.000Z",
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "削除分"}]}}],
        )
        r_only_in_target = PageNode(
            id="row-only-in-target",
            title="統合先のみのタスク",
            node_type="database_row",
            last_edited_time="2026-03-01T00:00:00.000Z",
        )

        db_target = PageNode(
            id="aaaa1111-1111-1111-1111-111111111111",
            title="Tasks",
            node_type="database",
            children=[r_old, r_only_in_target],
        )
        db_copy = PageNode(
            id="bbbb2222-2222-2222-2222-222222222222",
            title="Tasks",
            node_type="database",
            children=[r_new, r_deleted_in_target],
        )
        root = PageNode(id="root-merge", title="Root", node_type="page", children=[db_target, db_copy])

        resolved, row_aliases = apply_db_consolidations(
            root,
            {"bbbb2222222222222222222222222222": "aaaa1111111111111111111111111111"},
        )
        self.assertEqual(resolved, {"bbbb2222222222222222222222222222": "aaaa1111111111111111111111111111"})
        self.assertEqual(row_aliases.get("row-old"), "row-new")

        merged_ids = [c.id for c in db_target.children]
        self.assertEqual(merged_ids, ["row-new", "row-only-in-target", "row-only-in-copy"])
        self.assertEqual(
            count_migratable_nodes(
                root,
                db_mode_overrides={"bbbb2222222222222222222222222222": "consolidate"},
            ),
            3,  # Root(1) + db_target(1) + 集約詳細ページ(1), db_copyは0
        )

    def test_converter_renders_consolidated_source_db_as_default_view_embed(self):
        """統合元DBの配置箇所およびリンクDB参照が統合先DBのデフォルトビュー埋め込みに変換されること"""
        from src.converter import NotionToConfluenceConverter

        conv = NotionToConfluenceConverter()
        conv.migration_map = {
            "bbbb2222-2222-2222-2222-222222222222": {
                "confluence_id": "db-target-conf-1",
                "title": "Tasks",
                "url": "https://example.atlassian.net/wiki/spaces/S/database/db-target-conf-1",
                "node_type": "database",
                "views": {"All": "v-all"},
                "is_consolidated_alias": True,
            }
        }
        page = PageNode(
            id="parent-copy-holder",
            title="コピー元親ページ",
            node_type="page",
            blocks=[
                {
                    "id": "bbbb2222-2222-2222-2222-222222222222",
                    "type": "child_database",
                    "database_title": "Tasks",
                },
                {
                    "id": "link-block-1",
                    "type": "child_database",
                    "is_linked_database": True,
                    "database_id": "bbbb2222-2222-2222-2222-222222222222",
                    "data_sources": [{"name": "Tasks", "id": "bbbb2222-2222-2222-2222-222222222222"}],
                    "views": [{"name": "Board", "type": "board"}],
                },
            ],
        )
        html_out = conv.generate_page_content(page)
        self.assertEqual(html_out.count('ac:name="native-embed:database"'), 2)
        self.assertIn("https://example.atlassian.net/wiki/spaces/S/database/db-target-conf-1", html_out)
        self.assertNotIn("savedViewId=", html_out)

    def test_populate_consolidated_aliases_reuses_shared_view_per_unique_source_name(self):
        """重複する別名DB名に対して統合先DB上で共通ビューを1つだけ作成・再利用し、savedViewId付きで埋め込むこと"""
        from unittest.mock import MagicMock
        from src.converter import NotionToConfluenceConverter
        from src.importer import ConfluenceImporter

        db_target = PageNode(id="aaaa1111-1111-1111-1111-111111111111", title="統合先DB", node_type="database")
        db_b1 = PageNode(id="bbbb2222-2222-2222-2222-222222222222", title="別名B", node_type="database")
        db_b2 = PageNode(id="cccc3333-3333-3333-3333-333333333333", title="別名B", node_type="database")
        db_c1 = PageNode(id="dddd4444-4444-4444-4444-444444444444", title="別名C", node_type="database")
        root = PageNode(id="root-alias", title="Root", node_type="page", children=[db_target, db_b1, db_b2, db_c1])

        imp = ConfluenceImporter.__new__(ConfluenceImporter)
        imp._lock = __import__("threading").RLock()
        imp._resolved_consolidations = {
            "bbbb2222222222222222222222222222": "aaaa1111111111111111111111111111",
            "cccc3333333333333333333333333333": "aaaa1111111111111111111111111111",
            "dddd4444444444444444444444444444": "aaaa1111111111111111111111111111",
        }
        imp._consolidated_row_aliases = {}
        imp.migration_map = {
            db_target.id: {
                "confluence_id": "conf-db-1",
                "title": "統合先DB",
                "url": "https://example.atlassian.net/wiki/spaces/S/database/conf-db-1",
                "node_type": "database",
                "views": {"All": "v-all"},
            }
        }
        imp.client = MagicMock()
        imp.client.create_database_view.side_effect = [
            {"id": "v-b", "name": "別名B"},
            {"id": "v-c", "name": "別名C"},
        ]

        imp._populate_consolidated_aliases(root)

        # 「別名B」は2つあるが create_database_view は1回だけ呼ばれること
        self.assertEqual(imp.client.create_database_view.call_count, 2)
        self.assertEqual(imp.migration_map[db_b1.id]["consolidated_view_id"], "v-b")
        self.assertEqual(imp.migration_map[db_b2.id]["consolidated_view_id"], "v-b")
        self.assertEqual(imp.migration_map[db_c1.id]["consolidated_view_id"], "v-c")

        conv = NotionToConfluenceConverter()
        conv.migration_map = imp.migration_map
        page = PageNode(
            id="p-b2",
            title="親",
            node_type="page",
            blocks=[{"id": db_b2.id, "type": "child_database", "database_title": "別名B"}],
        )
        html_out = conv.generate_page_content(page)
        self.assertIn("https://example.atlassian.net/wiki/spaces/S/database/conf-db-1?savedViewId=v-b", html_out)
        self.assertIn('ac:name="native-embed:database"', html_out)

    def test_generate_database_csv_includes_extra_views_for_creation_without_put(self):
        """POST /api/v2/databases 用のCSVに埋め込みビュー・統合元ビューを含められること"""
        from src.converter import NotionToConfluenceConverter

        conv = NotionToConfluenceConverter()
        db = PageNode(
            id="db-extra-views",
            title="MasterDB",
            node_type="database",
            children=[_row("r1", "Row1")],
        )
        csv_body = conv.generate_database_csv(
            db,
            {"r1": "https://example.atlassian.net/wiki/spaces/S/pages/101"},
            use_text_title=True,
            extra_views=[
                {"name": "別名B", "layout": "table"},
                {"name": "別名B", "layout": "table"},  # 重複は除外
                {"name": "ギャラリービュー", "layout": "gallery"},
            ],
        )
        self.assertIn('すべてのデータ,table,"","",', csv_body)
        self.assertIn('別名B,table,"","",', csv_body)
        self.assertIn('ギャラリービュー,gallery,"","",', csv_body)
        self.assertEqual(csv_body.count("別名B,table"), 1)

    def test_verifier_treats_404_on_views_as_default_view_when_no_extra_views_expected(self):
        """view未定義等で /views が404を返す場合、追加ビュー不要なDBはFAILではなくPASS扱いになること"""
        from unittest.mock import MagicMock, patch
        from src.verifier import MigrationVerifier

        client = MagicMock()
        client.base_url = "https://example.atlassian.net/wiki"
        client.auth = ("u", "t")
        client.get_database_views.return_value = []
        client._last_views_error_status = {"d-404": 404}
        client.get_database_entries.return_value = []
        client.get_database_fields.return_value = [{"name": "名前", "type": "text"}]

        db = PageNode(id="n-db", title="SimpleDB", node_type="database", properties={"title_column": "名前", "schema": {"名前": {"type": "text"}}})
        with patch("src.verifier.requests.get", return_value=MagicMock(ok=True, status_code=200, json=lambda: {"id": "d-404", "title": "SimpleDB"})):
            res = MigrationVerifier(client).verify_database_node(db, "d-404")
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(res["issues"], [])

    def test_export_and_load_db_triage_max_cells_override_and_importer_split(self):
        """db_triage.csv に max_db_create_cells 列が出力・読込でき、Importer でDBごとにセル上限を上書きできること"""
        import csv
        import tempfile
        from unittest.mock import patch
        from src.db_triage import (
            collect_db_triage_rows,
            export_db_triage_csv,
            load_db_triage_cell_limits,
        )
        from src.importer import ConfluenceImporter

        db = PageNode(
            id="11111111-1111-1111-1111-111111111111",
            title="PerDbCellLimitDB",
            node_type="database",
            properties={"schema": {"Name": {"type": "title"}, "ColA": {"type": "text"}}},
            children=[
                PageNode(
                    id=f"row-{i}",
                    title=f"R{i}",
                    node_type="database_row",
                    properties={
                        "Name": {"type": "title", "value": f"R{i}"},
                        "ColA": {"type": "text", "value": f"v{i}"},
                    },
                )
                for i in range(1, 7)
            ],
        )
        root = PageNode(id="root-0", title="Root", node_type="page", children=[db])
        triage_rows = collect_db_triage_rows(root)
        self.assertIn("max_db_create_cells", triage_rows[0])

        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = os.path.join(tmpdir, "db_triage.csv")
            export_db_triage_csv(triage_rows, csv_path)
            with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                loaded_rows = list(csv.DictReader(f))
            self.assertIn("max_db_create_cells", loaded_rows[0])
            loaded_rows[0]["max_db_create_cells"] = "4"
            with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=list(loaded_rows[0].keys()))
                writer.writeheader()
                writer.writerows(loaded_rows)

            cell_limits = load_db_triage_cell_limits(csv_path)
            self.assertEqual(cell_limits, {"11111111111111111111111111111111": 4})

        with patch("src.importer.ConfluenceClient") as mock_cli_cls:
            cli = mock_cli_cls.return_value
            cli.web_url = "https://example.atlassian.net/wiki"
            cli.base_url = "https://example.atlassian.net/wiki"
            cli.get_space_id.return_value = "sp-1"
            cli.get_page_by_title.return_value = None
            cli.get_database_by_title.return_value = None
            cli.get_database_entries.return_value = []
            cli.get_database_views.return_value = [{"id": "v1", "name": "すべてのデータ", "type": "table"}]
            cli.create_database.return_value = {
                "id": "db-901",
                "_links": {"webui": "/spaces/S/database/db-901"},
            }
            cli.upload_attachment.return_value = {"id": "att-1"}
            cli.get_page_by_id.return_value = {
                "id": "parent-9",
                "title": "Parent",
                "version": {"number": 1},
                "body": {"storage": {"value": "<p>x</p>"}},
                "space": {"key": "S"},
            }
            cli.update_page.return_value = {"id": "parent-9"}

            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="S",
                max_db_create_cells=7500,
                db_max_cells_overrides=cell_limits,
            )
            imp.import_tree(db, parent_id="parent-9", overwrite=True)

            # 2列 (Name, ColA) x max_cells=4 -> 2行で分割され、残り4行が添付される
            cli.upload_attachment.assert_called_once()
            self.assertIn("remaining_4rows.csv", cli.upload_attachment.call_args.args[1])

    def test_csv_only_mode_creates_csv_page_without_db_and_aggregates_rows(self):
        """csv_only モードではDBを作成せずCSV添付＋ダウンロードブロックページを作成し、レコードページはaggregate方式で作成・検証されること"""
        import csv
        import tempfile
        from unittest.mock import MagicMock, patch
        from src.db_triage import load_db_triage_overrides
        from src.importer import ConfluenceImporter
        from src.verifier import MigrationVerifier

        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = os.path.join(tmpdir, "db_triage.csv")
            with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=["db_id", "migration_mode", "max_db_create_cells"])
                writer.writeheader()
                writer.writerow({
                    "db_id": "22222222-2222-2222-2222-222222222222",
                    "migration_mode": "csv_only",
                    "max_db_create_cells": "",
                })
            overrides = load_db_triage_overrides(csv_path)
            self.assertEqual(overrides, {"22222222222222222222222222222222": "csv_only"})

        row1 = PageNode(
            id="row-csv-1",
            title="RowWithBody",
            node_type="database_row",
            properties={
                "Name": {"type": "title", "value": "RowWithBody"},
                "Status": {"type": "select", "value": "Open"},
            },
            blocks=[
                {
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [{"type": "text", "plain_text": "Detail body text", "text": {"content": "Detail body text"}}]
                    },
                }
            ],
        )
        db = PageNode(
            id="22222222-2222-2222-2222-222222222222",
            title="CsvOnlyDB",
            node_type="database",
            icon="📄",
            properties={
                "schema": {"Name": {"type": "title"}, "Status": {"type": "select"}},
                "_db_has_explicit_icon": True,
                "_db_description": "CSVで提供するDB",
            },
            children=[row1],
        )

        pages = {}
        seq = {"n": 100}
        upload_calls = []

        def fake_create_page(space_key, title, body, parent_id=None):
            seq["n"] += 1
            pid = f"p-{seq['n']}"
            pages[pid] = {"id": pid, "title": title, "body": body, "parent_id": parent_id, "version": 1}
            return {"id": pid, "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"}}

        def fake_update_page(page_id, space_key, title, body, current_version, parent_id=None):
            pages[page_id] = {
                "id": page_id,
                "title": title,
                "body": body,
                "parent_id": parent_id if parent_id is not None else pages[page_id]["parent_id"],
                "version": current_version + 1,
            }
            return {"id": page_id, "_links": {"webui": f"/spaces/{space_key}/pages/{page_id}"}}

        with patch("src.importer.ConfluenceClient") as mock_cli_cls:
            cli = mock_cli_cls.return_value
            cli.web_url = "https://example.atlassian.net/wiki"
            cli.base_url = "https://example.atlassian.net/wiki"
            cli.get_space_id.return_value = "sp-1"
            cli.get_page_by_title.return_value = None
            cli.get_database_by_title.return_value = None
            cli.create_page.side_effect = fake_create_page
            cli.update_page.side_effect = fake_update_page
            cli.get_page_by_id.side_effect = lambda pid, expand=None: (
                {
                    "id": pid,
                    "title": pages[pid]["title"],
                    "version": {"number": pages[pid]["version"]},
                    "ancestors": [{"id": pages[pid]["parent_id"]}],
                    "body": {"storage": {"value": pages[pid]["body"]}, "view": {"value": pages[pid]["body"]}},
                }
                if pid in pages
                else None
            )
            cli.upload_attachment.side_effect = lambda pid, fn, data, mime_type="": (
                upload_calls.append((pid, fn, data.decode("utf-8-sig"), mime_type)) or {"id": "att-csv-1"}
            )

            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="S",
                db_mode_overrides=overrides,
            )
            res_map = imp.import_tree(db, parent_id="root-1", overwrite=True)

            cli.create_database.assert_not_called()
            db_page_id = res_map[db.id]["confluence_id"]
            agg_page_id = res_map[db.id]["aggregated_detail_page_id"]
            self.assertEqual(res_map[db.id]["node_type"], "page")
            self.assertEqual(pages[db_page_id]["parent_id"], "root-1")
            self.assertEqual(pages[agg_page_id]["parent_id"], db_page_id)

            # CSV添付とダウンロードブロック
            self.assertEqual(len(upload_calls), 1)
            self.assertEqual(upload_calls[0][0], db_page_id)
            self.assertEqual(upload_calls[0][1], "CsvOnlyDB.csv")
            self.assertIn("RowWithBody", upload_calls[0][2])
            self.assertIn("Open", upload_calls[0][2])
            self.assertIn('ac:name="info"', pages[db_page_id]["body"])
            self.assertIn('ri:filename="CsvOnlyDB.csv"', pages[db_page_id]["body"])
            self.assertIn("CSVで提供するDB", pages[db_page_id]["body"])
            self.assertIn("Detail body text", pages[agg_page_id]["body"])

            # Step 3 検証もDB APIを呼ばずに PASS すること
            page_id_map = {nid: info["confluence_id"] for nid, info in res_map.items() if info.get("confluence_id")}
            verifier = MigrationVerifier(cli, db_mode_overrides=overrides)
            with patch("src.verifier.requests.get") as mock_req_get:
                v_results = verifier.verify_tree(db, page_id_map, expected_parent_id="root-1")
            mock_req_get.assert_not_called()
            self.assertEqual(len(v_results), 1)
            self.assertNotEqual(v_results[0]["status"], "FAIL")
            self.assertEqual(v_results[0]["issues"], [])

    def test_self_referential_db_does_not_recommend_individual_mode(self):
        """同一DB内の親レコード参照（自己参照カラム）では individual推奨 にならず、他DBからの参照のみ individual推奨 になること"""
        parent_row_id = "44444444-4444-4444-4444-444444440001"
        rows = [_row(parent_row_id, "ParentRow", has_body=True)]
        for i in range(2, 36):
            r = _row(f"44444444-4444-4444-4444-44444444{i:04x}", f"ChildRow-{i}", has_body=True)
            r.properties["親アイテム"] = {
                "type": "relation",
                "relations": [{"id": parent_row_id, "text": "ParentRow"}],
            }
            rows.append(r)

        self_ref_db = PageNode(
            id="bbbb0000-0000-0000-0000-000000000001",
            title="SelfRefDB",
            node_type="database",
            children=rows,
        )
        root = PageNode(id="root-self-ref", title="Root", node_type="page", children=[self_ref_db])
        triage_rows = {r["db_title"]: r for r in collect_db_triage_rows(root)}
        self.assertNotIn("individual推奨", triage_rows["SelfRefDB"]["recommendation"])
        self.assertIn("aggregated推奨", triage_rows["SelfRefDB"]["recommendation"])

    def test_auto_static_table_candidate_selection_filters_size_refs_and_rich_views(self):
        """小規模・非参照・単純テーブルDBのみが static_table 候補として自動選定されること"""
        # 1. 小規模・非参照・単純ビュー -> 候補
        db_small_plain = PageNode(
            id="aaaa0000-0000-0000-0000-000000000101",
            title="設定一覧",
            node_type="database",
            properties={
                "schema": {"名前": {"type": "title"}, "種別": {"type": "select"}},
                "views_config": [{"name": "Default", "type": "table"}],
            },
            children=[_row("r-p1", "Row 1"), _row("r-p2", "Row 2")],
        )
        # 2. 他ページに埋め込みあり -> 除外
        db_embedded = PageNode(
            id="aaaa0000-0000-0000-0000-000000000102",
            title="埋め込みDB",
            node_type="database",
            children=[_row("r-e1", "Row E1")],
        )
        # 3. リレーション参照先 -> 除外
        ref_row_id = "bbbb0000-0000-0000-0000-000000000901"
        db_rel_target = PageNode(
            id="aaaa0000-0000-0000-0000-000000000103",
            title="参照先DB",
            node_type="database",
            children=[_row(ref_row_id, "Target Row")],
        )
        caller_row = _row("r-c1", "Caller")
        caller_row.properties["関連"] = {"type": "relation", "relations": [{"id": ref_row_id, "text": "Target Row"}]}
        # 4. ボードビュー保有 -> 除外 (caller自体は関係列あっても参照されていないがboardあり)
        db_board = PageNode(
            id="aaaa0000-0000-0000-0000-000000000104",
            title="カンバンDB",
            node_type="database",
            properties={"views_config": [{"name": "ボード", "type": "board"}]},
            children=[caller_row],
        )
        # 5. 行数上限超過 (max_rows=5 で 6行) -> 除外
        db_too_many = PageNode(
            id="aaaa0000-0000-0000-0000-000000000105",
            title="行数超過DB",
            node_type="database",
            children=[_row(f"r-m-{i}", f"M-{i}") for i in range(6)],
        )
        # 6. 2箇所から埋め込みビュー参照あり -> 除外 (1件＋link_to_page の db_embedded は static_table 対象!)
        db_multi_embedded = PageNode(
            id="aaaa0000-0000-0000-0000-000000000106",
            title="複数埋込DB",
            node_type="database",
            children=[_row("r-me-1", "ME-1")],
        )
        root = PageNode(
            id="root-st",
            title="Root",
            node_type="page",
            blocks=[
                {"type": "child_database", "is_linked_database": True, "database_id": db_embedded.id},
                {"type": "link_to_page", "link_to_page": {"database_id": db_embedded.id}},
                {"type": "child_database", "is_linked_database": True, "database_id": db_multi_embedded.id},
                {"type": "child_database", "is_linked_database": True, "database_id": db_multi_embedded.id},
            ],
            children=[db_small_plain, db_embedded, db_rel_target, db_board, db_too_many, db_multi_embedded],
        )

        cand_ids = collect_static_table_candidate_ids(root, max_rows=5, max_cols=15)
        self.assertEqual(
            cand_ids,
            {"aaaa0000000000000000000000000101", "aaaa0000000000000000000000000102"},
        )

        rows = {
            r["db_title"]: r
            for r in collect_db_triage_rows(root, auto_static_table=True, static_table_max_rows=5, static_table_max_cols=15)
        }
        self.assertEqual(rows["設定一覧"]["migration_mode"], "static_table")
        self.assertIn("static_table自動選択", rows["設定一覧"]["recommendation"])
        # link_to_page を除外すると実埋込1件のため static_table 自動選択になること
        self.assertEqual(rows["埋め込みDB"]["embedded_view_count"], 2)
        self.assertEqual(rows["埋め込みDB"]["migration_mode"], "static_table")
        self.assertIn("埋込1件/static_table自動選択", rows["埋め込みDB"]["recommendation"])
        self.assertEqual(rows["複数埋込DB"]["migration_mode"], "aggregated")
        self.assertEqual(rows["参照先DB"]["migration_mode"], "aggregated")
        self.assertEqual(rows["カンバンDB"]["migration_mode"], "aggregated")
        self.assertEqual(rows["行数超過DB"]["migration_mode"], "aggregated")

    def test_static_table_single_shot_bodyless_and_body_rows_with_verifier(self):
        """
        static_table モードで:
        1) 本文なしDBは create_page 1回のみ（create_database / update_page / upload_attachment 0回）で完了し、
           Storage Format の HTML <table> と status マクロが正しく出力されること
        2) 本文ありDBは集約詳細ページへのリンク付き HTML <table> が出力され、Verifier が PASS すること
        """
        from src.verifier import MigrationVerifier

        db_bodyless = PageNode(
            id="11111111-1111-1111-1111-111111111111",
            title="ツール一覧",
            node_type="database",
            properties={
                "schema": {
                    "ツール名": {"type": "title"},
                    "状態": {"type": "select", "select": {"options": [{"name": "稼働中", "color": "green"}]}},
                    "有効": {"type": "checkbox"},
                    "URL": {"type": "url"},
                },
                "_db_description": "社内ツール管理表",
            },
            children=[
                PageNode(
                    id="row-bl-1",
                    title="Confluence",
                    node_type="database_row",
                    properties={
                        "状態": {"type": "select", "select": {"name": "稼働中", "color": "green"}, "value": "稼働中"},
                        "有効": {"type": "checkbox", "checkbox": True, "value": True},
                        "URL": {"type": "url", "url": "https://example.invalid/wiki", "value": "https://example.invalid/wiki"},
                    },
                )
            ],
        )
        db_with_body = PageNode(
            id="22222222-2222-2222-2222-222222222222",
            title="小規模議事メモ",
            node_type="database",
            properties={"schema": {"件名": {"type": "title"}, "担当": {"type": "rich_text"}}},
            children=[
                PageNode(
                    id="row-wb-1",
                    title="定例 #1",
                    node_type="database_row",
                    properties={"担当": {"type": "rich_text", "value": "担当A"}},
                    blocks=[{"id": "blk-1", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "詳細本文"}]}}],
                )
            ],
        )
        root = PageNode(id="root-static", title="Top", node_type="page", children=[db_bodyless, db_with_body])

        created_pages = {}
        updated_pages = []
        seq = [0]

        def fake_create_page(space_key, title, body, parent_id=None):
            seq[0] += 1
            pid = f"conf-p-{seq[0]}"
            created_pages[pid] = {"id": pid, "title": title, "body": body, "parent_id": parent_id}
            return {"id": pid, "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"}, "version": {"number": 1}}

        def fake_update_page(**kwargs):
            pid = kwargs["page_id"]
            updated_pages.append(pid)
            created_pages[pid]["body"] = kwargs["body"]
            return {"id": pid, "_links": {"webui": f"/spaces/TEST/pages/{pid}"}, "version": {"number": 2}}

        imp = ConfluenceImporter(
            "https://example.atlassian.net",
            "u",
            "t",
            "TEST",
            page_workers=1,
            auto_static_table=True,
            static_table_max_rows=100,
            static_table_max_cols=15,
        )
        imp.client.get_page_by_title = MagicMock(return_value=None)
        imp.client.get_database_by_title = MagicMock(return_value=None)
        imp.client.create_page = MagicMock(side_effect=fake_create_page)
        imp.client.update_page = MagicMock(side_effect=fake_update_page)
        imp.client.get_page_by_id = MagicMock(
            side_effect=lambda pid, expand=None: {
                "id": pid,
                "title": created_pages[pid]["title"],
                "space": {"key": "TEST"},
                "version": {"number": 1},
                "body": {"storage": {"value": created_pages[pid]["body"]}},
                "ancestors": ([{"id": created_pages[pid]["parent_id"]}] if created_pages[pid]["parent_id"] else []),
            }
        )
        imp.client.create_database = MagicMock()
        imp.client.upload_attachment = MagicMock()
        imp.client.get_database_views = MagicMock()

        mig_map = imp.import_tree(root, parent_id="space-root", overwrite=False)

        # ネイティブ DB / CSV 添付 / DB ビュー API は一切呼ばれないこと
        self.assertEqual(imp.client.create_database.call_count, 0)
        self.assertEqual(imp.client.upload_attachment.call_count, 0)
        self.assertEqual(imp.client.get_database_views.call_count, 0)

        # 1) 本文なしDB (ツール一覧) は create_page 1回のみで update_page 不要
        bl_cid = mig_map[db_bodyless.id]["confluence_id"]
        self.assertNotIn(bl_cid, updated_pages)
        bl_body = created_pages[bl_cid]["body"]
        assert_valid_storage_xml(self, bl_body)
        self.assertIn("<table>", bl_body)
        self.assertIn("ツール名", bl_body)
        self.assertIn('ac:name="status"', bl_body)
        self.assertIn("稼働中", bl_body)
        self.assertIn("✅", bl_body)
        self.assertIn("https://example.invalid/wiki", bl_body)

        # 2) 本文ありDB (小規模議事メモ) は詳細アンカーリンク付きの固定テーブル＋集約詳細ページを持つ
        wb_cid = mig_map[db_with_body.id]["confluence_id"]
        wb_body = created_pages[wb_cid]["body"]
        assert_valid_storage_xml(self, wb_body)
        self.assertIn("<table>", wb_body)
        self.assertIn("定例 #1", wb_body)
        self.assertIn("#row-row-wb-1", wb_body)
        # static_table は各行タイトルから直接詳細アンカーへ飛べるため一覧リストは出さない
        self.assertNotIn("レコード詳細ページ一覧", wb_body)

        # Verifier で検証しても PASS すること
        verifier = MigrationVerifier(
            imp.client,
            db_mode_overrides={
                "11111111111111111111111111111111": "static_table",
                "22222222222222222222222222222222": "static_table",
            },
        )
        page_id_map = {nid: info["confluence_id"] for nid, info in mig_map.items() if info.get("confluence_id")}
        v_results = verifier.verify_tree(root, page_id_map, "space-root")
        self.assertFalse(any(r["status"] == "FAIL" for r in v_results), f"Unexpected FAIL: {v_results}")

    def test_linked_view_to_static_table_db_falls_back_to_inline_page_link(self):
        """static_table (node_type=page) として移行したDBを別ページが linked view 参照しても DB 埋め込みではなくページリンクへフォールバックすること"""
        from src.converter import NotionToConfluenceConverter

        conv = NotionToConfluenceConverter()
        conv.migration_map = {
            "db-st-1": {
                "confluence_id": "conf-100",
                "title": "小規模マスタ",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/conf-100",
                "node_type": "page",
            }
        }
        node = PageNode(
            id="p-caller",
            title="参照元ページ",
            node_type="page",
            blocks=[
                {
                    "type": "child_database",
                    "is_linked_database": True,
                    "database_id": "db-st-1",
                    "data_sources": [{"id": "db-st-1", "name": "小規模マスタ"}],
                    "views": [{"name": "Default", "type": "table"}],
                }
            ],
        )
        html_out = conv.generate_page_content(node)
        self.assertNotIn("native-embed:database", html_out)
        self.assertIn('ac:name="include"', html_out)
        self.assertIn('ri:content-title="小規模マスタ"', html_out)
        assert_valid_storage_xml(self, html_out)

    def test_project_cli_forwards_auto_static_table_flags(self):
        import project as proj_cli
        from src.project_manager import add_group, init_project

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_st", base_dir=tmp, test_space_key="TESTSP", prod_space_key="PRODSP")
            zpath = os.path.join(tmp, "src.zip")
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            add_group(proj_dir, "g1", source_type="zip", pre_source_path=zpath)

            ran_cmds = []
            with patch.object(
                proj_cli.subprocess,
                "run",
                side_effect=lambda cmd, *a, **kw: (ran_cmds.append(list(cmd)), type("P", (), {"returncode": 0})())[1],
            ):
                rc1 = proj_cli.main([
                    "--base-dir", tmp,
                    "triage", "p_st", "g1",
                    "--auto-static-table", "--static-table-max-rows", "80", "--static-table-max-cols", "12",
                ])
                self.assertEqual(rc1, 0)
                t_cmd = ran_cmds[-1]
                self.assertIn("--auto-static-table", t_cmd)
                self.assertEqual(t_cmd[t_cmd.index("--static-table-max-rows") + 1], "80")
                self.assertEqual(t_cmd[t_cmd.index("--static-table-max-cols") + 1], "12")


class TestBulkTriageSet(unittest.TestCase):
    @staticmethod
    def _build_hierarchy_tree():
        from src.extractor import PageNode

        def _row_node(rid, title, children=None):
            return PageNode(
                id=rid,
                title=title,
                node_type="database_row",
                properties={"Status": {"type": "status", "status": {"name": "Open"}}},
                blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "body"}]}}],
                children=children or [],
            )

        def _db_node(did, title, cols=3, rows=2, children=None, prop_ref_id=None):
            schema = {f"Col{i}": {"type": "rich_text"} for i in range(cols)}
            if prop_ref_id:
                schema["Rel"] = {"type": "relation", "relation": {"database_id": prop_ref_id}}
            row_nodes = children if children is not None else [
                _row_node(f"{did[:-2]}{i + 10:02x}", f"Row{i}") for i in range(rows)
            ]
            return PageNode(
                id=did,
                title=title,
                node_type="database",
                properties={"_schema": schema},
                children=row_nodes,
            )

        db_target = _db_node("10000000000000000000000000000001", "WeeklyCheck", cols=3, rows=2)
        db_other_tpl = _db_node("10000000000000000000000000000002", "OtherTemplate", cols=3, rows=2)
        db_big_tpl = _db_node("10000000000000000000000000000003", "WeeklyCheck", cols=3, rows=12)
        db_ref_tpl = _db_node("10000000000000000000000000000004", "WeeklyCheck", cols=3, rows=1)
        db_direct_under_cases = _db_node("10000000000000000000000000000005", "WeeklyCheck", cols=3, rows=1)
        db_active = _db_node("10000000000000000000000000000006", "WeeklyCheck", cols=3, rows=2)
        db_other_parent = _db_node("10000000000000000000000000000007", "WeeklyCheck", cols=3, rows=2)

        case1_row = _row_node(
            "20000000000000000000000000000001",
            "Case1",
            children=[db_target, db_other_tpl, db_big_tpl, db_ref_tpl],
        )
        direct_subpage = PageNode(
            id="20000000000000000000000000000002",
            title="DirectPage",
            node_type="page",
            children=[db_direct_under_cases],
        )
        archive_cases_db = _db_node(
            "30000000000000000000000000000001",
            "CasesDB",
            children=[case1_row, direct_subpage],
        )
        other_db_subpage = PageNode(
            id="20000000000000000000000000000003",
            title="SubPage",
            node_type="page",
            children=[db_other_parent],
        )
        archive_other_db = _db_node(
            "30000000000000000000000000000002",
            "OtherDB",
            children=[other_db_subpage],
        )
        archive_page = PageNode(
            id="40000000000000000000000000000001",
            title="Archive",
            node_type="page",
            children=[archive_cases_db, archive_other_db],
        )

        case2_row = _row_node(
            "20000000000000000000000000000004",
            "Case2",
            children=[db_active],
        )
        active_cases_db = _db_node(
            "30000000000000000000000000000003",
            "CasesDB",
            children=[case2_row],
        )
        referrer_page = PageNode(
            id="40000000000000000000000000000003",
            title="ActiveReferrer",
            node_type="page",
            blocks=[{
                "type": "link_to_page",
                "link_to_page": {"type": "database_id", "database_id": db_ref_tpl.id},
            }],
        )
        active_page = PageNode(
            id="40000000000000000000000000000002",
            title="Active",
            node_type="page",
            children=[active_cases_db, referrer_page],
        )
        root = PageNode(
            id="50000000000000000000000000000001",
            title="WorkspaceRoot",
            node_type="page",
            children=[archive_page, active_page],
        )
        return root, {
            "target": db_target.id,
            "other_tpl": db_other_tpl.id,
            "big_tpl": db_big_tpl.id,
            "ref_tpl": db_ref_tpl.id,
            "direct_under_cases": db_direct_under_cases.id,
            "active": db_active.id,
            "other_parent": db_other_parent.id,
        }

    def test_collect_and_filter_db_location_entries(self):
        from src.db_triage import collect_db_location_index, filter_db_location_entries

        root, ids = self._build_hierarchy_tree()
        loc_index = collect_db_location_index(root)

        self.assertIn(ids["target"], loc_index)
        self.assertEqual(loc_index[ids["target"]]["ancestor_path"], "WorkspaceRoot / Archive / CasesDB / Case1")
        self.assertTrue(loc_index[ids["target"]]["under_db_row"])
        self.assertIn("30000000000000000000000000000001", loc_index[ids["target"]]["row_under_db_ids"])
        self.assertFalse(loc_index[ids["direct_under_cases"]]["under_db_row"])
        self.assertGreater(loc_index[ids["ref_tpl"]]["embedded_view_count"], 0)

        matched = filter_db_location_entries(
            loc_index,
            subtree_queries=["Archive"],
            parent_db_queries=["CasesDB"],
            under_db_row=True,
            title_exact="WeeklyCheck",
            max_rows=5,
            exclude_referenced=True,
        )
        self.assertEqual([m["db_id"] for m in matched], [ids["target"]])

        # --title-regex and --path-contains also filter accurately
        matched_re = filter_db_location_entries(
            loc_index,
            path_contains=["archive", "case1"],
            title_regex=r"^Weekly.*$",
        )
        self.assertEqual(
            {m["db_id"] for m in matched_re},
            {ids["target"], ids["big_tpl"], ids["ref_tpl"]},
        )

    def test_bulk_update_db_triage_csv_dry_run_and_apply(self):
        import csv
        from src.db_triage import (
            bulk_update_db_triage_csv,
            collect_db_location_index,
            filter_db_location_entries,
        )

        root, ids = self._build_hierarchy_tree()
        loc_index = collect_db_location_index(root)
        matched = filter_db_location_entries(
            loc_index,
            subtree_queries=["Archive"],
            parent_db_queries=["CasesDB"],
            under_db_row=True,
            title_exact="WeeklyCheck",
            max_rows=5,
            exclude_referenced=True,
        )

        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "db_triage.csv")
            fieldnames = ["db_id", "db_title", "migration_mode", "max_db_create_cells", "custom_note"]
            with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fieldnames)
                w.writeheader()
                w.writerow({
                    "db_id": ids["target"],
                    "db_title": "WeeklyCheck",
                    "migration_mode": "aggregated",
                    "max_db_create_cells": "",
                    "custom_note": "keep-me",
                })
                w.writerow({
                    "db_id": ids["active"],
                    "db_title": "WeeklyCheck",
                    "migration_mode": "aggregated",
                    "max_db_create_cells": "",
                    "custom_note": "active-untouched",
                })

            dry_res = bulk_update_db_triage_csv(
                csv_path,
                matched,
                target_mode="static_table",
                only_current_modes={"aggregated"},
                max_db_create_cells=120,
                apply=False,
            )
            self.assertTrue(dry_res["dry_run"])
            self.assertEqual(dry_res["updated_count"], 1)
            with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                rows_before = {r["db_id"]: r for r in csv.DictReader(f)}
            self.assertEqual(rows_before[ids["target"]]["migration_mode"], "aggregated")

            apply_res = bulk_update_db_triage_csv(
                csv_path,
                matched,
                target_mode="static_table",
                only_current_modes={"aggregated"},
                max_db_create_cells=120,
                apply=True,
            )
            self.assertFalse(apply_res["dry_run"])
            self.assertEqual(apply_res["updated_count"], 1)
            with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                self.assertEqual(list(reader.fieldnames or []), fieldnames)
                rows_after = {r["db_id"]: r for r in reader}
            self.assertEqual(rows_after[ids["target"]]["migration_mode"], "static_table")
            self.assertEqual(rows_after[ids["target"]]["max_db_create_cells"], "120")
            self.assertEqual(rows_after[ids["target"]]["custom_note"], "keep-me")
            self.assertEqual(rows_after[ids["active"]]["migration_mode"], "aggregated")

            # Respects only_current_modes on subsequent runs
            skipped_res = bulk_update_db_triage_csv(
                csv_path,
                matched,
                target_mode="csv_only",
                only_current_modes={"aggregated"},
                apply=True,
            )
            self.assertEqual(skipped_res["updated_count"], 0)
            self.assertEqual(skipped_res["skipped_current_mode_count"], 1)

    def test_project_cli_triage_set_and_standalone_script(self):
        import csv
        import zipfile
        import project as proj_cli
        from scripts import triage_set as triage_set_cli
        from src.project_manager import add_group, init_project
        from src.step1_cache import default_step1_cache_path, save_step1_cache

        root, ids = self._build_hierarchy_tree()
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project(
                "p_bulk",
                base_dir=tmp,
                test_space_key="TEST",
                prod_space_key="PROD",
            )
            group = add_group(proj_dir, "g1", group_name="Group1")
            zip_path = os.path.join(proj_dir, group["pre_source_path"], "export.zip")
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("WorkspaceRoot/Archive.html", "<html><body>Archive</body></html>")
            cache_path = default_step1_cache_path([zip_path], enriched=False)
            self.assertTrue(save_step1_cache(cache_path, [zip_path], root))

            csv_path = os.path.join(proj_dir, group["db_triage_csv"])
            os.makedirs(os.path.dirname(csv_path), exist_ok=True)
            with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["db_id", "db_title", "migration_mode"])
                w.writeheader()
                w.writerow({"db_id": ids["target"], "db_title": "WeeklyCheck", "migration_mode": "aggregated"})
                w.writerow({"db_id": ids["active"], "db_title": "WeeklyCheck", "migration_mode": "aggregated"})

            # 1) project.py triage-set dry-run -> does not modify CSV
            rc_dry = proj_cli.main([
                "--base-dir", tmp,
                "triage-set", "p_bulk", "g1",
                "--subtree", "Archive",
                "--parent-db", "CasesDB",
                "--under-db-row",
                "--title-exact", "WeeklyCheck",
                "--max-rows", "5",
                "--exclude-referenced",
                "--mode", "static_table",
            ])
            self.assertEqual(rc_dry, 0)
            with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                rows_dry = {r["db_id"]: r for r in csv.DictReader(f)}
            self.assertEqual(rows_dry[ids["target"]]["migration_mode"], "aggregated")

            # 2) project.py triage-set --apply -> updates target only
            rc_apply = proj_cli.main([
                "--base-dir", tmp,
                "triage-set", "p_bulk", "g1",
                "--subtree", "Archive",
                "--parent-db", "CasesDB",
                "--under-db-row",
                "--title-exact", "WeeklyCheck",
                "--max-rows", "5",
                "--exclude-referenced",
                "--mode", "static_table",
                "--apply",
            ])
            self.assertEqual(rc_apply, 0)
            with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                rows_applied = {r["db_id"]: r for r in csv.DictReader(f)}
            self.assertEqual(rows_applied[ids["target"]]["migration_mode"], "static_table")
            self.assertEqual(rows_applied[ids["active"]]["migration_mode"], "aggregated")

            # 3) scripts/triage_set.py standalone smoke test
            rc_script = triage_set_cli.main([
                "--zip", zip_path,
                "--step1-cache", cache_path,
                "--db-triage", csv_path,
                "--subtree", "Active",
                "--parent-db", "CasesDB",
                "--under-db-row",
                "--title-exact", "WeeklyCheck",
                "--mode", "static_table",
                "--apply",
            ])
            self.assertEqual(rc_script, 0)
            with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                rows_script = {r["db_id"]: r for r in csv.DictReader(f)}
            self.assertEqual(rows_script[ids["active"]]["migration_mode"], "static_table")

    def test_bodyless_db_with_row_link_excluded_from_static_table_and_uses_entry_id_link(self):
        from src.db_triage import collect_static_table_candidate_ids, collect_db_triage_rows
        from src.extractor import PageNode
        from src.importer import ConfluenceImporter

        linked_row_id = "aaaa1111-2222-3333-4444-555555555555"
        linked_row_norm = "aaaa1111222233334444555555555555"
        db_linked = PageNode(
            id="db-linked-1",
            title="Master Codes",
            node_type="database",
            properties={"schema": {"Name": {"type": "title"}, "Code": {"type": "rich_text"}}},
            children=[
                PageNode(
                    id=linked_row_id,
                    title="CODE-A",
                    node_type="database_row",
                    properties={"Code": {"type": "rich_text", "value": "A01"}},
                    blocks=[],
                )
            ],
        )
        db_unlinked = PageNode(
            id="db-unlinked-1",
            title="Plain Small DB",
            node_type="database",
            properties={"schema": {"Name": {"type": "title"}, "Memo": {"type": "rich_text"}}},
            children=[
                PageNode(
                    id="bbbb1111-2222-3333-4444-555555555555",
                    title="Row B",
                    node_type="database_row",
                    properties={"Memo": {"type": "rich_text", "value": "m"}},
                    blocks=[],
                )
            ],
        )
        linker_page = PageNode(
            id="p-linker",
            title="Spec Page",
            node_type="page",
            blocks=[
                {
                    "id": "b1",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [
                            {
                                "type": "mention",
                                "plain_text": "@CODE-A",
                                "mention": {"type": "page", "page": {"id": linked_row_norm}},
                            }
                        ]
                    },
                }
            ],
        )
        root = PageNode(id="root-a", title="Root", node_type="page", children=[db_linked, db_unlinked, linker_page])

        cands = collect_static_table_candidate_ids(root)
        self.assertNotIn("dblinked1", cands)
        self.assertIn("dbunlinked1", cands)

        t_rows = {r["db_id"]: r for r in collect_db_triage_rows(root, auto_static_table=True)}
        self.assertEqual(t_rows["dblinked1"]["migration_mode"], "aggregated")
        self.assertIn("行への直接リンクあり", t_rows["dblinked1"]["recommendation"])
        self.assertEqual(t_rows["dbunlinked1"]["migration_mode"], "static_table")

        # _register_skipped_db_rows uses ?entryId= when native DB URL and entry_id are present
        imp = ConfluenceImporter(
            url="https://example.atlassian.net/wiki", username="u", token="t", space_key="SP"
        )
        db_linked.children[0].entry_id = "entry-999"
        imp._register_skipped_db_rows(db_linked, "https://example.atlassian.net/wiki/spaces/SP/database/12345")
        self.assertEqual(
            imp.converter.skipped_db_rows[linked_row_norm]["url"],
            "https://example.atlassian.net/wiki/spaces/SP/database/12345?entryId=entry-999",
        )

    def test_export_db_triage_csv_preserves_manual_max_cells_and_consolidate_target(self):
        import csv
        import tempfile
        from src.db_triage import export_db_triage_csv

        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "g1_db_triage.csv")
            with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(
                    f,
                    fieldnames=[
                        "db_id", "db_title", "total_rows", "col_count", "body_rows",
                        "body_ratio_pct", "total_body_blocks", "embedded_view_count",
                        "migration_mode", "consolidate_target", "max_db_create_cells", "recommendation",
                    ],
                )
                w.writeheader()
                w.writerow({
                    "db_id": "aaaa1111-2222-3333-4444-555555555555",
                    "db_title": "BigDB",
                    "total_rows": "500",
                    "col_count": "15",
                    "body_rows": "10",
                    "body_ratio_pct": "2.0",
                    "total_body_blocks": "50",
                    "embedded_view_count": "1",
                    "migration_mode": "aggregated",
                    "consolidate_target": "bbbb1111222233334444555555555555",
                    "max_db_create_cells": "3000",
                    "recommendation": "old",
                })

            new_rows = [
                {
                    "db_id": "aaaa1111222233334444555555555555",
                    "db_title": "BigDB",
                    "total_rows": 500,
                    "col_count": 15,
                    "body_rows": 10,
                    "body_ratio_pct": 2.0,
                    "total_body_blocks": 50,
                    "embedded_view_count": 1,
                    "migration_mode": "static_table",
                    "consolidate_target": "",
                    "max_db_create_cells": "",
                    "recommendation": "new",
                }
            ]
            export_db_triage_csv(new_rows, csv_path)
            with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                out = list(csv.DictReader(f))
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0]["migration_mode"], "static_table")
            self.assertEqual(out[0]["max_db_create_cells"], "3000")
            self.assertEqual(out[0]["consolidate_target"], "bbbb1111222233334444555555555555")


if __name__ == "__main__":
    unittest.main()
