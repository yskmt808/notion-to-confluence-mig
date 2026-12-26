"""
Task B.3 (API Enrichment Mode) および Task B.4 (Worksheet Mode) のテストスイート。
"""

import os
import sys
import json
import tempfile
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.extractor import PageNode
from src.api_enricher import NotionApiEnricher
from src.worksheet import WorksheetManager


class TestTaskB3ApiEnricher(unittest.TestCase):
    """Task B.3: Notion API によるDB属性・ビュー情報のハイブリッド補完テスト"""

    def setUp(self):
        self.enricher = NotionApiEnricher(token="fake_token")

    @patch("requests.post")
    @patch("requests.get")
    def test_enrich_database_schema_and_views(self, mock_get, mock_post):
        # モック設定: databases.retrieve
        mock_db_res = MagicMock()
        mock_db_res.status_code = 200
        mock_db_res.ok = True
        mock_db_res.json.return_value = {
            "title": [{"plain_text": "Task DB"}],
            "properties": {
                "ステータス": {"type": "select", "select": {"options": [{"name": "進行中"}]}},
                "タグ": {"type": "multi_select", "multi_select": {"options": [{"name": "Core"}, {"name": "UI"}]}},
                "完了フラグ": {"type": "checkbox", "checkbox": {}},
            },
        }

        # モック設定: views API
        mock_views_res = MagicMock()
        mock_views_res.status_code = 200
        mock_views_res.ok = True
        mock_views_res.json.return_value = {
            "results": [{"id": "v_123"}]
        }

        mock_view_detail = MagicMock()
        mock_view_detail.status_code = 200
        mock_view_detail.ok = True
        mock_view_detail.json.return_value = {
            "id": "v_123",
            "name": "カンバン",
            "type": "board",
            "configuration": {"group_by": "ステータス"},
        }

        def get_side_effect(url, **kwargs):
            if "/views?database_id=" in url:
                return mock_views_res
            elif "/views/v_123" in url:
                return mock_view_detail
            elif "/databases/" in url:
                return mock_db_res
            return MagicMock(status_code=404, ok=False)

        mock_get.side_effect = get_side_effect
        mock_post.return_value = MagicMock(status_code=404, ok=False)

        db_node = PageNode(
            id="00000000000000000000000000000001",
            title="Task DB",
            node_type="database",
            children=[
                PageNode(
                    id="row_1",
                    title="Task 1",
                    node_type="database_row",
                    properties={
                        "ステータス": "進行中",
                        "タグ": "Core, UI",  # カンマ区切りテキスト
                        "完了フラグ": "Yes",  # 文字列Yes
                    },
                )
            ],
        )

        root = PageNode(id="root", title="Root", node_type="page", children=[db_node])

        summary = self.enricher.enrich_tree(root)

        self.assertEqual(summary["databases_enriched"], 1)
        self.assertEqual(summary["properties_mapped"], 3)
        self.assertEqual(summary["views_enriched"], 1)

        # db_nodeのスキーマがマージされていること
        schema = db_node.properties.get("schema", {})
        self.assertEqual(schema["ステータス"]["type"], "select")
        self.assertEqual(schema["タグ"]["type"], "multi_select")
        self.assertEqual(schema["完了フラグ"]["type"], "checkbox")

        # 子レコードのプロパティ型がスキーマに合わせて正規化されていること
        row = db_node.children[0]
        self.assertEqual(row.properties["ステータス"]["type"], "select")
        self.assertEqual(row.properties["タグ"]["type"], "multi_select")
        self.assertEqual(len(row.properties["タグ"]["value"]), 2)
        self.assertEqual(row.properties["完了フラグ"]["type"], "checkbox")
        self.assertTrue(row.properties["完了フラグ"]["value"])

    @patch("requests.post")
    @patch("requests.get")
    def test_enrich_workspace_users_db_query_and_homonyms(self, mock_get, mock_post):
        # 1. /v1/users (2ページ分のページネーション + 同姓同名ユーザー)
        users_page1 = MagicMock(status_code=200, ok=True)
        users_page1.json.return_value = {
            "results": [
                {
                    "id": "11111111-1111-1111-1111-111111111111",
                    "type": "person",
                    "name": "山田花子",
                    "person": {"email": "hanako@example.com"},
                },
                {
                    "id": "22222222-2222-2222-2222-222222222222",
                    "type": "person",
                    "name": "田中太郎",
                    "person": {"email": "taro.a@example.com"},
                },
            ],
            "has_more": True,
            "next_cursor": "cursor_2",
        }
        users_page2 = MagicMock(status_code=200, ok=True)
        users_page2.json.return_value = {
            "results": [
                {
                    "id": "33333333-3333-3333-3333-333333333333",
                    "type": "person",
                    "name": "田中太郎",
                    "person": {"email": "taro.b@example.com"},
                },
            ],
            "has_more": False,
            "next_cursor": None,
        }

        # 2. DBスキーマ
        db_res = MagicMock(status_code=200, ok=True)
        db_res.json.return_value = {
            "properties": {
                "タスク名": {"type": "title"},
                "担当者": {"type": "people"},
                "作成者": {"type": "created_by"},
                "最終更新者": {"type": "last_edited_by"},
            }
        }

        def get_side_effect(url, **kwargs):
            if url.endswith("/v1/users"):
                params = kwargs.get("params") or {}
                if params.get("start_cursor") == "cursor_2":
                    return users_page2
                return users_page1
            if "/databases/" in url:
                return db_res
            return MagicMock(status_code=404, ok=False)

        mock_get.side_effect = get_side_effect

        # 3. DB query レスポンス (1コールで people / created_by / last_edited_by を一括取得)
        query_res = MagicMock(status_code=200, ok=True)
        query_res.json.return_value = {
            "results": [
                {
                    "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                    "created_time": "2026-11-01T10:00:00.000Z",
                    "last_edited_time": "2026-11-02T12:00:00.000Z",
                    "created_by": {"id": "11111111-1111-1111-1111-111111111111"},
                    "last_edited_by": {"id": "22222222-2222-2222-2222-222222222222"},
                    "properties": {
                        "タスク名": {"type": "title", "title": [{"plain_text": "Row A"}]},
                        "担当者": {
                            "type": "people",
                            "people": [{"id": "11111111-1111-1111-1111-111111111111"}],
                        },
                        "作成者": {
                            "type": "created_by",
                            "created_by": {"id": "11111111-1111-1111-1111-111111111111"},
                        },
                        "最終更新者": {
                            "type": "last_edited_by",
                            "last_edited_by": {"id": "22222222-2222-2222-2222-222222222222"},
                        },
                    },
                }
            ],
            "has_more": False,
        }
        mock_post.return_value = query_res

        row_a = PageNode(
            id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            title="Row A",
            node_type="database_row",
            properties={"担当者": "山田花子"},
        )
        row_b = PageNode(
            id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            title="Row B",
            node_type="database_row",
            properties={"担当者": {"type": "people", "users": [{"name": "田中太郎"}]}},
        )
        db_node = PageNode(
            id="dddddddddddddddddddddddddddddddd",
            title="Tasks DB",
            node_type="database",
            children=[row_a, row_b],
        )
        root = PageNode(
            id="root_page",
            title="Root Page",
            node_type="page",
            comments=[{"created_by": {"name": "山田花子"}}],
            blocks=[
                {
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [
                            {"type": "mention", "mention": {"type": "user", "user": {"name": "山田花子"}}},
                            {"type": "mention", "mention": {"type": "user", "user": {"name": "田中太郎"}}},
                        ]
                    },
                }
            ],
            children=[db_node],
        )

        summary = self.enricher.enrich_tree(root)

        self.assertEqual(summary["users_fetched"], 3)
        self.assertEqual(summary["rows_enriched"], 1)

        # GET は /v1/users x2 + DB schema x1 + views x1 のみ（ブロック再帰GET等は0回）
        called_urls = [c.args[0] for c in mock_get.call_args_list]
        self.assertFalse(any("/blocks/" in u or "/pages/" in u for u in called_urls))
        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.kwargs["json"]["page_size"], 100)

        # row_a の people / created_by / last_edited_by が ID と /v1/users 辞書で補完されていること
        self.assertEqual(row_a.created_time, "2026-11-01T10:00:00.000Z")
        self.assertEqual(row_a.created_by["name"], "山田花子")
        self.assertEqual(row_a.created_by["person"]["email"], "hanako@example.com")
        self.assertEqual(row_a.last_edited_by["name"], "田中太郎")
        self.assertEqual(row_a.properties["担当者"]["type"], "people")
        self.assertEqual(row_a.properties["担当者"]["users"][0]["name"], "山田花子")
        self.assertEqual(row_a.properties["担当者"]["users"][0]["person"]["email"], "hanako@example.com")
        self.assertEqual(row_a.properties["作成者"]["type"], "created_by")
        self.assertEqual(row_a.properties["作成者"]["users"][0]["name"], "山田花子")

        # 一意なユーザー「山田花子」のコメント・本文メンションは追加API 0回で補完される
        self.assertEqual(root.comments[0]["created_by"]["id"], "11111111-1111-1111-1111-111111111111")
        self.assertEqual(root.comments[0]["created_by"]["person"]["email"], "hanako@example.com")
        hanako_mention = root.blocks[0]["paragraph"]["rich_text"][0]["mention"]["user"]
        self.assertEqual(hanako_mention["id"], "11111111-1111-1111-1111-111111111111")
        self.assertEqual(hanako_mention["person"]["email"], "hanako@example.com")

        # 同姓同名「田中太郎」は名前のみ参照を自動確定しない + 警告を返す
        taro_mention = root.blocks[0]["paragraph"]["rich_text"][1]["mention"]["user"]
        self.assertNotIn("id", taro_mention)
        self.assertNotIn("id", row_b.properties["担当者"]["users"][0])

        warnings = summary["homonym_warnings"]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["name"], "田中太郎")
        self.assertEqual(len(warnings[0]["candidates"]), 2)
        self.assertIn("ページ 'Root Page' の本文メンション", warnings[0]["affected_locations"])
        self.assertIn("DB行 'Row B' の '担当者' 列", warnings[0]["affected_locations"])

    @patch("src.api_enricher.requests.get")
    def test_enrich_tree_logs_total_and_index_prefix(self, mock_get):
        """enrich_tree のログ行頭に [idx/total] が付与されること"""
        def fake_get(url, headers=None, timeout=15, **kwargs):
            m = MagicMock()
            if url.endswith("/v1/users"):
                m.status_code = 200
                m.json.return_value = {"results": [], "has_more": False}
            elif "/v1/databases/" in url:
                m.status_code = 200
                m.json.return_value = {"properties": {"Name": {"type": "title"}}}
            else:
                m.status_code = 404
                m.ok = False
            return m

        mock_get.side_effect = fake_get
        db_node = PageNode(id="11111111111111111111111111111111", title="Tasks", node_type="database")
        root = PageNode(
            id="00000000000000000000000000000000",
            title="Root",
            node_type="page",
            blocks=[
                {
                    "id": "22222222222222222222222222222222",
                    "type": "child_database",
                    "database_id": "11111111111111111111111111111111",
                    "is_linked_database": True,
                }
            ],
            children=[db_node],
        )

        with self.assertLogs("src.api_enricher", level="INFO") as cm:
            self.enricher.enrich_tree(root)

        logs_joined = "\n".join(cm.output)
        self.assertIn("[0/2] [API-ENRICH] Starting enrichment for 2 node(s) (1 database(s))", logs_joined)
        self.assertIn("[2/2] [API-ENRICH] Fetching exact schema for database [Tasks]", logs_joined)
        self.assertIn("[2/2] [API-ENRICH] Mapped 1 exact properties for [Tasks]", logs_joined)
        self.assertIn("[0/1] [API-ENRICH] Starting linked database view lookup for 1 child_database block(s)", logs_joined)
        self.assertIn("[1/1] [API-ENRICH] Direct /v1/views/", logs_joined)

    @patch("requests.post")
    @patch("requests.get")
    def test_enrich_tree_aggregates_logs_when_many_dbs_and_linked_views(self, mock_get, mock_post):
        """DB/Linked DBビューが多い(>5)場合は個別INFOログを抑制し、集約進捗と完了サマリーを出力する"""
        def _fake_get(url, headers=None, timeout=15, **kwargs):
            r = MagicMock()
            if "/v1/users" in url:
                r.status_code = 200
                r.ok = True
                r.json.return_value = {"results": [], "has_more": False}
            elif "/v1/databases/" in url:
                r.status_code = 200
                r.ok = True
                r.json.return_value = {"properties": {"Name": {"type": "title"}}}
            elif "/v1/views?database_id=" in url:
                r.status_code = 200
                r.ok = True
                r.json.return_value = {"results": [{"id": "v-1"}]}
            elif "/v1/views/" in url:
                r.status_code = 200
                r.ok = True
                r.json.return_value = {"id": "v-1", "name": "All", "type": "table", "configuration": {}}
            else:
                r.status_code = 404
                r.ok = False
                r.json.return_value = {}
            return r

        mock_get.side_effect = _fake_get
        mock_post.return_value = MagicMock(status_code=200, ok=True, json=lambda: {"results": [], "has_more": False})

        dbs = [
            PageNode(
                id=f"11111111-1111-1111-1111-11111111110{i}",
                title=f"DB{i}",
                node_type="database",
                properties={},
                children=[],
            )
            for i in range(6)
        ]
        linked_blocks = [
            {
                "id": f"22222222-2222-2222-2222-22222222220{i}",
                "type": "child_database",
                "database_id": f"1111111111111111111111111111110{i}",
                "is_linked_database": True,
            }
            for i in range(6)
        ]
        root = PageNode(
            id="00000000-0000-0000-0000-000000000001",
            title="Root",
            node_type="page",
            blocks=linked_blocks,
            children=dbs,
        )

        with self.assertLogs("src.api_enricher", level="INFO") as cm:
            self.enricher.enrich_tree(root)

        logs_joined = "\n".join(cm.output)
        # 個別DB/個別ビューログはINFOに出力されないこと
        self.assertNotIn("Fetching exact schema for database [DB0]", logs_joined)
        self.assertNotIn("Retrieved 1 linked view(s) on [Root]", logs_joined)
        # 集約サマリーは出力されること
        self.assertIn("[API-ENRICH] DB補完完了: 6/6 DB", logs_joined)
        self.assertIn("[API-ENRICH] Linked DBビュー補完完了: 対象=6件", logs_joined)

    @patch("requests.post")
    @patch("requests.get")
    def test_linked_view_source_db_confirmed_and_rebound_via_data_source_id(self, mock_get, mock_post):
        """同名DB等でHTML推測が誤っていても Views API の data_source_id から真のソースDBへ補正・紐付け確定すること"""
        db_a = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        db_b = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        db_ext = "cccccccc-cccc-cccc-cccc-cccccccccccc"
        ds_b = "dddddddd-dddd-dddd-dddd-dddddddddddd"
        ds_ext = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
        lv_block_b = "22222222-2222-2222-2222-222222222222"
        lv_block_ext = "33333333-3333-3333-3333-333333333333"

        def _fake_get(url, headers=None, timeout=15, **kwargs):
            r = MagicMock()
            r.ok = True
            r.status_code = 200
            if "/v1/users" in url:
                r.json.return_value = {"results": [], "has_more": False}
            elif f"/v1/databases/{db_a}" in url or f"/v1/databases/{db_b}" in url:
                r.json.return_value = {"properties": {"Name": {"type": "title"}}}
            elif f"database_id={db_a}" in url:
                r.json.return_value = {"results": [{"id": "va-1"}]}
            elif f"database_id={db_b}" in url:
                r.json.return_value = {"results": [{"id": "vb-1"}]}
            elif f"database_id={lv_block_b}" in url:
                r.json.return_value = {"results": [{"id": "vb-linked"}]}
            elif f"database_id={lv_block_ext}" in url:
                r.json.return_value = {"results": [{"id": "vext-linked"}]}
            elif "/v1/views/va-1" in url:
                r.json.return_value = {"id": "va-1", "name": "All", "type": "table", "data_source_id": "11111111-1111-1111-1111-111111111111", "configuration": {}}
            elif "/v1/views/vb-1" in url:
                r.json.return_value = {"id": "vb-1", "name": "All", "type": "table", "data_source_id": ds_b, "configuration": {}}
            elif "/v1/views/vb-linked" in url:
                r.json.return_value = {"id": "vb-linked", "name": "BoardB", "type": "board", "data_source_id": ds_b, "configuration": {}}
            elif "/v1/views/vext-linked" in url:
                r.json.return_value = {"id": "vext-linked", "name": "ExtView", "type": "table", "data_source_id": ds_ext, "configuration": {}}
            elif f"/v1/data_sources/{ds_ext}" in url:
                r.json.return_value = {"id": ds_ext, "parent": {"type": "database_id", "database_id": db_ext}}
            else:
                r.ok = False
                r.status_code = 404
                r.json.return_value = {}
            return r

        mock_get.side_effect = _fake_get
        mock_post.return_value = MagicMock(status_code=200, ok=True, json=lambda: {"results": [], "has_more": False})

        node_a = PageNode(id=db_a, title="Tasks", node_type="database", properties={}, children=[])
        node_b = PageNode(id=db_b, title="Tasks", node_type="database", properties={}, children=[])
        blk_b = {
            "id": lv_block_b,
            "type": "child_database",
            "database_id": db_a,  # HTML側の誤推測
            "database_title": "Tasks",
            "data_sources": [{"id": db_a, "name": "Tasks"}],
            "is_linked_database": True,
        }
        blk_ext = {
            "id": lv_block_ext,
            "type": "child_database",
            "database_id": db_a,  # HTML側の誤推測（実際はツリー外DB）
            "database_title": "Tasks",
            "data_sources": [{"id": db_a, "name": "Tasks"}],
            "is_linked_database": True,
        }
        root = PageNode(
            id="00000000-0000-0000-0000-000000000001",
            title="Root",
            node_type="page",
            blocks=[blk_b, blk_ext],
            children=[node_a, node_b],
        )

        summary = self.enricher.enrich_tree(root)

        # 1) ツリー内 DB-B への補正（追加 /v1/data_sources 呼び出し不要）
        self.assertEqual(blk_b["database_id"], db_b)
        self.assertEqual(blk_b["data_sources"][0]["id"], db_b)
        self.assertTrue(blk_b["_source_db_confirmed_by_api"])
        self.assertEqual(blk_b["_previous_guessed_database_id"], db_a)
        self.assertEqual(blk_b["views"][0]["data_source_id"], ds_b)
        b_view_names = [v.get("name") for v in node_b.properties.get("views_config", [])]
        a_view_names = [v.get("name") for v in node_a.properties.get("views_config", [])]
        self.assertIn("BoardB", b_view_names)
        self.assertNotIn("BoardB", a_view_names)

        # 2) ツリー外 DB は GET /v1/data_sources/{ds_id} で確定して補正
        self.assertEqual(blk_ext["database_id"], db_ext)
        self.assertEqual(blk_ext["data_sources"][0]["id"], db_ext)
        self.assertTrue(blk_ext["_source_db_confirmed_by_api"])
        self.assertEqual(summary.get("linked_views_rebound"), 2)

    @patch("requests.post")
    @patch("requests.get")
    def test_skip_row_query_skips_database_query_and_preserves_schema_views_users(self, mock_get, mock_post):
        """--enrich-skip-row-query / skip_row_query=True skips POST /query while retaining schema, views, and users."""
        db_id = "11111111-1111-1111-1111-111111111111"

        def _make_resp(status, payload):
            r = MagicMock()
            r.status_code = status
            r.ok = 200 <= status < 300
            r.json.return_value = payload
            r.headers = {}
            r.text = json.dumps(payload)
            return r

        def fake_get(url, headers=None, params=None, timeout=15):
            if url.endswith("/v1/users"):
                return _make_resp(200, {"results": [{"id": "u-1", "name": "User One"}], "has_more": False})
            if url.endswith(f"/v1/databases/{db_id}"):
                return _make_resp(200, {
                    "properties": {
                        "担当者": {"id": "prop_owner", "type": "people", "people": {}},
                        "種別": {"id": "prop_type", "type": "select", "select": {"options": [{"name": "Task"}]}},
                    }
                })
            if f"/v1/views?database_id={db_id}" in url:
                return _make_resp(200, {"results": [{"id": "v-1", "name": "Table", "type": "table"}]})
            if url.endswith("/v1/views/v-1"):
                return _make_resp(200, {"id": "v-1", "name": "Table", "type": "table", "configuration": {}})
            return _make_resp(404, {})

        mock_get.side_effect = fake_get
        enricher = NotionApiEnricher(token="fake_token", skip_row_query=True, max_workers=2)
        db_node = PageNode(
            id=db_id,
            title="Work DB",
            node_type="database",
            properties={},
            children=[
                PageNode(id="r-1", title="Item 1", node_type="database_row", properties={"担当者": "User One"}),
            ],
        )
        root = PageNode(id="root-1", title="Root", node_type="page", children=[db_node])
        summary = enricher.enrich_tree(root)

        self.assertTrue(summary["skip_row_query"])
        self.assertEqual(mock_post.call_count, 0)
        self.assertEqual(summary["databases_enriched"], 1)
        self.assertEqual(summary["views_enriched"], 1)
        self.assertEqual(db_node.properties["schema"]["担当者"]["type"], "people")
        self.assertEqual(db_node.children[0].properties["担当者"]["users"][0]["id"], "u-1")

    @patch("requests.post")
    @patch("requests.get")
    def test_empty_200_views_suppresses_second_direct_view_call(self, mock_get, mock_post):
        """HTTP 200 with empty results from /v1/views?database_id=... suppresses redundant direct /v1/views/{id} call."""
        db_id = "22222222-2222-2222-2222-222222222222"
        called_urls = []

        def _make_resp(status, payload):
            r = MagicMock()
            r.status_code = status
            r.ok = 200 <= status < 300
            r.json.return_value = payload
            r.headers = {}
            r.text = "{}"
            return r

        def fake_get(url, headers=None, params=None, timeout=15):
            called_urls.append((url, params))
            if url.endswith("/v1/users"):
                return _make_resp(200, {"results": [], "has_more": False})
            if url.endswith(f"/v1/databases/{db_id}"):
                return _make_resp(200, {"properties": {"Name": {"id": "title", "type": "title", "title": {}}}})
            if url.endswith("/v1/views"):
                return _make_resp(200, {"results": []})
            return _make_resp(404, {})

        mock_get.side_effect = fake_get
        mock_post.return_value = _make_resp(200, {"results": [], "has_more": False})
        db_node = PageNode(id=db_id, title="Empty Views DB", node_type="database", properties={})
        root = PageNode(id="root-2", title="Root", node_type="page", children=[db_node])
        summary = self.enricher.enrich_tree(root)

        self.assertEqual(summary["views_enriched"], 0)
        direct_view_calls = [u for u, _ in called_urls if f"/v1/views/{db_id}" in u]
        self.assertEqual(direct_view_calls, [])

    @patch("requests.post")
    @patch("requests.get")
    def test_query_uses_filter_properties_and_falls_back_on_400(self, mock_get, mock_post):
        """POST /v1/databases/{id}/query sends filter_properties when eligible and falls back cleanly on HTTP 400."""
        db_id = "33333333-3333-3333-3333-333333333333"
        post_urls_history = []

        def _make_resp(status, payload):
            r = MagicMock()
            r.status_code = status
            r.ok = 200 <= status < 300
            r.json.return_value = payload
            r.headers = {}
            r.text = json.dumps(payload)
            return r

        def fake_get(url, headers=None, params=None, timeout=15):
            if url.endswith("/v1/users"):
                return _make_resp(200, {"results": [{"id": "u-a", "name": "Alice"}], "has_more": False})
            if url.endswith(f"/v1/databases/{db_id}"):
                return _make_resp(200, {
                    "properties": {
                        "Owner": {"id": "prop_owner", "type": "people", "people": {}},
                        "Title": {"id": "title", "type": "title", "title": {}},
                        "Status": {"id": "prop_status", "type": "select", "select": {"options": []}},
                    }
                })
            if url.endswith("/v1/views"):
                return _make_resp(200, {"results": []})
            return _make_resp(404, {})

        def fake_post(url, headers=None, json=None, params=None, timeout=20):
            post_urls_history.append(url)
            if "filter_properties=" in url:
                return _make_resp(400, {"message": "invalid filter_properties"})
            return _make_resp(200, {
                "results": [
                    {
                        "id": "row-page-1",
                        "created_by": {"id": "u-a"},
                        "last_edited_by": {"id": "u-a"},
                        "properties": {
                            "Owner": {"type": "people", "people": [{"id": "u-a", "name": "Alice"}]},
                        },
                    }
                ],
                "has_more": False,
            })

        mock_get.side_effect = fake_get
        mock_post.side_effect = fake_post
        row = PageNode(id="row-page-1", title="Task A", node_type="database_row", properties={"Owner": "Alice"})
        db_node = PageNode(id=db_id, title="Filter Props DB", node_type="database", properties={}, children=[row])
        root = PageNode(id="root-3", title="Root", node_type="page", children=[db_node])
        self.enricher.enrich_tree(root)

        self.assertEqual(len(post_urls_history), 2)
        self.assertIn("filter_properties=prop_owner", post_urls_history[0])
        self.assertNotIn("filter_properties", post_urls_history[1])
        self.assertEqual(row.properties["Owner"]["users"][0]["id"], "u-a")
        self.assertEqual(row.created_by["id"], "u-a")

    @patch("requests.post")
    @patch("requests.get")
    def test_sqlite_cache_persists_and_reuses_across_instances_and_force_refresh(self, mock_get, mock_post):
        """Intermediate SQLite cache serves subsequent runs with zero HTTP requests unless force_refresh_cache=True."""
        db_id = "44444444-4444-4444-4444-444444444444"
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        cache_path = os.path.join(tmpdir.name, "enrich_cache.sqlite")

        def _make_resp(status, payload):
            r = MagicMock()
            r.status_code = status
            r.ok = 200 <= status < 300
            r.json.return_value = payload
            r.headers = {}
            r.text = json.dumps(payload)
            return r

        def fake_get(url, headers=None, params=None, timeout=15):
            if url.endswith("/v1/users"):
                return _make_resp(200, {"results": [{"id": "u-1", "name": "Bob"}], "has_more": False})
            if url.endswith(f"/v1/databases/{db_id}"):
                return _make_resp(200, {"properties": {"Status": {"id": "st", "type": "select", "select": {"options": []}}}})
            if f"/v1/views?database_id={db_id}" in url:
                return _make_resp(200, {"results": [{"id": "v-1", "name": "Board", "type": "board"}]})
            if url.endswith("/v1/views/v-1"):
                return _make_resp(200, {"id": "v-1", "name": "Board", "type": "board", "configuration": {}})
            return _make_resp(404, {})

        mock_get.side_effect = fake_get
        mock_post.return_value = _make_resp(200, {"results": [], "has_more": False})

        # Run 1: populates SQLite cache
        e1 = NotionApiEnricher(token="fake_token", cache_path=cache_path, max_workers=2)
        db1 = PageNode(id=db_id, title="Cached DB", node_type="database", properties={})
        s1 = e1.enrich_tree(PageNode(id="r1", title="Root", node_type="page", children=[db1]))
        self.assertEqual(s1["views_enriched"], 1)
        initial_get_calls = mock_get.call_count
        self.assertGreater(initial_get_calls, 0)

        # Run 2: fresh enricher reads from SQLite cache -> 0 new HTTP requests
        mock_get.reset_mock()
        mock_post.reset_mock()
        e2 = NotionApiEnricher(token="fake_token", cache_path=cache_path, max_workers=2)
        db2 = PageNode(id=db_id, title="Cached DB", node_type="database", properties={})
        s2 = e2.enrich_tree(PageNode(id="r2", title="Root", node_type="page", children=[db2]))
        self.assertEqual(mock_get.call_count, 0)
        self.assertEqual(mock_post.call_count, 0)
        self.assertEqual(s2["properties_mapped"], 1)
        self.assertEqual(s2["views_enriched"], 1)

        # Run 3: force_refresh_cache=True bypasses SQLite cache and hits API again
        e3 = NotionApiEnricher(token="fake_token", cache_path=cache_path, force_refresh_cache=True, max_workers=2)
        db3 = PageNode(id=db_id, title="Cached DB", node_type="database", properties={})
        e3.enrich_tree(PageNode(id="r3", title="Root", node_type="page", children=[db3]))
        self.assertGreater(mock_get.call_count, 0)

    def test_rate_limit_429_retry_after_backoff(self):
        """HTTP 429 on Session triggers Retry-After sleep and succeeds cleanly on subsequent attempt."""
        r429 = MagicMock()
        r429.status_code = 429
        r429.ok = False
        r429.headers = {"Retry-After": "1.5"}
        r429.text = "rate_limited"

        r200 = MagicMock()
        r200.status_code = 200
        r200.ok = True
        r200.headers = {}
        r200.json.return_value = {"results": [], "has_more": False}

        clock = [100.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(sec):
            clock[0] += float(sec) + 0.001

        enricher = NotionApiEnricher(token="fake_token", rate_limit=0)
        sess = enricher._get_session()
        with patch("src.api_enricher.time.monotonic", side_effect=fake_monotonic), \
             patch("src.api_enricher.time.sleep", side_effect=fake_sleep) as mock_sleep, \
             patch.object(sess, "request", side_effect=[r429, r200]) as mock_req:
            resp = enricher._api_request("GET", "https://api.notion.com/v1/users", timeout=15)
        self.assertIsNotNone(resp)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(mock_req.call_count, 2)
        self.assertGreaterEqual(mock_sleep.call_count, 1)
        self.assertGreaterEqual(sum(c[0][0] for c in mock_sleep.call_args_list), 1.5)

    def test_linked_view_parallel_prefetch_emits_progress_logs(self):
        """並列 prefetch 中にサイレント無応答に見えないよう進捗ログが出力されること"""
        enricher = NotionApiEnricher(token="fake_token", max_workers=2)
        db_id = "11111111111111111111111111111111"
        db_node = PageNode(id=db_id, title="Tasks", node_type="database")
        root = PageNode(
            id="00000000000000000000000000000000",
            title="Root",
            node_type="page",
            blocks=[
                {
                    "id": "22222222222222222222222222222222",
                    "type": "child_database",
                    "database_id": db_id,
                    "is_linked_database": True,
                },
                {
                    "id": "33333333333333333333333333333333",
                    "type": "child_database",
                    "database_id": db_id,
                    "is_linked_database": True,
                },
            ],
            children=[db_node],
        )
        summary = {"views_enriched": 0}
        with patch.object(
            enricher,
            "_fetch_views_for_database_id",
            return_value=[{"id": "v-1", "name": "MyView", "type": "table", "configuration": {}}],
        ):
            with self.assertLogs("src.api_enricher", level="INFO") as cm:
                enricher._enrich_linked_database_views(root, {db_id: db_node}, summary)

        logs_joined = "\n".join(cm.output)
        self.assertIn("Starting linked database view lookup for 2 child_database block(s) (unique block(s) to query: 2)", logs_joined)
        self.assertIn("[prefetch 2/2] [API-ENRICH] Linked view lookup progress: 2/2 unique block(s) fetched", logs_joined)


class TestTaskB4WorksheetManager(unittest.TestCase):
    """Task B.4: 人間確認用チェックシート出力＆再読込テスト"""

    def setUp(self):
        self.ws_mgr = WorksheetManager()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.test_csv = os.path.join(self._tmpdir.name, "test_worksheet.csv")
        self.test_json = os.path.join(self._tmpdir.name, "test_worksheet.json")

        # テスト用DBツリー構築
        self.db_node = PageNode(
            id="db-001",
            title="Projects DB",
            node_type="database",
            children=[
                PageNode(
                    id="row_1",
                    title="Project A",
                    node_type="database_row",
                    properties={
                        "ステータス": "進行中",
                        "タグ": "Frontend, Backend",
                        "期日": "2026-12-31",
                    },
                )
            ],
        )
        self.tree = PageNode(id="root", title="Root", node_type="page", children=[self.db_node])

    def test_export_and_import_csv_worksheet(self):
        # 1. チェックシート出力 (CSV)
        self.ws_mgr.export_worksheet(self.tree, self.test_csv)
        self.assertTrue(os.path.exists(self.test_csv))

        with open(self.test_csv, "r", encoding="utf-8-sig") as f:
            content = f.read()

        self.assertIn("Projects DB", content)
        self.assertIn("SECTION: COLUMNS", content)
        self.assertIn("SECTION: VIEWS", content)
        self.assertIn("ステータス", content)

        # 2. 人間によるチェックシート編集のシミュレーション
        # （例: 'タグ' の confirmed_type を 'multi_select' に明示変更）
        edited_content = content.replace(",タグ,multi_select,multi_select,", ",タグ,multi_select,multi_select,")
        with open(self.test_csv, "w", encoding="utf-8-sig") as f:
            f.write(edited_content)

        # 3. チェックシート読込
        imported_data = self.ws_mgr.import_worksheet(self.test_csv)
        self.assertIn("db-001", imported_data)
        self.assertEqual(imported_data["db-001"]["columns"]["タグ"], "multi_select")

        # 4. ツリーへ適用
        stats = self.ws_mgr.apply_worksheet_to_tree(self.tree, imported_data)
        self.assertEqual(stats["databases_updated"], 1)
        self.assertEqual(self.db_node.properties["schema"]["タグ"]["type"], "multi_select")

    def test_export_and_import_json_worksheet(self):
        # 1. チェックシート出力 (JSON)
        self.ws_mgr.export_worksheet(self.tree, self.test_json)
        self.assertTrue(os.path.exists(self.test_json))

        with open(self.test_json, "r", encoding="utf-8") as f:
            data = json.load(f)

        self.assertIn("databases", data)
        self.assertEqual(data["databases"][0]["database_title"], "Projects DB")

        # 2. 読込と適用
        imported_data = self.ws_mgr.import_worksheet(self.test_json)
        stats = self.ws_mgr.apply_worksheet_to_tree(self.tree, imported_data)
        self.assertEqual(stats["databases_updated"], 1)


class TestNotionApiDnsRecovery(unittest.TestCase):
    def test_api_enricher_waits_for_dns_recovery_beyond_max_retries(self):
        import requests as req_lib

        r200 = MagicMock(status_code=200, ok=True, headers={})
        r200.json.return_value = {"results": [], "has_more": False}
        dns_err = req_lib.exceptions.ConnectionError("[Errno 11001] getaddrinfo failed")

        enricher = NotionApiEnricher(token="fake_token", rate_limit=0)
        sess = enricher._get_session()
        with patch("src.api_enricher.time.sleep") as mock_sleep, \
             patch.object(sess, "request", side_effect=[dns_err] * 6 + [r200]) as mock_req:
            resp = enricher._api_request("GET", "https://api.notion.com/v1/users", max_retries=2)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(mock_req.call_count, 7)
        self.assertEqual(mock_sleep.call_count, 6)

    def test_notion_marker_and_inpage_repairer_and_tree_scanner_and_extractor_wait_for_dns(self):
        import requests as req_lib
        from src.notion_marker import NotionMigrationMarker
        from src.inpage_link_repairer import InPageLinkRepairer
        from src.tree_planner import ApiTreeScanner
        from src.extractor import _retry_notion_call
        from src.delta_planner import find_notion_api_updates_since

        dns_err = req_lib.exceptions.ConnectionError("[Errno 11001] getaddrinfo failed")
        r_ok = MagicMock(status_code=200, ok=True, headers={}, text="")
        r_ok.json.return_value = {"results": [{"id": "blk-1"}], "has_more": False}

        with tempfile.TemporaryDirectory() as tmp:
            marker = NotionMigrationMarker("tok", os.path.join(tmp, "marked.json"), rate_limit_delay=0)
            with patch("src.notion_marker.requests.patch", side_effect=[dns_err] * 3 + [r_ok]), \
                 patch("src.notion_marker.time.sleep"):
                ok, bid = marker.mark_page("11111111111111111111111111111111", "https://example.invalid/p/1")
            self.assertTrue(ok)
            self.assertEqual(bid, "blk-1")

        repairer = InPageLinkRepairer(MagicMock(), "tok")
        with patch("src.inpage_link_repairer.requests.get", side_effect=[dns_err] * 3 + [r_ok]), \
             patch("src.inpage_link_repairer.time.sleep"):
            blk = repairer.fetch_notion_block("11111111111111111111111111111111")
        self.assertIsNotNone(blk)

        scanner = ApiTreeScanner("tok", rate_limit=0, max_retries=2)
        with patch("src.tree_planner.requests.request", side_effect=[dns_err] * 5 + [r_ok]), \
             patch("src.tree_planner.time.sleep"):
            res = scanner._request_with_retry("POST", "https://api.notion.com/v1/search", json={})
        self.assertEqual(res.status_code, 200)

        calls = {"n": 0}

        def sdk_fn():
            calls["n"] += 1
            if calls["n"] <= 5:
                raise req_lib.exceptions.ConnectionError("NameResolutionError: getaddrinfo failed")
            return {"id": "p-1"}

        with patch("src.extractor.time.sleep"):
            out = _retry_notion_call(sdk_fn, max_retries=2)
        self.assertEqual(out, {"id": "p-1"})
        self.assertEqual(calls["n"], 6)

        with patch("src.delta_planner.requests.post", side_effect=[dns_err] * 3 + [r_ok]), \
             patch("src.delta_planner.time.sleep"):
            delta_res = find_notion_api_updates_since(
                notion_token="tok",
                since_iso="2026-12-01T00:00:00+00:00",
                prev_snapshot={"nodes": {}},
                root_ids={"11111111111111111111111111111111"},
            )
        self.assertEqual(delta_res.search_api_calls, 1)


if __name__ == "__main__":
    unittest.main()

