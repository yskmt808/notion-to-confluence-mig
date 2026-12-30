"""DBビュー検証 (MigrationVerifier.verify_database_node) と importer.py ビュー生成条件の整合性テスト (TCK_00018)。"""

import unittest
from unittest.mock import MagicMock, patch

from src.extractor import PageNode
from src.verifier import MigrationVerifier


def _make_db_response(db_id: str, title: str, parent_id: str = "100") -> MagicMock:
    resp = MagicMock()
    resp.ok = True
    resp.json.return_value = {"id": db_id, "title": title, "parentId": parent_id}
    return resp


class TestDatabaseViewVerification(unittest.TestCase):
    def _build_db_node(
        self,
        db_id: str,
        title: str,
        schema: dict,
        rows_props: list,
        extra_props: dict = None,
    ) -> PageNode:
        children = [
            PageNode(
                id=f"{db_id}-row-{idx}",
                title=f"Row {idx}",
                node_type="database_row",
                properties=rp,
            )
            for idx, rp in enumerate(rows_props)
        ]
        props = {"schema": schema}
        if extra_props:
            props.update(extra_props)
        return PageNode(
            id=db_id,
            title=title,
            node_type="database",
            properties=props,
            children=children,
        )

    @patch("src.verifier.requests.get")
    def test_non_status_select_and_over_5_rows_passes_with_table_view_only(self, mock_get):
        """代表ステータス以外の select 列（例: '選択'）や 6行以上でも、他ページ参照がなければテーブルビューのみで PASS になること。"""
        mock_get.return_value = _make_db_response("3375675", "同じ名前 (2)")
        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.auth = ("u", "t")
        mock_client.get_database_views.return_value = [
            {"id": "v1", "name": "すべてのデータ", "type": "table"},
        ]
        mock_client.get_database_entries.return_value = [{"id": f"e{i}"} for i in range(6)]
        mock_client.get_database_fields.return_value = []

        rows = [
            {"選択": {"type": "select", "value": f"Option{i % 3}"}}
            for i in range(6)
        ]
        db_node = self._build_db_node(
            "4157be77-284d-8021-b09e-f9e9a1a7475d",
            "同じ名前",
            schema={
                "名前": {"type": "title"},
                "選択": {"type": "select"},
            },
            rows_props=rows,
        )

        res = MigrationVerifier(mock_client).verify_database_node(db_node, "3375675", expected_parent_id="100")
        self.assertEqual(res["status"], "PASS", f"Unexpected warnings/issues: {res}")
        self.assertEqual(res["warnings"], [])
        self.assertEqual(res["issues"], [])

    @patch("src.verifier.requests.get")
    def test_smart_status_column_warns_when_board_and_filtered_views_missing(self, mock_get):
        """代表ステータス列（値2〜7件）があるDBでボード/フィルタービューが欠落している場合は WARN になること。"""
        mock_get.return_value = _make_db_response("4001", "タスク管理")
        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.auth = ("u", "t")
        mock_client.get_database_views.return_value = [
            {"id": "v1", "name": "すべてのデータ", "type": "table"},
        ]
        mock_client.get_database_entries.return_value = [{"id": "e0"}, {"id": "e1"}]
        mock_client.get_database_fields.return_value = []

        db_node = self._build_db_node(
            "aaaa1111-1111-1111-1111-111111111111",
            "タスク管理",
            schema={"名前": {"type": "title"}, "ステータス": {"type": "status"}},
            rows_props=[
                {"ステータス": {"type": "status", "value": "未着手"}},
                {"ステータス": {"type": "status", "value": "進行中"}},
            ],
        )

        res = MigrationVerifier(mock_client).verify_database_node(db_node, "4001", expected_parent_id="100")
        self.assertEqual(res["status"], "WARN")
        self.assertIn("Board view layout not found in Confluence database.", res["warnings"])
        self.assertIn("Group by filtered views not found in Confluence database.", res["warnings"])
        self.assertFalse(any("Gallery" in w for w in res["warnings"]))

    @patch("src.verifier.requests.get")
    def test_verify_tree_detects_missing_requested_gallery_and_board_views(self, mock_get):
        """他ページからギャラリー・ボードビューが明示参照されているDBで該当ビューが未作成の場合は WARN になること。"""
        mock_get.return_value = _make_db_response("5002", "ギャラリーDB", parent_id="5001")
        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.auth = ("u", "t")
        mock_client.get_page_by_id.return_value = {
            "id": "5001",
            "title": "Hub",
            "ancestors": [{"id": "100"}],
            "body": {"storage": {"value": "<p>Hub</p>"}, "view": {"value": "<p>Hub</p>"}},
        }
        mock_client.get_page_attachments.return_value = []
        mock_client.get_database_views.return_value = [
            {"id": "v1", "name": "すべてのデータ", "type": "table"},
        ]
        mock_client.get_database_entries.return_value = [{"id": "e0"}]
        mock_client.get_database_fields.return_value = []

        db_id = "bbbb2222-2222-2222-2222-222222222222"
        db_node = self._build_db_node(
            db_id,
            "ギャラリーDB",
            schema={"名前": {"type": "title"}, "区分": {"type": "select"}},
            rows_props=[{"区分": {"type": "select", "value": "A"}}],
        )
        root_page = PageNode(
            id="aaaa1111-1111-1111-1111-111111111111",
            title="Hub",
            node_type="page",
            blocks=[
                {
                    "id": "ldb-1",
                    "type": "child_database",
                    "is_linked_database": True,
                    "database_id": db_id,
                    "data_sources": [{"id": db_id, "name": "ギャラリーDB"}],
                    "views": [
                        {"name": "Gallery", "type": "gallery", "configuration": {}},
                        {"name": "Board", "type": "board", "configuration": {"group_by": {"property_name": "区分"}}},
                    ],
                }
            ],
            children=[db_node],
        )

        results = MigrationVerifier(mock_client).verify_tree(
            root_page,
            {root_page.id: "5001", db_node.id: "5002"},
            expected_parent_id="100",
        )
        db_res = next(r for r in results if r["page_id"] == "5002")
        self.assertEqual(db_res["status"], "WARN")
        self.assertIn("Board view layout not found in Confluence database.", db_res["warnings"])
        self.assertIn("Gallery view layout not found in Confluence database.", db_res["warnings"])

    def test_create_database_caps_views_at_10_and_creates_overflow_via_put(self):
        """DB作成時(POST)のビュー上限10件を超えた11件目以降のビューは create_database_view (PUT) で作成されること"""
        from src.importer import ConfluenceImporter

        db_id = "cccc3333-3333-3333-3333-333333333333"
        db_node = self._build_db_node(
            db_id,
            "多ビューDB",
            schema={"名前": {"type": "title"}, "メモ": {"type": "rich_text"}},
            rows_props=[{"メモ": {"type": "text", "value": "x"}}],
        )
        # 12個の埋め込みビュー（デフォルト「すべてのデータ」と合わせて計13ビュー）
        embedded_views = [{"name": f"View {i:02d}", "type": "table"} for i in range(1, 13)]
        root_page = PageNode(
            id="aaaa1111-1111-1111-1111-111111111111",
            title="Hub",
            node_type="page",
            blocks=[
                {
                    "id": "ldb-1",
                    "type": "child_database",
                    "is_linked_database": True,
                    "database_id": db_id,
                    "data_sources": [{"id": db_id, "name": "多ビューDB"}],
                    "views": embedded_views,
                }
            ],
            children=[db_node],
        )

        mock_client = MagicMock()
        mock_client.auth = ("u", "t")
        mock_client._db_put_auth = ("u", "t")
        mock_client._db_put_base_url = "https://example.atlassian.net/wiki"
        mock_client._database_put_unsupported = False
        mock_client.get_space_id.return_value = "sp-1"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None
        mock_client.create_page.return_value = {"id": "5001", "_links": {"webui": "/pages/5001"}}
        mock_client.create_database.return_value = {"id": "5002", "_links": {"webui": "/database/5002"}}
        mock_client.get_database_views.return_value = [
            {"id": "v-0", "name": "すべてのデータ", "type": "table"},
            *[{"id": f"v-{i}", "name": f"View {i:02d}", "type": "table"} for i in range(1, 10)],
        ]

        imp = ConfluenceImporter("https://example.atlassian.net/wiki", "u", "t", space_key="TEST")
        imp.client = mock_client
        imp.import_tree(root_page, overwrite=False)

        # POST create_database に渡された <views> は合計10件（「すべてのデータ」+ View 01..09）
        csv_body = mock_client.create_database.call_args.kwargs["csv_body"]
        views_block = csv_body.split("<views>\n", 1)[1].split("\n</views>", 1)[0].splitlines()
        # ヘッダ1行 + ビュー10行 = 11行
        self.assertEqual(len(views_block), 11)
        self.assertIn("View 09", views_block[-1])
        self.assertNotIn("View 10", "\n".join(views_block))

        # 11個目以降 (View 10, View 11, View 12) は create_database_view で作成される
        put_created_names = [c.kwargs["view_name"] for c in mock_client.create_database_view.call_args_list]
        self.assertEqual(put_created_names, ["View 10", "View 11", "View 12"])

    def test_create_database_400_fallback_page_skips_view_and_entry_apis(self):
        """create_database が 400 等で失敗し通常ページへフォールバックした場合、get_database_views 等を呼ばないこと"""
        from src.importer import ConfluenceImporter

        db_id = "dddd4444-4444-4444-4444-444444444444"
        db_node = self._build_db_node(
            db_id,
            "失敗DB",
            schema={"名前": {"type": "title"}, "ステータス": {"type": "select"}},
            rows_props=[{"ステータス": {"type": "select", "value": "進行中"}}],
        )
        mock_client = MagicMock()
        mock_client.auth = ("u", "t")
        mock_client._db_put_auth = ("u", "t")
        mock_client._db_put_base_url = "https://example.atlassian.net/wiki"
        mock_client._database_put_unsupported = False
        mock_client.get_space_id.return_value = "sp-1"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None
        mock_client.create_database.side_effect = RuntimeError("Failed to create Confluence database [失敗DB]: 400 - bad csv")
        mock_client.create_page.return_value = {"id": "fallback-page-99", "_links": {"webui": "/pages/fallback-page-99"}}

        imp = ConfluenceImporter("https://example.atlassian.net/wiki", "u", "t", space_key="TEST")
        imp.client = mock_client
        mapping = imp.import_tree(db_node, overwrite=False)

        mock_client.create_page.assert_called_once()
        mock_client.upload_attachment.assert_called_once()
        mock_client.update_database_field_options.assert_not_called()
        mock_client.get_database_views.assert_not_called()
        mock_client.create_database_view.assert_not_called()
        mock_client.get_database_entries.assert_not_called()
        self.assertEqual(mapping[db_id]["confluence_id"], "fallback-page-99")
        self.assertEqual(mapping[db_id]["node_type"], "page")

    def test_create_database_400_with_title_field_does_not_retry_with_suffixes(self):
        """HTTP 400 の本文に 'title' が含まれていても（例: Bad Request や文字数超過）、重複タイトル扱いで連番リトライしないこと"""
        from src.importer import ConfluenceImporter

        for err_msg in (
            'Failed to create Confluence database [TestDB]: 400 - {"errors":[{"title":"Bad Request","detail":"invalid csv"}]}',
            'Failed to create Confluence database [TestDB]: 400 - Database title must be less than 60 characters',
        ):
            with self.subTest(err_msg=err_msg):
                db_id = "eeee5555-5555-5555-5555-555555555555"
                db_node = self._build_db_node(
                    db_id,
                    "TestDB",
                    schema={"名前": {"type": "title"}},
                    rows_props=[{}],
                )
                mock_client = MagicMock()
                mock_client.auth = ("u", "t")
                mock_client._db_put_auth = ("u", "t")
                mock_client._db_put_base_url = "https://example.atlassian.net/wiki"
                mock_client._database_put_unsupported = False
                mock_client.get_space_id.return_value = "sp-1"
                mock_client.get_page_by_title.return_value = None
                mock_client.get_database_by_title.return_value = None
                mock_client.create_database.side_effect = RuntimeError(err_msg)
                mock_client.create_page.return_value = {"id": "fb-1", "_links": {"webui": "/pages/fb-1"}}

                imp = ConfluenceImporter("https://example.atlassian.net/wiki", "u", "t", space_key="TEST")
                imp.client = mock_client
                mapping = imp.import_tree(db_node, overwrite=False)

                mock_client.create_database.assert_called_once()
                self.assertEqual(mapping[db_id]["node_type"], "page")

        # 明確な重複タイトルエラー (already exists) は従来どおりサフィックスを付けてリトライすること
        db_id = "ffff6666-6666-6666-6666-666666666666"
        db_node = self._build_db_node(
            db_id,
            "DupDB",
            schema={"名前": {"type": "title"}},
            rows_props=[{}],
        )
        mock_client = MagicMock()
        mock_client.auth = ("u", "t")
        mock_client._db_put_auth = ("u", "t")
        mock_client._db_put_base_url = "https://example.atlassian.net/wiki"
        mock_client._database_put_unsupported = False
        mock_client.get_space_id.return_value = "sp-1"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None
        mock_client.create_database.side_effect = [
            RuntimeError("Failed to create Confluence database [DupDB]: 400 - A database with this title already exists"),
            {"id": "db-dup-2", "title": "DupDB (2)", "_links": {"webui": "/database/db-dup-2"}},
        ]
        imp = ConfluenceImporter("https://example.atlassian.net/wiki", "u", "t", space_key="TEST")
        imp.client = mock_client
        mapping = imp.import_tree(db_node, overwrite=False)
        self.assertEqual(mock_client.create_database.call_count, 2)
        self.assertEqual(mock_client.create_database.call_args_list[1].kwargs["title"], "DupDB (2)")
        self.assertEqual(mapping[db_id]["confluence_id"], "db-dup-2")

    def test_create_database_retries_on_http_400_same_title_message(self):
        from src.importer import ConfluenceImporter

        db_id = "22222222-2222-2222-2222-222222222222"
        db_node = self._build_db_node(
            db_id=db_id,
            title="SameTitleDB",
            schema={},
            rows_props=[{}],
        )
        mock_client = MagicMock()
        mock_client.auth = ("u", "t")
        mock_client._db_put_auth = ("u", "t")
        mock_client._db_put_base_url = "https://example.atlassian.net/wiki"
        mock_client._database_put_unsupported = False
        mock_client.get_space_id.return_value = "sp-1"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None
        mock_client.create_database.side_effect = [
            RuntimeError("Failed to create Confluence database [SameTitleDB]: 400 Bad Request - cannot create database with same title"),
            {"id": "db-same-2", "title": "SameTitleDB (2)", "_links": {"webui": "/database/db-same-2"}},
        ]
        imp = ConfluenceImporter("https://example.atlassian.net/wiki", "u", "t", space_key="TEST")
        imp.client = mock_client
        mapping = imp.import_tree(db_node, overwrite=False)
        self.assertEqual(mock_client.create_database.call_count, 2)
        self.assertEqual(mock_client.create_database.call_args_list[1].kwargs["title"], "SameTitleDB (2)")
        self.assertEqual(mapping[db_id]["confluence_id"], "db-same-2")


if __name__ == "__main__":
    unittest.main()
