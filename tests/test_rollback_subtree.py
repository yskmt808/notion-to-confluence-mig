import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.extractor import PageNode
from src.registry import load_registry_file, save_registry_file


class TestRollbackSubtree(unittest.TestCase):
    def _build_tree_and_registry(self, reg_path: str):
        top_id = "00001111222233334444555566667777"
        sub_id = "aaaa1111222233334444555566667777"
        db_id = "bbbb1111222233334444555566667777"
        row_id = "cccc1111222233334444555566667777"

        row_node = PageNode(id=row_id, title="Row 1", node_type="database_row")
        db_node = PageNode(id=db_id, title="Sub DB", node_type="database", children=[row_node])
        sub_node = PageNode(id=sub_id, title="Subtree A", node_type="page", children=[db_node])
        top_node = PageNode(id=top_id, title="Top Page", node_type="page", children=[sub_node])

        save_registry_file(
            reg_path,
            {
                "nodes": {
                    top_id: {
                        "notion_id": top_id,
                        "raw_title": "Top Page",
                        "title": "Top Page",
                        "confluence_id": "1001",
                        "space_key": "TEST",
                        "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/1001",
                        "node_type": "page",
                    },
                    sub_id: {
                        "notion_id": sub_id,
                        "raw_title": "Subtree A",
                        "title": "Subtree A",
                        "confluence_id": "2001",
                        "space_key": "TEST",
                        "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/2001",
                        "node_type": "page",
                    },
                    db_id: {
                        "notion_id": db_id,
                        "raw_title": "Sub DB",
                        "title": "Sub DB",
                        "confluence_id": "3001",
                        "space_key": "TEST",
                        "url": "https://example.atlassian.net/wiki/spaces/TEST/database/3001",
                        "node_type": "database",
                    },
                    f"{db_id}__details": {
                        "notion_id": f"{db_id}__details",
                        "raw_title": "Sub DB - 詳細ページ一覧",
                        "title": "Sub DB - 詳細ページ一覧",
                        "confluence_id": "3002",
                        "space_key": "TEST",
                        "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/3002",
                        "node_type": "page",
                    },
                },
                "unresolved_references": [],
                "resolved_references": [
                    {
                        "id": "u-111111111111",
                        "marker_id": "u-111111111111",
                        "ref_type": "db_view",
                        "source_confluence_id": "1001",
                        "source_notion_id": top_id,
                        "source_title": "Top Page",
                        "target_notion_id": db_id,
                        "target_raw_title": "Sub DB",
                        "resolved_confluence_id": "3001",
                        "resolved_url": "https://example.atlassian.net/wiki/spaces/TEST/database/3001",
                    },
                    {
                        "id": "u-222222222222",
                        "marker_id": "u-222222222222",
                        "ref_type": "link_to_page",
                        "source_confluence_id": "1001",
                        "source_notion_id": top_id,
                        "source_title": "Top Page",
                        "target_notion_id": sub_id,
                        "target_raw_title": "Subtree A",
                        "link_label": "Subtree A",
                        "resolved_confluence_id": "2001",
                        "resolved_url": "https://example.atlassian.net/wiki/spaces/TEST/pages/2001",
                    },
                ],
            },
        )
        return top_node

    def test_rollback_uses_nonscope_token_deletes_resources_and_restores_unresolved_blocks(self):
        import migrate

        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "export.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            reg_path = Path(tmpdir) / "registry.json"
            top_node = self._build_tree_and_registry(str(reg_path))

            mock_extractor = MagicMock()
            mock_extractor.extract_tree.return_value = top_node

            top_storage = (
                '<p>Intro</p>'
                '<ac:structured-macro ac:name="native-embed:database" ac:schema-version="1">'
                '<ac:parameter ac:name="url">https://example.atlassian.net/wiki/spaces/TEST/database/3001?savedViewId=v1</ac:parameter>'
                '</ac:structured-macro>'
                '<p><ac:link ac:card-appearance="inline"><ri:page ri:content-title="Subtree A" />'
                '<ac:link-body>Subtree A</ac:link-body></ac:link></p>'
            )

            created_clients = []

            class _FakeClient:
                def __init__(self, url, username, token, web_url=None):
                    self.url = url
                    self.username = username
                    self.token = token
                    self.web_url = web_url
                    self.deleted_pages = []
                    self.deleted_dbs = []
                    self.delete_order = []
                    self.updated_pages = []
                    created_clients.append(self)

                def delete_page(self, pid):
                    self.deleted_pages.append(pid)
                    self.delete_order.append(pid)
                    return True

                def delete_database(self, did):
                    self.deleted_dbs.append(did)
                    self.delete_order.append(did)
                    return True

                def get_page_by_id(self, pid, expand=None):
                    if pid == "1001":
                        return {
                            "id": "1001",
                            "title": "Top Page",
                            "version": {"number": 3},
                            "space": {"key": "TEST"},
                            "body": {"storage": {"value": top_storage}},
                        }
                    return None

                def update_page(self, **kw):
                    self.updated_pages.append(kw)
                    return {"id": kw["page_id"]}

            with patch("migrate.MultiZipExtractor", return_value=mock_extractor), \
                 patch("src.importer.ConfluenceClient", _FakeClient), \
                 patch("migrate.validate_api_credentials"), \
                 patch.dict(os.environ, {
                     "CONFLUENCE_URL": "https://example.atlassian.net/wiki",
                     "CONFLUENCE_API_URL": "https://api.atlassian.com/ex/confluence/cloud-1",
                     "CONFLUENCE_USERNAME": "nonscope-user",
                     "CONFLUENCE_API_TOKEN": "nonscope-token",
                     "CONFLUENCE_SCOPED_USERNAME": "scoped-user",
                     "CONFLUENCE_SCOPED_API_TOKEN": "scoped-token",
                     "CONFLUENCE_SPACE_KEY": "TEST",
                 }), \
                 patch.object(sys, "argv", [
                     "migrate.py", "--zip", str(zip_path),
                     "--rollback-subtree", "Subtree A",
                     "--registry", str(reg_path),
                 ]):
                migrate.main()

            self.assertEqual(len(created_clients), 1)
            dc = created_clients[0]
            # Must use nonscope token + site URL (not scoped token)
            self.assertEqual(dc.username, "nonscope-user")
            self.assertEqual(dc.token, "nonscope-token")
            self.assertEqual(dc.url, "https://example.atlassian.net/wiki")

            self.assertEqual(dc.deleted_pages, ["3002", "2001"])
            self.assertEqual(dc.deleted_dbs, ["3001"])
            self.assertEqual(dc.delete_order, ["3002", "3001", "2001"])

            # Top Page (1001) should have both resolved blocks reverted to unresolved markers
            self.assertEqual(len(dc.updated_pages), 1)
            reverted_body = dc.updated_pages[0]["body"]
            self.assertIn("unresolved-start:u-111111111111", reverted_body)
            self.assertIn("unresolved-end:u-111111111111", reverted_body)
            self.assertIn("unresolved-start:u-222222222222", reverted_body)
            self.assertIn("unresolved-end:u-222222222222", reverted_body)
            self.assertNotIn("native-embed:database", reverted_body)
            self.assertNotIn('ri:content-title="Subtree A"', reverted_body)

            # Registry updated: deleted nodes removed, resolved_references moved back to unresolved_references
            reg_after = load_registry_file(str(reg_path))
            self.assertIn("00001111222233334444555566667777", reg_after["nodes"])
            self.assertNotIn("aaaa1111222233334444555566667777", reg_after["nodes"])
            self.assertNotIn("bbbb1111222233334444555566667777", reg_after["nodes"])
            self.assertEqual(len(reg_after["resolved_references"]), 0)
            self.assertEqual(len(reg_after["unresolved_references"]), 2)

    def test_rollback_dry_run_makes_no_changes(self):
        import migrate

        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "export.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            reg_path = Path(tmpdir) / "registry.json"
            top_node = self._build_tree_and_registry(str(reg_path))

            mock_extractor = MagicMock()
            mock_extractor.extract_tree.return_value = top_node

            with patch("migrate.MultiZipExtractor", return_value=mock_extractor), \
                 patch.object(sys, "argv", [
                     "migrate.py", "--zip", str(zip_path),
                     "--rollback-subtree", "Subtree A",
                     "--registry", str(reg_path),
                     "--dry-run",
                 ]):
                migrate.main()

            reg_after = load_registry_file(str(reg_path))
            self.assertIn("aaaa1111222233334444555566667777", reg_after["nodes"])
            self.assertEqual(len(reg_after["resolved_references"]), 2)

    def test_rollback_subtree_skips_enrich_via_api(self):
        """--rollback-subtree 指定時は --enrich-via-api が付いていても NotionApiEnricher や NOTION_TOKEN 検証を実行しないこと"""
        import migrate

        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "export.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            reg_path = Path(tmpdir) / "registry.json"
            top_node = self._build_tree_and_registry(str(reg_path))

            mock_extractor = MagicMock()
            mock_extractor.extract_tree.return_value = top_node

            with patch("migrate.MultiZipExtractor", return_value=mock_extractor), \
                 patch("migrate.NotionApiEnricher") as mock_enricher_cls, \
                 patch.dict("os.environ", {}, clear=True), \
                 patch.object(sys, "argv", [
                     "migrate.py", "--zip", str(zip_path),
                     "--rollback-subtree", "Subtree A",
                     "--registry", str(reg_path),
                     "--enrich-via-api",
                     "--dry-run",
                 ]):
                migrate.main()

            mock_enricher_cls.assert_not_called()

    def test_rollback_subtree_includes_pass1_nodes_from_checkpoint(self):
        """中断等で registry 未反映の Pass 1 完了ノードも --checkpoint から補完して削除・クリーンアップすること"""
        import json
        import migrate

        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "export.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            reg_path = Path(tmpdir) / "registry.json"
            cp_path = Path(tmpdir) / "migration_checkpoint.json"
            top_node = self._build_tree_and_registry(str(reg_path))

            # Subtree A (aaaa...) と Sub DB (bbbb...) を registry から消し、中断直後の checkpoint にだけ残った状態を模擬
            reg_data = load_registry_file(str(reg_path), default_space_key="TEST")
            reg_data["nodes"].pop("aaaa1111222233334444555566667777", None)
            reg_data["nodes"].pop("bbbb1111222233334444555566667777", None)
            save_registry_file(str(reg_path), reg_data)

            cp_payload = {
                "space_key": "TEST",
                "nodes": {
                    "aaaa1111-2222-3333-4444-555566667777": {
                        "notion_id": "aaaa1111-2222-3333-4444-555566667777",
                        "confluence_id": "cp-page-a",
                        "title": "Subtree A",
                        "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/cp-page-a",
                        "node_type": "page",
                        "pass1_done": True,
                    },
                    "bbbb1111-2222-3333-4444-555566667777": {
                        "notion_id": "bbbb1111-2222-3333-4444-555566667777",
                        "confluence_id": "cp-db-a1",
                        "title": "Sub DB",
                        "url": "https://example.atlassian.net/wiki/spaces/TEST/database/cp-db-a1",
                        "node_type": "database",
                        "pass1_done": True,
                    },
                },
            }
            cp_path.write_text(json.dumps(cp_payload), encoding="utf-8")

            mock_extractor = MagicMock()
            mock_extractor.extract_tree.return_value = top_node

            with patch("migrate.MultiZipExtractor", return_value=mock_extractor), \
                 patch("src.importer.ConfluenceClient") as mock_client_cls, \
                 patch.dict("os.environ", {
                     "CONFLUENCE_URL": "https://example.atlassian.net/wiki",
                     "CONFLUENCE_USERNAME": "u@example.com",
                     "CONFLUENCE_API_TOKEN": "tok",
                     "CONFLUENCE_SPACE_KEY": "TEST",
                 }), \
                 patch.object(sys, "argv", [
                     "migrate.py", "--zip", str(zip_path),
                     "--rollback-subtree", "Subtree A",
                     "--registry", str(reg_path),
                     "--checkpoint", str(cp_path),
                 ]):
                mock_client = mock_client_cls.return_value
                mock_client.delete_page.return_value = True
                mock_client.delete_database.return_value = True
                mock_client.get_page_by_id.return_value = {"id": "p-top", "title": "Top", "version": {"number": 1}, "body": {"storage": {"value": ""}}}
                migrate.main()

            mock_client.delete_database.assert_called_once_with("cp-db-a1")
            mock_client.delete_page.assert_any_call("cp-page-a")
            cp_after = json.loads(cp_path.read_text(encoding="utf-8"))
            self.assertEqual(cp_after["nodes"], {})

    def test_rollback_subtree_includes_shell_created_nodes_from_checkpoint(self):
        """shell_created のみ（pass1_done=False）で中断されたページ・集約詳細枠も checkpoint から補完削除し stats を更新すること"""
        import json
        import migrate

        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "export.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            reg_path = Path(tmpdir) / "registry.json"
            cp_path = Path(tmpdir) / "migration_checkpoint.json"
            top_node = self._build_tree_and_registry(str(reg_path))

            reg_data = load_registry_file(str(reg_path), default_space_key="TEST")
            reg_data["nodes"].pop("bbbb1111222233334444555566667777__details", None)
            reg_data["nodes"].pop("aaaa1111222233334444555566667777", None)
            save_registry_file(str(reg_path), reg_data)

            cp_payload = {
                "space_key": "TEST",
                "stats": {
                    "total_recorded_nodes": 2,
                    "shell_created": 2,
                    "pass1_completed": 0,
                    "pass2_completed": 0,
                },
                "nodes": {
                    "aaaa1111-2222-3333-4444-555566667777": {
                        "notion_id": "aaaa1111-2222-3333-4444-555566667777",
                        "confluence_id": "cp-shell-a",
                        "title": "Subtree A",
                        "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/cp-shell-a",
                        "node_type": "page",
                        "shell_created": True,
                        "pass1_done": False,
                    },
                    "bbbb1111-2222-3333-4444-555566667777__details": {
                        "notion_id": "bbbb1111-2222-3333-4444-555566667777__details",
                        "confluence_id": "cp-shell-agg",
                        "title": "Sub DB - 詳細ページ一覧",
                        "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/cp-shell-agg",
                        "node_type": "page",
                        "shell_created": True,
                        "pass1_done": False,
                    },
                },
            }
            cp_path.write_text(json.dumps(cp_payload), encoding="utf-8")

            mock_extractor = MagicMock()
            mock_extractor.extract_tree.return_value = top_node

            with patch("migrate.MultiZipExtractor", return_value=mock_extractor), \
                 patch("src.importer.ConfluenceClient") as mock_client_cls, \
                 patch.dict("os.environ", {
                     "CONFLUENCE_URL": "https://example.atlassian.net/wiki",
                     "CONFLUENCE_USERNAME": "u@example.com",
                     "CONFLUENCE_API_TOKEN": "tok",
                     "CONFLUENCE_SPACE_KEY": "TEST",
                 }), \
                 patch.object(sys, "argv", [
                     "migrate.py", "--zip", str(zip_path),
                     "--rollback-subtree", "Subtree A",
                     "--registry", str(reg_path),
                     "--checkpoint", str(cp_path),
                 ]):
                mock_client = mock_client_cls.return_value
                mock_client.delete_page.return_value = True
                mock_client.delete_database.return_value = True
                mock_client.get_page_by_id.return_value = {"id": "p-top", "title": "Top", "version": {"number": 1}, "body": {"storage": {"value": ""}}}
                migrate.main()

            mock_client.delete_page.assert_any_call("cp-shell-a")
            mock_client.delete_page.assert_any_call("cp-shell-agg")
            cp_after = json.loads(cp_path.read_text(encoding="utf-8"))
            self.assertEqual(cp_after["nodes"], {})
            self.assertEqual(cp_after["stats"]["shell_created"], 0)

    def test_rollback_subtree_cleans_extra_checkpoint_paths(self):
        """extra_checkpoint_paths 指定時、分割バッチ用チェックポイントからも削除ノードのみ除去されること"""
        import json
        from src.rollback import rollback_subtree_migration

        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = Path(tmpdir) / "registry.json"
            cp_main = Path(tmpdir) / "grp_checkpoint.json"
            cp_batch = Path(tmpdir) / "grp_checkpoint_pre_batch001.json"
            top_node = self._build_tree_and_registry(str(reg_path))
            sub_node = top_node.children[0]

            # reg から Sub DB を消しておき、cp_batch からの補完削除・掃除を検証する
            reg_data = load_registry_file(str(reg_path), default_space_key="TEST")
            reg_data["nodes"].pop("bbbb1111222233334444555566667777", None)
            save_registry_file(str(reg_path), reg_data)

            cp_main.write_text(
                json.dumps({
                    "space_key": "TEST",
                    "nodes": {
                        "00001111-2222-3333-4444-555566667777": {
                            "notion_id": "00001111-2222-3333-4444-555566667777",
                            "confluence_id": "1001",
                            "title": "Top Page",
                            "node_type": "page",
                            "pass1_done": True,
                            "pass2_done": True,
                        },
                        "aaaa1111-2222-3333-4444-555566667777": {
                            "notion_id": "aaaa1111-2222-3333-4444-555566667777",
                            "confluence_id": "2001",
                            "title": "Subtree A",
                            "node_type": "page",
                            "pass1_done": True,
                        },
                    },
                }),
                encoding="utf-8",
            )
            cp_batch.write_text(
                json.dumps({
                    "space_key": "TEST",
                    "stats": {"total_recorded_nodes": 2, "shell_created": 0, "pass1_completed": 2, "pass2_completed": 1},
                    "nodes": {
                        "00001111-2222-3333-4444-555566667777": {
                            "notion_id": "00001111-2222-3333-4444-555566667777",
                            "confluence_id": "1001",
                            "title": "Top Page",
                            "node_type": "page",
                            "pass1_done": True,
                            "pass2_done": True,
                        },
                        "bbbb1111-2222-3333-4444-555566667777": {
                            "notion_id": "bbbb1111-2222-3333-4444-555566667777",
                            "confluence_id": "cp-db-3001",
                            "title": "Sub DB",
                            "node_type": "database",
                            "pass1_done": True,
                        },
                    },
                }),
                encoding="utf-8",
            )

            mock_client = MagicMock()
            mock_client.delete_page.return_value = True
            mock_client.delete_database.return_value = True
            mock_client.get_page_by_id.return_value = {"id": "1001", "title": "Top Page", "version": {"number": 1}, "body": {"storage": {"value": ""}}}

            res = rollback_subtree_migration(
                target_node=sub_node,
                registry_path=str(reg_path),
                delete_client=mock_client,
                space_key="TEST",
                parent_node=top_node,
                dry_run=False,
                checkpoint_path=str(cp_main),
                extra_checkpoint_paths=[str(cp_batch)],
            )
            mock_client.delete_database.assert_any_call("cp-db-3001")
            self.assertEqual(len(res["cleaned_checkpoints"]), 2)
            cp_main_after = json.loads(cp_main.read_text(encoding="utf-8"))
            cp_batch_after = json.loads(cp_batch.read_text(encoding="utf-8"))
            self.assertEqual(list(cp_main_after["nodes"].keys()), ["00001111-2222-3333-4444-555566667777"])
            self.assertEqual(list(cp_batch_after["nodes"].keys()), ["00001111-2222-3333-4444-555566667777"])
            self.assertEqual(cp_batch_after["stats"]["total_recorded_nodes"], 1)

    def test_replace_resolved_in_storage_preserves_ac_layout_across_multiple_db_macros(self):
        """先頭の別DBマクロから </ac:layout> を跨いで対象DBマクロまで呑み込まないこと"""
        from src.rollback import _check_storage_xml, _replace_resolved_in_storage

        body = (
            '<ac:layout>'
            '<ac:layout-section ac:type="single">'
            '<ac:layout-cell>'
            '<ac:structured-macro ac:name="native-embed:database" ac:schema-version="1">'
            '<ac:parameter ac:name="url">https://example.atlassian.net/wiki/spaces/TEST/database/9999?view=1</ac:parameter>'
            '</ac:structured-macro>'
            '</ac:layout-cell>'
            '</ac:layout-section>'
            '</ac:layout>'
            '<ac:structured-macro ac:name="native-embed:database" ac:schema-version="1">'
            '<ac:parameter ac:name="url">https://example.atlassian.net/wiki/spaces/TEST/database/3001?savedViewId=v1</ac:parameter>'
            '</ac:structured-macro>'
        )
        ref = {
            "id": "u-db-3001",
            "marker_id": "u-db-3001",
            "ref_type": "db_view",
            "target_notion_id": "bbbb1111222233334444555566667777",
            "target_raw_title": "Sub DB",
            "resolved_url": "https://example.atlassian.net/wiki/spaces/TEST/database/3001",
        }
        updated, changed = _replace_resolved_in_storage(
            body,
            ref,
            deleted_titles={"Sub DB"},
            deleted_urls={"https://example.atlassian.net/wiki/spaces/TEST/database/3001"},
        )
        self.assertTrue(changed)
        self.assertIsNone(_check_storage_xml(updated))
        self.assertIn("database/9999", updated)
        self.assertIn("</ac:layout>", updated)
        self.assertIn("unresolved-start:u-db-3001", updated)
        self.assertNotIn("database/3001", updated)

    def test_replace_resolved_in_storage_preserves_surrounding_p_tags_and_uses_inline_placeholder(self):
        """<p> 内のインラインリンク置換で <p>/</p> の片方だけ削らず、ブロック note マクロも混入させないこと"""
        from src.rollback import _check_storage_xml, _replace_resolved_in_storage

        body = (
            '<ac:layout><ac:layout-section ac:type="single"><ac:layout-cell>'
            '<p>参照: <ac:link><ri:page ri:content-title="Subtree A" />'
            '<ac:link-body>Subtree A</ac:link-body></ac:link> を確認</p>'
            '<p>関連DB: <a href="https://example.atlassian.net/wiki/spaces/TEST/database/30010">別DB</a> '
            'と <a href="https://example.atlassian.net/wiki/spaces/TEST/database/3001?view=2">対象DB</a> です</p>'
            '<p local-id="p-standalone"><ac:link><ri:page ri:content-title="Standalone B" />'
            '<ac:link-body>Standalone B</ac:link-body></ac:link></p>'
            '</ac:layout-cell></ac:layout-section></ac:layout>'
        )

        ref_inline_page = {
            "id": "u-inline-page",
            "marker_id": "u-inline-page",
            "ref_type": "link_to_page",
            "target_notion_id": "aaaa1111222233334444555566667777",
            "target_raw_title": "Subtree A",
        }
        updated, changed = _replace_resolved_in_storage(body, ref_inline_page, {"Subtree A"}, set())
        self.assertTrue(changed)
        self.assertIsNone(_check_storage_xml(updated))
        self.assertIn("<p>参照: ", updated)
        self.assertIn(" を確認</p>", updated)
        self.assertNotIn('ac:name="note"', updated)

        ref_inline_db = {
            "id": "u-inline-db",
            "marker_id": "u-inline-db",
            "ref_type": "db_view",
            "target_notion_id": "bbbb1111222233334444555566667777",
            "target_raw_title": "対象DB",
            "resolved_url": "https://example.atlassian.net/wiki/spaces/TEST/database/3001",
        }
        updated, changed = _replace_resolved_in_storage(updated, ref_inline_db, {"対象DB"}, set())
        self.assertTrue(changed)
        self.assertIsNone(_check_storage_xml(updated))
        # /database/30010 は誤一致せず保持され、/database/3001 のみ置換されること
        self.assertIn("database/30010", updated)
        self.assertNotIn("database/3001?view=2", updated)
        self.assertIn(" です</p>", updated)
        self.assertNotIn('ac:name="note"', updated)

        ref_standalone_page = {
            "id": "u-standalone-page",
            "marker_id": "u-standalone-page",
            "ref_type": "link_to_page",
            "target_notion_id": "cccc1111222233334444555566667777",
            "target_raw_title": "Standalone B",
        }
        updated, changed = _replace_resolved_in_storage(updated, ref_standalone_page, {"Standalone B"}, set())
        self.assertTrue(changed)
        self.assertIsNone(_check_storage_xml(updated))
        self.assertNotIn('local-id="p-standalone"', updated)
        self.assertIn('ac:name="note"', updated)

    def test_revert_resolved_references_skips_unsafe_xml_replacement(self):
        """置換後XMLが不正になった場合は update_page を呼ばずスキップすること"""
        from src.rollback import revert_resolved_references_in_registry

        reg_data = {
            "nodes": {
                "tgt1": {"notion_id": "tgt1", "confluence_id": "2001", "title": "Subtree A", "url": "https://x/pages/2001"},
            },
            "resolved_references": [
                {
                    "id": "u-bad",
                    "marker_id": "u-bad",
                    "ref_type": "link_to_page",
                    "source_confluence_id": "1001",
                    "target_notion_id": "tgt1",
                    "target_raw_title": "Subtree A",
                    "resolved_confluence_id": "2001",
                }
            ],
            "unresolved_references": [],
        }
        mock_client = MagicMock()
        mock_client.get_page_by_id.return_value = {
            "id": "1001",
            "title": "詳細ページ一覧",
            "version": {"number": 2},
            "space": {"key": "TEST"},
            "body": {"storage": {"value": "<ac:layout><p>ok</p></ac:layout>"}},
        }
        with patch("src.rollback._replace_resolved_in_storage", return_value=("<ac:layout><p>broken", True)):
            res = revert_resolved_references_in_registry(
                reg_data=reg_data,
                rollback_nids={"tgt1"},
                deleted_conf_ids={"2001"},
                confluence_client=mock_client,
                default_space_key="TEST",
            )
        mock_client.update_page.assert_not_called()
        self.assertEqual(res["reverted_references"], 0)


if __name__ == "__main__":
    unittest.main()
