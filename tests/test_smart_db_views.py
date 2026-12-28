"""
tests/test_smart_db_views.py
オンデマンド参照（カテゴリ別ページ等）＋スマート厳選によるデータベースビュー自動生成削減の検証テスト。
"""

import unittest
from unittest.mock import MagicMock, patch

from src.extractor import PageNode
from src.importer import ConfluenceImporter
from src.converter import NotionToConfluenceConverter


class TestSmartDbViews(unittest.TestCase):
    def _create_importer(self) -> ConfluenceImporter:
        importer = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="test_user",
            token="test_token",
            space_key="TEST",
            page_workers=1,
        )
        importer.client = MagicMock()
        importer.client.base_url = "https://example.atlassian.net/wiki"
        importer.client.auth = ("test_user", "test_token")
        importer.client.get_page_by_title.return_value = None
        importer.client.get_database_views.return_value = [
            {"id": "v-all", "name": "すべてのデータ", "type": "table"}
        ]
        importer.client.get_database_entries.return_value = []
        return importer

    @patch("src.importer.requests")
    def test_unreferenced_db_skips_gallery_and_high_cardinality_columns(self, mock_requests):
        """未参照のDBで一般列（担当者名など）やギャラリービューが自動生成されず、代表ステータス列(2〜7値)のみ厳選されること"""
        mock_get_resp = MagicMock()
        mock_get_resp.ok = True
        mock_get_resp.json.return_value = {"version": {"number": 1}}
        mock_requests.get.return_value = mock_get_resp

        importer = self._create_importer()
        importer.client.create_page.side_effect = lambda **kw: {"id": f"p-{kw['title']}", "_links": {"webui": f"/pages/p-{kw['title']}"}}
        importer.client.create_database.return_value = {"id": "db-1", "_links": {"webui": "/spaces/TEST/database/db-1"}}

        # 10個の異なる「メモ」値を持つが、ステータスは3種類のDB
        rows = []
        statuses = ["未着手", "進行中", "完了"]
        for i in range(10):
            rows.append(
                PageNode(
                    id=f"row-{i}",
                    title=f"Item {i}",
                    node_type="database_row",
                    properties={
                        "メモ": {"type": "select", "value": f"Note_{i}"},
                        "ステータス": {"type": "select", "value": statuses[i % 3]},
                    },
                )
            )
        db_node = PageNode(id="db-node-1", title="Tasks DB", node_type="database", children=rows)
        root = PageNode(id="root-1", title="Root", node_type="page", children=[db_node])

        importer._db_view_requirements = importer._analyze_database_view_requirements(root)
        importer._import_node_recursive(db_node, parent_id="root-conf", overwrite=False)

        # ギャラリーは未参照のため作成されないこと
        importer.client.create_database_view.assert_not_called()

        # setup_grouped_database_views は「ステータス」の3値のみ呼ばれ、「メモ」の10値は呼ばれないこと
        importer.client.setup_grouped_database_views.assert_called_once_with(
            "db-1", "ステータス", ["完了", "未着手", "進行中"]
        )

        # ボードビューは「ステータス別ボード」の1回のみ PUT されること（「メモ別ボード」は作られない）
        put_calls = mock_requests.put.call_args_list
        self.assertEqual(len(put_calls), 1)
        put_csv = put_calls[0].kwargs["json"]["body"]["value"]
        self.assertIn("add_view,ステータス別ボード,board,ステータス", put_csv)

    @patch("src.importer.requests")
    def test_unreferenced_db_without_status_creates_no_extra_views(self, mock_requests):
        """ステータス列がなく他ページからも参照されていないDBでは、追加のボード・ギャラリー・フィルタービューが一切生成されないこと"""
        importer = self._create_importer()
        importer.client.create_page.side_effect = lambda **kw: {"id": f"p-{kw['title']}", "_links": {"webui": f"/pages/p-{kw['title']}"}}
        importer.client.create_database.return_value = {"id": "db-2", "_links": {"webui": "/spaces/TEST/database/db-2"}}

        rows = [
            PageNode(
                id=f"row-{i}",
                title=f"Item {i}",
                node_type="database_row",
                properties={"タグ": {"type": "select", "value": f"Tag_{i}"}},
            )
            for i in range(6)
        ]
        db_node = PageNode(id="db-node-2", title="Plain DB", node_type="database", children=rows)
        root = PageNode(id="root-2", title="Root", node_type="page", children=[db_node])

        importer._db_view_requirements = importer._analyze_database_view_requirements(root)
        importer._import_node_recursive(db_node, parent_id="root-conf", overwrite=False)

        importer.client.create_database_view.assert_not_called()
        importer.client.setup_grouped_database_views.assert_not_called()
        mock_requests.put.assert_not_called()

    @patch("src.importer.requests")
    def test_referenced_category_pages_create_only_referenced_views_without_limit(self, mock_requests):
        """別ページ（カテゴリ別ページ等）から参照されているカテゴリ値だけが件数制限なしでピンポイント作成され、埋め込み時に自動解決されること"""
        importer = self._create_importer()
        importer.client.create_page.side_effect = lambda **kw: {"id": f"p-{kw['title']}", "_links": {"webui": f"/pages/p-{kw['title']}"}}
        importer.client.create_database.return_value = {"id": "db-cat", "_links": {"webui": "/spaces/TEST/database/db-cat"}}

        # カテゴリ列に10種類のユニーク値があるDB
        categories = ["開発", "デザイン", "営業", "人事", "総務", "法務", "経理", "CS", "広報", "情シス"]
        rows = [
            PageNode(
                id=f"row-{i}",
                title=f"Doc {i}",
                node_type="database_row",
                properties={"カテゴリ": {"type": "select", "value": cat}},
            )
            for i, cat in enumerate(categories)
        ]
        db_node = PageNode(id="db-node-cat", title="Docs DB", node_type="database", children=rows)

        # 別ページ1: 「開発カテゴリページ」から DB を参照
        ref_page_dev = PageNode(
            id="page-dev",
            title="開発カテゴリページ",
            node_type="page",
            blocks=[{"id": "b1", "type": "link_to_page", "link_to_page": {"database_id": "db-node-cat"}}],
        )
        # 別ページ2: 「デザイン一覧」からギャラリー付きで参照、見出し「営業」でリンク
        ref_page_design = PageNode(
            id="page-design",
            title="デザイン一覧",
            node_type="page",
            blocks=[
                {
                    "id": "b2",
                    "type": "child_database",
                    "is_linked_database": True,
                    "database_id": "db-node-cat",
                    "views": [{"name": "ギャラリー表示", "type": "gallery"}],
                }
            ],
        )

        root = PageNode(id="root-cat", title="Root", node_type="page", children=[db_node, ref_page_dev, ref_page_design])

        importer._db_view_requirements = importer._analyze_database_view_requirements(root)
        importer._import_node_recursive(db_node, parent_id="root-conf", overwrite=False)

        # ギャラリービューがオンデマンドで作成されること
        importer.client.create_database_view.assert_called_once_with("db-cat", view_name="ギャラリービュー", layout="gallery")

        # カテゴリ列は10種類あるが、他ページから参照されている「デザイン」「開発」の2つのみ作成されること
        importer.client.setup_grouped_database_views.assert_called_once_with(
            "db-cat", "カテゴリ", ["デザイン", "開発"]
        )

        # Converter がページタイトル「開発カテゴリページ」の文脈からカテゴリビューの savedViewId を正しく解決できること
        conv = NotionToConfluenceConverter()
        conv.migration_map = {
            "db-node-cat": {
                "node_type": "database",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/database/db-cat",
                "views": {
                    "すべてのデータ": "v-all",
                    "カテゴリ: 開発": "v-cat-dev",
                    "カテゴリ: デザイン": "v-cat-design",
                },
                "views_info": [],
            }
        }
        html_out = conv.generate_page_content(ref_page_dev)
        self.assertIn("savedViewId=v-cat-dev", html_out)

    @patch("src.importer.requests")
    def test_multi_select_field_uses_contains_operator_for_grouped_views(self, mock_requests):
        """マルチセレクト列のフィルタービュー作成では operator='contains'（「含む」）が使用されること"""
        importer = self._create_importer()
        importer.client.create_page.side_effect = lambda **kw: {"id": f"p-{kw['title']}", "_links": {"webui": f"/pages/p-{kw['title']}"}}
        importer.client.create_database.return_value = {"id": "db-ms", "_links": {"webui": "/spaces/TEST/database/db-ms"}}

        rows = [
            PageNode(
                id="row-1",
                title="Doc 1",
                node_type="database_row",
                properties={"タグ": {"type": "multi_select", "value": ["Python", "API"]}},
            ),
            PageNode(
                id="row-2",
                title="Doc 2",
                node_type="database_row",
                properties={"タグ": {"type": "multi_select", "value": ["API"]}},
            ),
        ]
        db_node = PageNode(id="db-node-ms", title="Multi DB", node_type="database", children=rows)
        ref_page = PageNode(
            id="page-ms",
            title="Pythonタグ一覧",
            node_type="page",
            blocks=[{"id": "b1", "type": "link_to_page", "link_to_page": {"database_id": "db-node-ms"}}],
        )
        root = PageNode(id="root-ms", title="Root", node_type="page", children=[db_node, ref_page])

        importer._db_view_requirements = importer._analyze_database_view_requirements(root)
        importer._import_node_recursive(db_node, parent_id="root-conf", overwrite=False)

        importer.client.setup_grouped_database_views.assert_called_once_with(
            "db-ms", "タグ", ["Python"], operator="contains"
        )

    @patch("src.importer.requests")
    def test_api_views_config_creates_views_with_quick_filters(self, mock_requests):
        """--enrich-via-api で取得した views_config（quick_filters 含む）が create_database_view で反映されること"""
        importer = self._create_importer()
        importer.client.create_database.return_value = {"id": "db-api", "_links": {"webui": "/spaces/TEST/database/db-api"}}
        importer.client.create_database_view.return_value = {"id": "v-new", "name": "AAAビュー"}

        db_node = PageNode(
            id="db-node-api",
            title="同じ名前",
            node_type="database",
            properties={
                "schema": {
                    "名前": {"id": "title", "type": "title"},
                    "項番": {"id": "CN>o", "type": "number"},
                    "選択": {"id": "|jHk", "type": "select"},
                    "タグ": {"id": "tag1", "type": "multi_select"},
                },
                "views_config": [
                    {
                        "id": "v-default",
                        "name": "Untitled",
                        "type": "table",
                        "filter": None,
                        "quick_filters": None,
                        "sorts": None,
                        "configuration": {"type": "table", "properties": []},
                    },
                    {
                        "id": "v-nomatch",
                        "name": "マッチしないView",
                        "type": "table",
                        "filter": None,
                        "quick_filters": {"CN>o": {"number": {"equals": 1000}}},
                        "sorts": None,
                        "configuration": {"type": "table", "properties": []},
                    },
                    {
                        "id": "v-aaa",
                        "name": "AAAビュー",
                        "type": "table",
                        "filter": None,
                        "quick_filters": {
                            "|jHk": {"select": {"equals": "AAA"}},
                            "tag1": {"multi_select": {"equals": "Python"}},
                        },
                        "sorts": None,
                        "configuration": {"type": "table", "properties": []},
                    },
                ],
            },
            children=[
                PageNode(
                    id="r1",
                    title="Row 1",
                    node_type="database_row",
                    properties={
                        "項番": {"type": "number", "value": "1"},
                        "選択": {"type": "select", "value": "AAA"},
                        "タグ": {"type": "multi_select", "value": ["Python"]},
                    },
                )
            ],
        )

        importer._import_node_recursive(db_node, parent_id="root-conf", overwrite=False)

        # 2ビューは 1 回のバッチ PUT にまとめて作成されること
        calls = importer.client.create_database_view.call_args_list
        if calls:
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0].kwargs["view_name"], "マッチしないView")
            self.assertEqual(calls[0].kwargs["filters"], [{"field": "項番", "operator": "=", "value": "1000"}])
            self.assertEqual(calls[1].kwargs["view_name"], "AAAビュー")
            self.assertEqual(
                calls[1].kwargs["filters"],
                [
                    {"field": "選択", "operator": "=", "value": "AAA"},
                    {"field": "タグ", "operator": "contains", "value": "Python"},
                ],
            )
        else:
            put_calls = [
                c.kwargs.get("json", {}).get("body", {}).get("value", "")
                for c in mock_requests.put.call_args_list
            ]
            self.assertEqual(len(put_calls), 1)
            batched_csv = put_calls[0]
            self.assertIn("add_view,マッチしないView,table", batched_csv)
            self.assertIn("['項番' = '1000']", batched_csv)
            self.assertIn("add_view,AAAビュー,table", batched_csv)
            self.assertIn("['選択' = 'AAA']", batched_csv)
            self.assertIn("['タグ' contains 'Python']", batched_csv)

    @patch("src.api_enricher.requests")
    def test_api_enricher_preserves_view_column_order_and_quick_filters(self, mock_req):
        """NotionApiEnricher がビューの properties 順に schema を整列し、quick_filters も保持すること"""
        from src.api_enricher import NotionApiEnricher

        def fake_get(url, headers=None, timeout=15):
            r = MagicMock()
            r.status_code = 200
            r.ok = True
            if "/v1/databases/" in url:
                r.json.return_value = {
                    "properties": {
                        "作成日時": {"id": "@VEm", "type": "created_time"},
                        "項番": {"id": "CN>o", "type": "number"},
                        "名前": {"id": "title", "type": "title"},
                    }
                }
            elif "/v1/views?" in url:
                r.json.return_value = {"results": [{"id": "v1"}]}
            elif "/v1/views/v1" in url:
                r.json.return_value = {
                    "id": "v1",
                    "name": "マッチしないView",
                    "type": "table",
                    "filter": None,
                    "quick_filters": {"CN>o": {"number": {"equals": 1000}}},
                    "sorts": None,
                    "configuration": {
                        "properties": [
                            {"property_id": "CN>o", "property_name": "項番"},
                            {"property_id": "title", "property_name": "名前"},
                            {"property_id": "@VEm", "property_name": "作成日時"},
                        ]
                    },
                }
            return r

        mock_req.get.side_effect = fake_get
        mock_req.post.return_value = MagicMock(status_code=200, ok=True, json=lambda: {"results": [], "has_more": False})

        enricher = NotionApiEnricher("secret_test")
        db_node = PageNode(id="4157be77-284d-8021-b09e-f9e9a1a7475d", title="同じ名前", node_type="database")
        summary = {"databases_enriched": 0, "properties_mapped": 0, "views_enriched": 0, "errors": []}
        enricher._enrich_database(db_node, summary)

        self.assertEqual(list(db_node.properties["schema"].keys()), ["項番", "名前", "作成日時"])
        self.assertEqual(db_node.properties["views_config"][0]["quick_filters"], {"CN>o": {"number": {"equals": 1000}}})

    def test_api_views_list_type_falls_back_to_table_and_records_warning_on_failure(self):
        """Notion の 'list' ビューは 'table' へフォールバックし、作成失敗時は telemetry に警告が記録されること"""
        from src.telemetry import SanitizedTelemetry

        importer = self._create_importer()
        tel = SanitizedTelemetry()
        importer.telemetry = tel

        db_node = PageNode(
            id="db-list",
            title="リストDB",
            node_type="database",
            properties={"schema": {"名前": {"id": "title", "type": "title"}}},
        )

        # 1. list -> table フォールバック
        importer.client.create_database_view.return_value = {"id": "v-list", "name": "リスト表示"}
        importer._apply_api_views_config(
            confluence_page_id="conf-db-list",
            node=db_node,
            views_config=[{"id": "v1", "name": "リスト表示", "type": "list", "configuration": {}}],
            existing_views=[],
            single_props=[],
            multi_props=[],
        )
        importer.client.create_database_view.assert_called_once_with(
            "conf-db-list",
            view_name="リスト表示",
            layout="table",
            filters=None,
            sorts=None,
            hidden_fields=None,
            return_pending_on_put_ok=True,
        )
        self.assertEqual(tel.total_warnings_count, 0)

        # 2. 作成失敗時は telemetry に警告を記録
        importer.client.create_database_view.reset_mock()
        importer.client.create_database_view.return_value = None
        importer._apply_api_views_config(
            confluence_page_id="conf-db-list",
            node=db_node,
            views_config=[{"id": "v2", "name": "失敗ビュー", "type": "list", "configuration": {}}],
            existing_views=[],
            single_props=[],
            multi_props=[],
        )
        self.assertEqual(tel.total_warnings_count, 1)
        self.assertIn("失敗ビュー", tel.warnings[0])

    def test_api_views_does_not_duplicate_when_created_pending_and_extracts_all_4_filters(self):
        """反映遅れでcreate_database_viewがNoneでも再確認で見つかれば重複作成せず、4条件フィルタをすべて抽出すること"""
        importer = self._create_importer()
        db_node = PageNode(
            id="db-4f",
            title="4フィルタDB",
            node_type="database",
            properties={
                "schema": {
                    "名前": {"id": "title", "type": "title"},
                    "状態": {"id": "p_st", "type": "select"},
                    "タグ": {"id": "p_tg", "type": "multi_select"},
                    "期日": {"id": "p_dt", "type": "date"},
                    "数値": {"id": "p_num", "type": "number"},
                }
            },
        )
        view_cfg = {
            "id": "v-4f",
            "name": "複合4条件",
            "type": "table",
            "filter": {
                "and": [
                    {"property": "p_st", "select": {"equals": "進行中"}},
                    {"property": "p_tg", "multi_select": {"contains": "重要"}},
                    {"property": "p_dt", "date": {"on_or_before": "2026-12-31"}},
                ]
            },
            "quick_filters": {"p_num": {"number": {"greater_than": 5}}},
            "configuration": {},
        }
        importer.client.create_database_view.return_value = None
        importer.client.get_database_views.return_value = [{"id": "v-created", "name": "複合4条件", "type": "table"}]

        importer._apply_api_views_config(
            confluence_page_id="conf-db-4f",
            node=db_node,
            views_config=[view_cfg],
            existing_views=[],
            single_props=["状態"],
            multi_props=["タグ"],
        )

        # 1回のみ呼ばれ、フォールバックの2回目は呼ばれないこと
        self.assertEqual(importer.client.create_database_view.call_count, 1)
        sent_filters = importer.client.create_database_view.call_args.kwargs["filters"]
        self.assertEqual(
            sent_filters,
            [
                {"field": "状態", "operator": "=", "value": "進行中"},
                {"field": "タグ", "operator": "contains", "value": "重要"},
                {"field": "期日", "operator": "<=", "value": "2026-12-31"},
                {"field": "数値", "operator": ">", "value": "5"},
            ],
        )

    @patch("src.api_enricher.requests")
    def test_api_enricher_dumps_properties_and_views_to_json(self, mock_req):
        """enrich_tree(dump_path=...) でプロパティ・カラム順・View定義詳細がJSON出力されること"""
        import json
        import os
        import tempfile
        from src.api_enricher import NotionApiEnricher

        def fake_get(url, headers=None, timeout=15):
            r = MagicMock()
            r.status_code = 200
            r.ok = True
            if "/v1/users" in url:
                r.json.return_value = {"results": [], "has_more": False}
            elif "/v1/databases/" in url:
                r.json.return_value = {
                    "properties": {
                        "名前": {"id": "title", "type": "title"},
                        "選択": {"id": "|jHk", "type": "select"},
                    }
                }
            elif "/v1/views?" in url:
                r.json.return_value = {"results": [{"id": "v1"}]}
            elif "/v1/views/v1" in url:
                r.json.return_value = {
                    "id": "v1",
                    "name": "AAAビュー",
                    "type": "table",
                    "filter": None,
                    "quick_filters": {"|jHk": {"select": {"equals": "AAA"}}},
                    "sorts": None,
                    "configuration": {
                        "properties": [
                            {"property_id": "|jHk", "property_name": "選択"},
                            {"property_id": "title", "property_name": "名前"},
                        ]
                    },
                }
            return r

        mock_req.get.side_effect = fake_get
        mock_req.post.return_value = MagicMock(status_code=200, ok=True, json=lambda: {"results": [], "has_more": False})

        enricher = NotionApiEnricher("secret_test")
        db_node = PageNode(id="4157be77-284d-8021-b09e-f9e9a1a7475d", title="ダンプDB", node_type="database")
        root = PageNode(id="root-dump", title="Root", node_type="page", children=[db_node])

        with tempfile.TemporaryDirectory() as tmpdir:
            dump_file = os.path.join(tmpdir, "sub", "dump.json")
            enricher.enrich_tree(root, dump_path=dump_file)
            self.assertTrue(os.path.exists(dump_file))
            with open(dump_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(len(data["databases"]), 1)
            db_entry = data["databases"][0]
            self.assertEqual(db_entry["title"], "ダンプDB")
            self.assertEqual(db_entry["column_order"], ["選択", "名前"])
            self.assertIn("選択", db_entry["properties"])
            self.assertEqual(db_entry["views"][0]["name"], "AAAビュー")
            self.assertEqual(db_entry["views"][0]["quick_filters"], {"|jHk": {"select": {"equals": "AAA"}}})

    @patch("src.api_enricher.requests")
    def test_api_enricher_fetches_linked_view_configs_from_page_blocks_and_converter_uses_view_name(self, mock_req):
        """ページ埋め込みの Linked View ブロックIDからも Views API を取得し、埋め込み先ビュー名・savedViewId に反映されること"""
        import json
        import os
        import tempfile
        from src.api_enricher import NotionApiEnricher

        db_id = "4157be77-284d-8021-b09e-f9e9a1a7475d"
        linked_block_id = "41d7be77-284d-804c-bf7d-e626bec1d556"

        def fake_get(url, headers=None, timeout=15):
            r = MagicMock()
            r.status_code = 200
            r.ok = True
            if "/v1/users" in url:
                r.json.return_value = {"results": [], "has_more": False}
            elif f"/v1/databases/{db_id}" in url:
                r.json.return_value = {"properties": {"名前": {"id": "title", "type": "title"}}}
            elif f"/v1/views?database_id={db_id}" in url:
                r.json.return_value = {"results": [{"id": "v-orig"}]}
            elif "/v1/views/v-orig" in url:
                r.json.return_value = {"id": "v-orig", "name": "Untitled", "type": "table", "configuration": {}}
            elif f"/v1/views?database_id={linked_block_id}" in url:
                r.json.return_value = {"results": [{"id": "v-linked-1"}]}
            elif "/v1/views/v-linked-1" in url:
                r.json.return_value = {
                    "id": "v-linked-1",
                    "name": "埋め込み固有View",
                    "type": "table",
                    "data_source_id": "ds-1",
                    "filter": None,
                    "quick_filters": {"title": {"title": {"equals": "abc"}}},
                    "sorts": None,
                    "configuration": {},
                }
            return r

        mock_req.get.side_effect = fake_get
        mock_req.post.return_value = MagicMock(status_code=200, ok=True, json=lambda: {"results": [], "has_more": False})

        db_node = PageNode(id=db_id, title="元DB", node_type="database")
        page_node = PageNode(
            id="page-1",
            title="埋め込み先ページ",
            node_type="page",
            blocks=[
                {
                    "id": linked_block_id,
                    "type": "child_database",
                    "is_linked_database": True,
                    "database_id": db_id,
                    "data_sources": [{"name": "元DB", "id": db_id}],
                    "views": [{"name": "元DB", "type": "table"}],
                }
            ],
        )
        root = PageNode(id="root-lv", title="Root", node_type="page", children=[db_node, page_node])

        with tempfile.TemporaryDirectory() as tmpdir:
            dump_file = os.path.join(tmpdir, "dump.json")
            NotionApiEnricher("secret_test").enrich_tree(root, dump_path=dump_file)
            with open(dump_file, "r", encoding="utf-8") as f:
                dump_data = json.load(f)
            self.assertEqual(len(dump_data["linked_database_views"]), 1)
            self.assertEqual(dump_data["linked_database_views"][0]["block_id"], linked_block_id)

        # 元DBの views_config に「埋め込み固有View」がマージされ、ブロックの views も更新されていること
        merged_names = [v["name"] for v in db_node.properties["views_config"]]
        self.assertIn("埋め込み固有View", merged_names)
        self.assertEqual(page_node.blocks[0]["views"][0]["name"], "埋め込み固有View")

        # Converter が「すべてのデータ」よりも一致ビュー名「埋め込み固有View」の savedViewId を優先すること
        conv = NotionToConfluenceConverter()
        conv.migration_map = {
            db_id: {
                "node_type": "database",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/database/999",
                "views": {"すべてのデータ": "vid-all", "埋め込み固有View": "vid-linked"},
                "views_info": [],
            }
        }
        out_html = conv.generate_page_content(page_node)
        self.assertIn("savedViewId=vid-linked", out_html)

    def test_visible_false_columns_are_applied_to_default_and_custom_views(self):
        """views_config 内の visible=false カラムが generate_database_csv の hidden_fields および create_database_view に反映されること"""
        db_node = PageNode(
            id="db-vis",
            title="表示制御DB",
            node_type="database",
            properties={
                "schema": {
                    "名前": {"id": "title", "type": "title"},
                    "公開列": {"id": "p1", "type": "rich_text"},
                    "非表示列": {"id": "p2", "type": "rich_text"},
                },
                "views_config": [
                    {
                        "id": "v-def",
                        "name": "Untitled",
                        "type": "table",
                        "configuration": {
                            "properties": [
                                {"property_id": "title", "property_name": "名前", "visible": True},
                                {"property_id": "p1", "property_name": "公開列", "visible": True},
                                {"property_id": "p2", "property_name": "非表示列", "visible": False},
                            ]
                        },
                    },
                    {
                        "id": "v-sub",
                        "name": "サブビュー",
                        "type": "table",
                        "configuration": {
                            "properties": [
                                {"property_id": "title", "property_name": "名前", "visible": True},
                                {"property_id": "p1", "property_name": "公開列", "visible": False},
                                {"property_id": "p2", "property_name": "非表示列", "visible": False},
                            ]
                        },
                    },
                ],
            },
            children=[
                PageNode(
                    id="r1",
                    title="Row1",
                    node_type="database_row",
                    properties={
                        "名前": {"type": "title", "value": "Row1"},
                        "公開列": {"type": "rich_text", "value": "a"},
                        "非表示列": {"type": "rich_text", "value": "b"},
                    },
                )
            ],
        )
        csv_body = NotionToConfluenceConverter().generate_database_csv(db_node, page_link_map={})
        self.assertIn('すべてのデータ,table,"","","非表示列"', csv_body)

        importer = self._create_importer()
        importer.client.create_database_view.return_value = {"id": "v-sub-conf", "name": "サブビュー"}
        importer._apply_api_views_config(
            confluence_page_id="conf-db-vis",
            node=db_node,
            views_config=db_node.properties["views_config"],
            existing_views=[],
            single_props=[],
            multi_props=[],
        )
        importer.client.create_database_view.assert_called_once_with(
            "conf-db-vis",
            view_name="サブビュー",
            layout="table",
            filters=None,
            sorts=None,
            hidden_fields=["公開列", "非表示列"],
            return_pending_on_put_ok=True,
        )

    @patch("src.api_enricher.requests")
    def test_same_named_linked_views_on_multiple_pages_get_unique_db_views_and_saved_view_ids(self, mock_req):
        """複数ページのLinked Viewが同名('一覧'や'Untitled')でも、DB本体へ埋め込み先ごとの固有View名で定義され、各自のsavedViewIdへ紐付くこと"""
        from src.api_enricher import NotionApiEnricher

        db_id = "4157be77-284d-8021-b09e-f9e9a1a7475d"
        blk_a = "41d7be77-284d-804c-bf7d-e626bec1d556"
        blk_b = "41d7be77-284d-80ae-90bc-fb8f4096cc66"

        def fake_get(url, headers=None, timeout=15):
            r = MagicMock()
            r.status_code = 200
            r.ok = True
            if "/v1/users" in url:
                r.json.return_value = {"results": [], "has_more": False}
            elif f"/v1/databases/{db_id}" in url:
                r.json.return_value = {
                    "properties": {
                        "名前": {"id": "title", "type": "title"},
                        "選択": {"id": "p_sel", "type": "select"},
                    }
                }
            elif f"/v1/views?database_id={db_id}" in url:
                r.json.return_value = {"results": [{"id": "v-base"}]}
            elif "/v1/views/v-base" in url:
                r.json.return_value = {"id": "v-base", "name": "一覧", "type": "table", "configuration": {}}
            elif f"/v1/views?database_id={blk_a}" in url:
                r.json.return_value = {"results": [{"id": "v-a"}]}
            elif "/v1/views/v-a" in url:
                r.json.return_value = {
                    "id": "v-a",
                    "name": "一覧",
                    "type": "table",
                    "quick_filters": {"p_sel": {"select": {"equals": "AAA"}}},
                    "configuration": {},
                }
            elif f"/v1/views?database_id={blk_b}" in url:
                r.json.return_value = {"results": [{"id": "v-b"}]}
            elif "/v1/views/v-b" in url:
                r.json.return_value = {
                    "id": "v-b",
                    "name": "一覧",
                    "type": "table",
                    "quick_filters": {"p_sel": {"select": {"equals": "BBB"}}},
                    "configuration": {},
                }
            return r

        mock_req.get.side_effect = fake_get
        mock_req.post.return_value = MagicMock(status_code=200, ok=True, json=lambda: {"results": [], "has_more": False})

        db_node = PageNode(id=db_id, title="共有DB", node_type="database")
        page_a = PageNode(
            id="page-a",
            title="チームA",
            node_type="page",
            blocks=[{
                "id": blk_a, "type": "child_database", "is_linked_database": True,
                "database_id": db_id, "data_sources": [{"name": "共有DB", "id": db_id}],
                "views": [{"name": "共有DB", "type": "table"}],
            }],
        )
        page_b = PageNode(
            id="page-b",
            title="チームB",
            node_type="page",
            blocks=[{
                "id": blk_b, "type": "child_database", "is_linked_database": True,
                "database_id": db_id, "data_sources": [{"name": "共有DB", "id": db_id}],
                "views": [{"name": "共有DB", "type": "table"}],
            }],
        )
        root = PageNode(id="root-multi", title="Root", node_type="page", children=[db_node, page_a, page_b])

        NotionApiEnricher("secret_test").enrich_tree(root)

        vc_names = [v["name"] for v in db_node.properties["views_config"]]
        self.assertEqual(vc_names, ["一覧", "チームA - 一覧", "チームB - 一覧"])
        self.assertEqual(page_a.blocks[0]["views"][0]["name"], "チームA - 一覧")
        self.assertEqual(page_b.blocks[0]["views"][0]["name"], "チームB - 一覧")

        conv = NotionToConfluenceConverter()
        conv.migration_map = {
            db_id: {
                "node_type": "database",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/database/777",
                "views": {
                    "すべてのデータ": "vid-all",
                    "一覧": "vid-base",
                    "チームA - 一覧": "vid-a",
                    "チームB - 一覧": "vid-b",
                },
                "views_info": [],
            }
        }
        self.assertIn("savedViewId=vid-a", conv.generate_page_content(page_a))
        self.assertIn("savedViewId=vid-b", conv.generate_page_content(page_b))

    def test_verifier_uses_views_config_for_expected_board_and_group_by_warnings(self):
        """--enrich-via-api で views_config がある場合、Board/Group-by が不要なDBに警告を出さず、Board定義があるDBのみ警告すること"""
        from src.verifier import MigrationVerifier

        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_database_views.return_value = [{"id": "v1", "name": "すべてのデータ", "type": "table"}]
        mock_client.get_database_entries.return_value = [{"id": "e1"}]

        verifier = MigrationVerifier(mock_client)

        # 1. ステータス列(2〜7値)があっても views_config に board が無ければ Board/Group-by 警告を出さないこと
        db_no_board = PageNode(
            id="db-vb-1",
            title="テーブルのみDB",
            node_type="database",
            properties={
                "schema": {"名前": {"type": "title"}, "ステータス": {"type": "select"}},
                "views_config": [{"id": "v1", "name": "Untitled", "type": "table", "configuration": {}}],
            },
            children=[
                PageNode(id="r1", title="R1", node_type="database_row", properties={"ステータス": {"type": "select", "value": "A"}}),
                PageNode(id="r2", title="R2", node_type="database_row", properties={"ステータス": {"type": "select", "value": "B"}}),
            ],
        )
        with patch("src.verifier.requests.get", return_value=MagicMock(ok=True, status_code=200, json=lambda: {"id": "conf-1", "title": "テーブルのみDB"})):
            res1 = verifier.verify_database_node(db_no_board, "conf-1")
        self.assertFalse(any("Board view layout" in w for w in res1["warnings"]))
        self.assertFalse(any("Group by filtered views" in w for w in res1["warnings"]))

        # 2. views_config に board があるのに Confluence に無い場合は Board 警告が出ること
        db_with_board = PageNode(
            id="db-vb-2",
            title="ボードありDB",
            node_type="database",
            properties={
                "schema": {"名前": {"type": "title"}, "ステータス": {"type": "select"}},
                "views_config": [{"id": "v2", "name": "カンバン", "type": "board", "configuration": {"group_by": "ステータス"}}],
            },
            children=[
                PageNode(id="r3", title="R3", node_type="database_row", properties={"ステータス": {"type": "select", "value": "A"}}),
            ],
        )
        with patch("src.verifier.requests.get", return_value=MagicMock(ok=True, status_code=200, json=lambda: {"id": "conf-2", "title": "ボードありDB"})):
            res2 = verifier.verify_database_node(db_with_board, "conf-2")
        self.assertTrue(any("Board view layout" in w for w in res2["warnings"]))
        self.assertFalse(any("Group by filtered views" in w for w in res2["warnings"]))

    def test_identical_linked_views_across_pages_are_consolidated_into_single_db_view(self):
        from src.api_enricher import NotionApiEnricher

        db_id = "db-orig-dedup"
        db_node = PageNode(
            id=db_id,
            title="タスクDB",
            node_type="database",
            properties={
                "schema": {
                    "名前": {"type": "title", "id": "title"},
                    "ステータス": {"type": "select", "id": "p_sel", "options": ["AAA", "BBB"]},
                },
                "views_config": [
                    {
                        "id": "v-orig",
                        "name": "Untitled",
                        "type": "table",
                        "filter": None,
                        "quick_filters": None,
                        "sorts": None,
                        "configuration": {"properties": [{"property": "title", "visible": True}, {"property": "p_sel", "visible": True}]},
                    }
                ],
            },
        )
        p1 = PageNode(
            id="p1", title="ページ1", node_type="page",
            blocks=[{"id": "blk1", "type": "child_database", "is_linked_database": True, "database_id": db_id, "data_sources": [{"name": "タスクDB", "id": db_id}], "views": [{"name": "タスクDB", "type": "table"}]}],
        )
        p2 = PageNode(
            id="p2", title="ページ2", node_type="page",
            blocks=[{"id": "blk2", "type": "child_database", "is_linked_database": True, "database_id": db_id, "data_sources": [{"name": "タスクDB", "id": db_id}], "views": [{"name": "タスクDB", "type": "table"}]}],
        )
        p3 = PageNode(
            id="p3", title="ページ3", node_type="page",
            blocks=[{"id": "blk3", "type": "child_database", "is_linked_database": True, "database_id": db_id, "data_sources": [{"name": "タスクDB", "id": db_id}], "views": [{"name": "タスクDB", "type": "table"}]}],
        )
        p4 = PageNode(
            id="p4", title="ページ4", node_type="page",
            blocks=[{"id": "blk4", "type": "child_database", "is_linked_database": True, "database_id": db_id, "data_sources": [{"name": "タスクDB", "id": db_id}], "views": [{"name": "タスクDB", "type": "table"}]}],
        )
        root = PageNode(id="root", title="Root", node_type="page", children=[db_node, p1, p2, p3, p4])

        enricher = NotionApiEnricher(token="dummy")

        def fake_fetch_views(target_id, label=""):
            if target_id == "blk1":
                return [{"id": "lv1", "name": "Untitled", "type": "table", "filter": None, "quick_filters": None, "sorts": None, "configuration": {"properties": [{"property": "title", "visible": True}, {"property": "p_sel", "visible": True}]}}]
            if target_id == "blk2":
                return [{"id": "lv2", "name": "Default view", "type": "table", "filter": None, "quick_filters": None, "sorts": None, "configuration": {"properties": [{"property": "title", "visible": True}, {"property": "p_sel", "visible": True}]}}]
            if target_id == "blk3":
                return [{"id": "lv3", "name": "一覧", "type": "table", "filter": None, "quick_filters": {"p_sel": {"select": {"equals": "AAA"}}}, "sorts": None, "configuration": {"properties": [{"property": "title", "visible": True}, {"property": "p_sel", "visible": False}]}}]
            if target_id == "blk4":
                return [{"id": "lv4", "name": "一覧", "type": "table", "filter": None, "quick_filters": {"p_sel": {"select": {"equals": "AAA"}}}, "sorts": None, "configuration": {"properties": [{"property": "title", "visible": True}, {"property": "p_sel", "visible": False}]}}]
            return []

        enricher._fetch_views_for_database_id = fake_fetch_views
        summary = {"views_enriched": 0}
        enricher._enrich_linked_database_views(root, {db_id.replace("-", "").lower(): db_node}, summary)

        # Default views on p1 & p2 consolidate to "すべてのデータ" (no new view added to views_config)
        self.assertEqual(p1.blocks[0]["views"][0]["name"], "すべてのデータ")
        self.assertEqual(p2.blocks[0]["views"][0]["name"], "すべてのデータ")
        # Identical custom views on p3 & p4 consolidate into a single view
        self.assertEqual(len(db_node.properties["views_config"]), 2)
        shared_view_name = db_node.properties["views_config"][1]["name"]
        self.assertEqual(p3.blocks[0]["views"][0]["name"], shared_view_name)
        self.assertEqual(p4.blocks[0]["views"][0]["name"], shared_view_name)

        # Both p3 & p4 resolve to the same savedViewId in converter
        conv = NotionToConfluenceConverter()
        conv.migration_map = {
            db_id: {
                "node_type": "database",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/database/777",
                "views": {
                    "すべてのデータ": "view-default-id",
                    shared_view_name: "view-shared-id",
                },
                "views_info": [],
            }
        }
        self.assertIn("savedViewId=view-default-id", conv.generate_page_content(p1))
        self.assertIn("savedViewId=view-default-id", conv.generate_page_content(p2))
        self.assertIn("savedViewId=view-shared-id", conv.generate_page_content(p3))
        self.assertIn("savedViewId=view-shared-id", conv.generate_page_content(p4))

    def test_extract_notion_view_filters_resolves_relation_uuids_to_titles(self):
        """DB Viewのリレーション(ページリンク)フィルタ条件のNotion UUIDが対象ページのタイトルへ解決されること"""
        uid_a = "41d7be77-284d-8079-a310-e1733e48a15a"
        uid_b = "51d7be77-284d-8079-a310-e1733e48a15b"
        vc = {
            "name": "関連フィルタビュー",
            "type": "table",
            "filter": {"property": "prop_rel", "relation": {"contains": uid_a}},
            "quick_filters": {"prop_rel": {"relation": {"does_not_contain": [uid_b.replace("-", "")]}}},
        }
        filters = ConfluenceImporter._extract_notion_view_filters(
            vc,
            prop_id_to_name={"prop_rel": "関連タスク"},
            multi_props=[],
            id_to_title_map={uid_a: "タスクAlpha"},
            migration_map={uid_b: {"title": "タスクBeta"}},
            relation_props={"関連タスク"},
        )
        self.assertEqual(
            filters,
            [
                {"field": "関連タスク", "operator": "contains", "value": "タスクAlpha"},
                {"field": "関連タスク", "operator": "!=", "value": "タスクBeta"},
            ],
        )

    @patch("src.importer.requests.put")
    @patch("src.importer.requests.get")
    def test_sort_only_untitled_view_does_not_create_extra_untitled_view(self, mock_get, mock_put):
        """ソート条件だけが設定されたデフォルト(Untitled)テーブルビューで余分なUntitledビューが作成されず、すべてのデータへソートが適用されること"""
        importer = ConfluenceImporter("https://example.atlassian.net", "u", "t", "TEST")
        importer.client = MagicMock()
        importer.client.base_url = "https://example.atlassian.net/wiki"
        importer.client.auth = ("u", "t")
        importer.client.get_database_views.return_value = [
            {"id": "v-all", "name": "すべてのデータ", "type": "table"}
        ]
        mock_get.return_value = MagicMock(ok=True, json=lambda: {"version": {"number": 1}})
        mock_put.return_value = MagicMock(ok=True, status_code=200)

        db_node = PageNode(
            id="db-sort-only",
            title="ソートのみDB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}, "期日": {"type": "date", "id": "p_due"}}},
        )
        views_config = [
            {
                "id": "v1",
                "name": "Untitled",
                "type": "table",
                "sorts": [{"property": "p_due", "direction": "descending"}],
                "configuration": {},
            }
        ]
        existing_views = [{"id": "v-all", "name": "すべてのデータ", "type": "table"}]
        importer._apply_api_views_config("db-conf-sort", db_node, views_config, existing_views, [], [])

        importer.client.create_database_view.assert_not_called()
        mock_put.assert_called_once()
        put_csv = mock_put.call_args.kwargs["json"]["body"]["value"]
        self.assertIn('add_sort,すべてのデータ,期日,"[\'期日\' desc]"', put_csv)

    @patch("src.api_enricher.requests.get")
    def test_fetch_views_falls_back_to_direct_view_id_lookup(self, mock_get):
        """database_id クエリが空/非200でも /v1/views/{id} 直接取得へフォールバックすること"""
        from src.api_enricher import NotionApiEnricher

        vid = "11111111-2222-3333-4444-555555555566"
        res_list = MagicMock(status_code=404, ok=False)
        res_direct = MagicMock(
            status_code=200,
            ok=True,
            json=lambda: {
                "id": vid,
                "name": "0件ビュー",
                "type": "table",
                "data_source_id": "ds-1",
                "filter": {"property": "status", "status": {"equals": "保留"}},
                "quick_filters": None,
                "sorts": None,
                "configuration": {},
            },
        )
        mock_get.side_effect = [res_list, res_direct]

        enricher = NotionApiEnricher(token="dummy")
        views = enricher._fetch_views_for_database_id(vid.replace("-", ""), label="test")
        self.assertEqual(len(views), 1)
        self.assertEqual(views[0]["id"], vid)
        self.assertEqual(views[0]["name"], "0件ビュー")
        self.assertIn(f"/v1/views/{vid}", mock_get.call_args_list[1].args[0])

    @patch("src.importer.requests.put")
    @patch("src.importer.requests.get")
    def test_board_view_untitled_or_non_tag_group_by_creates_valid_board_view(self, mock_get, mock_put):
        """Untitledのボードビューや非tag列group_byでも既存Untitledテーブルに潰されず有効なボードビューが作成されること"""
        importer = ConfluenceImporter("https://example.atlassian.net", "u", "t", "TEST")
        importer.client = MagicMock()
        importer.client.base_url = "https://example.atlassian.net/wiki"
        importer.client.auth = ("u", "t")
        mock_get.return_value = MagicMock(ok=True, json=lambda: {"version": {"number": 1}})
        mock_put.return_value = MagicMock(ok=True, status_code=200)

        db_node = PageNode(
            id="db-board-fix",
            title="ボードDB",
            node_type="database",
            properties={
                "schema": {
                    "名前": {"type": "title"},
                    "ステータス": {"type": "status", "id": "p_status"},
                    "担当者": {"type": "people", "id": "p_people"},
                }
            },
        )
        views_config = [
            {
                "id": "v-board",
                "name": "Untitled",
                "type": "board",
                "configuration": {"group_by": {"property_id": "p_people"}},
            }
        ]
        existing_views = [
            {"id": "v-all", "name": "すべてのデータ", "type": "table"},
            {"id": "v-unt", "name": "Untitled", "type": "table"},
        ]
        importer._apply_api_views_config("db-conf-board", db_node, views_config, existing_views, ["ステータス"], [])

        mock_put.assert_called_once()
        put_csv = mock_put.call_args.kwargs["json"]["body"]["value"]
        self.assertIn("add_view,ステータス別ボード,board,ステータス", put_csv)

    def test_existing_view_and_default_view_receive_filters_and_sorts_without_duplicate(self):
        """既存ビュー(すべてのデータ等)やconfiguration配下のfilter/sortsでも重複作成せずadd_filter/add_sortを反映すること"""
        db_node = PageNode(
            id="db-existing-fs",
            title="既存ビューDB",
            node_type="database",
            properties={"schema": {"ステータス": {"type": "select"}, "期日": {"type": "date"}}},
        )
        views_config = [
            {
                "name": "Untitled",
                "type": "table",
                "configuration": {
                    "filter": {"property": "ステータス", "select": {"equals": "進行中"}},
                    "sorts": [{"property": "期日", "direction": "ascending"}],
                },
            },
            {
                "name": "カスタム一覧",
                "type": "table",
                "filter": {"property": "ステータス", "select": {"equals": "未着手"}},
                "sorts": [{"property": "期日", "direction": "descending"}],
            },
        ]
        existing_views = [
            {"id": "v-all", "name": "すべてのデータ", "type": "table"},
            {"id": "v-custom", "name": "カスタム一覧", "type": "table"},
        ]
        importer = ConfluenceImporter("https://example.atlassian.net/wiki", "u", "t", "TEST")
        importer.client.create_database_view = MagicMock()

        with (
            patch("src.importer.requests.get", return_value=MagicMock(ok=True, json=lambda: {"version": {"number": 1}})),
            patch("src.importer.requests.put", return_value=MagicMock(ok=True)) as mock_put,
        ):
            importer._apply_api_views_config("db-conf-fs", db_node, views_config, existing_views, ["ステータス"], [])

        importer.client.create_database_view.assert_not_called()
        self.assertEqual(mock_put.call_count, 2)
        csv1 = mock_put.call_args_list[0].kwargs["json"]["body"]["value"]
        csv2 = mock_put.call_args_list[1].kwargs["json"]["body"]["value"]
        self.assertIn("add_filter,すべてのデータ,ステータス", csv1)
        self.assertIn("add_sort,すべてのデータ,期日", csv1)
        self.assertIn("add_filter,カスタム一覧,ステータス", csv2)
        self.assertIn("add_sort,カスタム一覧,期日", csv2)


if __name__ == "__main__":
    unittest.main()
