import json
import os
import tempfile
import unittest
from unittest.mock import patch

from src.converter import NotionToConfluenceConverter
from src.extractor import PageNode
from src.importer import ConfluenceImporter
from src.registry import load_registry_file, save_registry_file


class TestRegistryScopeAndFallback(unittest.TestCase):
    def test_registry_scope_separation_does_not_pollute_reserved_titles(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            save_registry_file(
                reg_path,
                {
                    "nodes": {
                        "aaaa1111222233334444555566667777": {
                            "notion_id": "aaaa1111222233334444555566667777",
                            "raw_title": "Shared Title",
                            "title": "[P] Shared Title",
                            "confluence_id": "9001",
                            "space_key": "TEST",
                            "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/9001",
                            "node_type": "page",
                        }
                    },
                    "unresolved_references": [],
                    "resolved_references": [],
                },
            )
            with patch("src.importer.ConfluenceClient"):
                imp = ConfluenceImporter(
                    url="https://example.atlassian.net/wiki",
                    username="u@example.com",
                    token="tok",
                    space_key="TEST",
                    registry_path=reg_path,
                )
            self.assertIn("aaaa1111222233334444555566667777", imp.external_migration_map)
            self.assertNotIn("aaaa1111222233334444555566667777", imp.migration_map)
            self.assertNotIn("[P] Shared Title", imp._reserved_titles)

    def test_unresolved_db_view_default_placeholder_vs_fallback_table(self):
        block = {
            "id": "db-ext-1",
            "type": "child_database",
            "is_linked_database": True,
            "database_id": "11112222333344445555666677778888",
            "data_sources": [{"name": "Missing DB", "id": "11112222333344445555666677778888"}],
            "views": [{"name": "Table", "type": "table", "configuration": {}}],
            "fallback_rows": [["ColA", "ColB"], ["Val1", "Val2"]],
        }
        node = PageNode(id="page-1", title="P1", node_type="page", blocks=[block])

        # Default (fallback_db_view_table=False): emits unresolved marker, NO table
        conv_default = NotionToConfluenceConverter()
        conv_default.emit_unresolved_markers = True
        html_default = conv_default.generate_page_content(node)
        self.assertIn("unresolved-start:", html_default)
        self.assertIn("unresolved-end:", html_default)
        self.assertNotIn("<table>", html_default)
        self.assertEqual(len(conv_default.unresolved_references_emitted), 1)

        # Fallback enabled: renders Confluence <table>
        conv_fb = NotionToConfluenceConverter()
        conv_fb.fallback_db_view_table = True
        html_fb = conv_fb.generate_page_content(node)
        self.assertIn("<table>", html_fb)
        self.assertIn("ColA", html_fb)
        self.assertIn("Val2", html_fb)


class TestForwardDynamicViewAndBackwardResolution(unittest.TestCase):
    def test_forward_dynamic_view_creation_on_external_db(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            ext_db_id = "dddd1111222233334444555566667777"
            save_registry_file(
                reg_path,
                {
                    "nodes": {
                        ext_db_id: {
                            "notion_id": ext_db_id,
                            "raw_title": "Project Tasks",
                            "title": "Project Tasks",
                            "confluence_id": "5001",
                            "space_key": "TEST",
                            "url": "https://example.atlassian.net/wiki/spaces/TEST/database/5001",
                            "node_type": "database",
                            "views": {"すべてのデータ": "v-all"},
                            "views_info": [{"id": "v-all", "name": "すべてのデータ", "type": "table"}],
                        }
                    },
                    "unresolved_references": [],
                    "resolved_references": [],
                },
            )

            with patch("src.importer.ConfluenceClient") as mock_cls:
                client = mock_cls.return_value
                client.base_url = "https://example.atlassian.net/wiki"
                client.web_url = "https://example.atlassian.net/wiki"
                client.get_page_by_title.return_value = None
                client.get_pages_by_title.return_value = []
                client.create_page.return_value = {
                    "id": "6001",
                    "title": "Dashboard Page",
                    "_links": {"webui": "/spaces/TEST/pages/6001"},
                }
                client.get_page_by_id.return_value = {"id": "6001", "version": {"number": 1}}
                client.update_page.return_value = {
                    "id": "6001",
                    "title": "Dashboard Page",
                    "_links": {"webui": "/spaces/TEST/pages/6001"},
                }
                client.get_database_views.return_value = [{"id": "v-all", "name": "すべてのデータ", "type": "table"}]
                client.create_database_view.return_value = {"id": "v-board-99", "name": "ボード", "type": "board"}

                imp = ConfluenceImporter(
                    url="https://example.atlassian.net/wiki",
                    username="u@example.com",
                    token="tok",
                    space_key="TEST",
                    page_workers=1,
                    metadata_template="",
                    registry_path=reg_path,
                )
                root = PageNode(
                    id="page-dash",
                    title="Dashboard Page",
                    node_type="page",
                    blocks=[
                        {
                            "id": "view-1",
                            "type": "child_database",
                            "is_linked_database": True,
                            "database_id": ext_db_id,
                            "data_sources": [{"name": "Project Tasks", "id": ext_db_id}],
                            "views": [{"name": "ボード", "type": "board", "configuration": {}}],
                            "_is_unresolved_external_db": True,
                        }
                    ],
                )
                imp.import_tree(root)

                client.create_database_view.assert_called_once()
                # Check that the embedded board view ID was written to the page
                last_update_body = client.update_page.call_args.kwargs.get("body") or client.update_page.call_args[1]["body"]
                self.assertIn("savedViewId=v-board-99", last_update_body)

                # Check registry saved the newly created view on the external DB
                saved_reg = load_registry_file(reg_path)
                self.assertEqual(saved_reg["nodes"][ext_db_id]["views"].get("ボード"), "v-board-99")

    def test_two_run_backward_auto_resolution(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            target_db_nid = "eeee1111222233334444555566667777"
            target_page_nid = "ffff1111222233334444555566667777"

            # --- Run 1: migrate page referencing unmigrated DB view & unmigrated page ---
            stored_pages = {}
            with patch("src.importer.ConfluenceClient") as mock_cls1:
                c1 = mock_cls1.return_value
                c1.base_url = "https://example.atlassian.net/wiki"
                c1.web_url = "https://example.atlassian.net/wiki"
                c1.get_page_by_title.return_value = None
                c1.get_pages_by_title.return_value = []
                c1.get_database_by_title.return_value = None
                c1.create_page.return_value = {
                    "id": "1001",
                    "title": "Run1 Page",
                    "_links": {"webui": "/spaces/TEST/pages/1001"},
                }
                c1.get_page_by_id.side_effect = lambda pid, **kw: stored_pages.get(
                    pid, {"id": pid, "version": {"number": 1}, "title": "Run1 Page"}
                )

                def _update1(**kw):
                    pid = kw["page_id"]
                    stored_pages[pid] = {
                        "id": pid,
                        "title": kw.get("title", "Run1 Page"),
                        "version": {"number": kw.get("current_version", 1) + 1},
                        "body": {"storage": {"value": kw["body"]}},
                        "space": {"key": "TEST"},
                        "_links": {"webui": f"/spaces/TEST/pages/{pid}"},
                    }
                    return stored_pages[pid]

                c1.update_page.side_effect = _update1

                imp1 = ConfluenceImporter(
                    url="https://example.atlassian.net/wiki",
                    username="u@example.com",
                    token="tok",
                    space_key="TEST",
                    page_workers=1,
                    metadata_template="",
                    registry_path=reg_path,
                )
                run1_root = PageNode(
                    id="11111111-1111-1111-1111-111111111111",
                    title="Run1 Page",
                    node_type="page",
                    blocks=[
                        {
                            "id": "linked-1",
                            "type": "child_database",
                            "is_linked_database": True,
                            "database_id": target_db_nid,
                            "data_sources": [{"name": "Later DB", "id": target_db_nid}],
                            "views": [{"name": "Table", "type": "table", "configuration": {}}],
                            "_is_unresolved_external_db": True,
                        },
                        {
                            "type": "paragraph",
                            "paragraph": {
                                "rich_text": [
                                    {
                                        "type": "text",
                                        "plain_text": "Later Page",
                                        "text": {"content": "Later Page", "link": {"url": f"/{target_page_nid}"}},
                                        "href": f"/{target_page_nid}",
                                        "page_id": target_page_nid,
                                        "_is_unresolved_external_page": True,
                                        "annotations": {},
                                    }
                                ]
                            },
                        },
                    ],
                )
                imp1.import_tree(run1_root)

            reg_after_1 = load_registry_file(reg_path)
            self.assertEqual(len(reg_after_1["unresolved_references"]), 2)
            self.assertIn("unresolved-start:", stored_pages["1001"]["body"]["storage"]["value"])

            # --- Run 2: migrate target DB & target page (no Run 1 ZIP!) ---
            with patch("src.importer.ConfluenceClient") as mock_cls2:
                c2 = mock_cls2.return_value
                c2.base_url = "https://example.atlassian.net/wiki"
                c2.web_url = "https://example.atlassian.net/wiki"
                c2.get_page_by_title.return_value = None
                c2.get_pages_by_title.return_value = []
                c2.get_database_by_title.return_value = None
                c2.create_database.return_value = {
                    "id": "2001",
                    "title": "Later DB",
                    "_links": {"webui": "/spaces/TEST/database/2001"},
                }
                c2.get_database_columns.return_value = []
                c2.get_database_entries.return_value = []
                c2.get_database_views.return_value = [{"id": "v-later-1", "name": "すべてのデータ", "type": "table"}]
                c2.create_page.side_effect = lambda **kw: {
                    "id": "2002" if kw.get("title") == "Later Page" else "2000",
                    "title": kw.get("title", ""),
                    "_links": {"webui": "/spaces/TEST/pages/2002"},
                }
                c2.get_page_by_id.side_effect = lambda pid, **kw: stored_pages.get(
                    pid, {"id": pid, "version": {"number": 1}, "title": "Later Page"}
                )

                def _update2(**kw):
                    pid = kw["page_id"]
                    stored_pages[pid] = {
                        "id": pid,
                        "title": kw.get("title", ""),
                        "version": {"number": kw.get("current_version", 1) + 1},
                        "body": {"storage": {"value": kw["body"]}},
                        "space": {"key": "TEST"},
                        "_links": {"webui": f"/spaces/TEST/pages/{pid}"},
                    }
                    return stored_pages[pid]

                c2.update_page.side_effect = _update2

                imp2 = ConfluenceImporter(
                    url="https://example.atlassian.net/wiki",
                    username="u@example.com",
                    token="tok",
                    space_key="TEST",
                    page_workers=1,
                    metadata_template="",
                    registry_path=reg_path,
                )
                run2_root = PageNode(
                    id="22222222-2222-2222-2222-222222222222",
                    title="Run2 Root",
                    node_type="page",
                    children=[
                        PageNode(
                            id=target_db_nid,
                            title="Later DB",
                            node_type="database",
                            properties={"Name": {"type": "title"}},
                        ),
                        PageNode(
                            id=target_page_nid,
                            title="Later Page",
                            node_type="page",
                            blocks=[],
                        ),
                    ],
                )
                imp2.import_tree(run2_root)

            # Past Run 1 page (1001) should now have resolved DB smart link & <ac:link> and no unresolved markers!
            updated_run1_html = stored_pages["1001"]["body"]["storage"]["value"]
            self.assertNotIn("unresolved-start:", updated_run1_html)
            self.assertIn("/spaces/TEST/database/2001", updated_run1_html)
            self.assertIn('ri:content-title="Later Page"', updated_run1_html)

            reg_after_2 = load_registry_file(reg_path)
            self.assertEqual(len(reg_after_2["unresolved_references"]), 0)
            self.assertEqual(len(reg_after_2["resolved_references"]), 2)

    def test_registry_lock_blocks_active_pid_and_cleans_stale_lock(self):
        """RegistryLock が生存PIDのロックを拒否し、死んだPIDの古いロックを自動掃除して解放すること。"""
        from src.registry import RegistryLock, RegistryLockError

        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "reg.json")
            lock_path = f"{os.path.abspath(reg_path)}.lock"

            # 1. 別プロセス（生存PID扱い）がロック保持中の場合は RegistryLockError で即時拒否
            with open(lock_path, "w", encoding="utf-8") as f:
                json.dump({"pid": 999999, "started_at": "2026-12-09T00:00:00Z"}, f)
            with patch("src.registry._is_pid_alive", return_value=True):
                with self.assertRaises(RegistryLockError):
                    RegistryLock(reg_path).acquire()
            self.assertTrue(os.path.exists(lock_path))

            # 2. 死んだPIDの古いロックファイルは自動削除してロック取得できること
            with patch("src.registry._is_pid_alive", return_value=False):
                lock = RegistryLock(reg_path)
                lock.acquire()
                try:
                    self.assertTrue(os.path.exists(lock_path))
                finally:
                    lock.release()
            self.assertFalse(os.path.exists(lock_path))

    def test_cross_zip_duplicate_db_title_in_registry_resolves_unique_suffix(self):
        """別ZIPから移行済みの同名DBがregistryに存在する場合、CQLで見つからなくても (2) 採番で衝突回避すること。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            save_registry_file(
                reg_path,
                {
                    "nodes": {
                        "11111111111111111111111111111111": {
                            "notion_id": "11111111111111111111111111111111",
                            "raw_title": "Shared DB",
                            "title": "Shared DB",
                            "confluence_id": "conf-db-1",
                            "space_key": "TEST",
                            "url": "https://example.atlassian.net/wiki/spaces/TEST/database/conf-db-1",
                            "node_type": "database",
                        }
                    },
                    "unresolved_references": [],
                    "resolved_references": [],
                },
            )
            with patch("src.importer.ConfluenceClient") as mock_cli_cls:
                mock_cli = mock_cli_cls.return_value
                mock_cli.web_url = "https://example.atlassian.net/wiki"
                mock_cli.get_page_by_title.return_value = None
                mock_cli.get_database_by_title.return_value = None
                imp = ConfluenceImporter(
                    url="https://example.atlassian.net/wiki",
                    username="u@example.com",
                    token="tok",
                    space_key="TEST",
                    registry_path=reg_path,
                )
                resolved_title, existing = imp._resolve_unique_page_title(
                    base_title="Shared DB",
                    notion_node_id="22222222-2222-2222-2222-222222222222",
                    allow_existing_overwrite=True,
                    is_database=True,
                )
                self.assertEqual(resolved_title, "Shared DB (2)")
                self.assertIsNone(existing)

    def test_backward_resolve_scope_current_run_skips_external_and_cleans_stale_markers(self):
        """backward_resolve_scope='current_run' 指定時、今回migration_map宛てのみ処理し、external宛てを呼ばず、消失済みマーカーを掃除すること。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            cur_target_id = "aaaa1111222233334444555566667777"
            ext_target_id = "bbbb1111222233334444555566667777"
            stale_target_id = "cccc1111222233334444555566667777"

            save_registry_file(
                reg_path,
                {
                    "nodes": {
                        ext_target_id: {
                            "notion_id": ext_target_id,
                            "raw_title": "External Already Migrated",
                            "title": "External Already Migrated",
                            "confluence_id": "9002",
                            "space_key": "TEST",
                            "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/9002",
                            "node_type": "page",
                        }
                    },
                    "unresolved_references": [
                        {
                            "id": "u-cur-1",
                            "marker_id": "u-cur-1",
                            "ref_type": "link_to_page",
                            "source_confluence_id": "conf-101",
                            "source_notion_id": "11111111111111111111111111111111",
                            "target_notion_id": cur_target_id,
                            "target_raw_title": "Cur Target",
                            "link_label": "Cur Target",
                        },
                        {
                            "id": "u-ext-2",
                            "marker_id": "u-ext-2",
                            "ref_type": "link_to_page",
                            "source_confluence_id": "conf-102",
                            "source_notion_id": "22222222222222222222222222222222",
                            "target_notion_id": ext_target_id,
                            "target_raw_title": "External Already Migrated",
                            "link_label": "External Already Migrated",
                        },
                        {
                            "id": "u-stale-3",
                            "marker_id": "u-stale-3",
                            "ref_type": "link_to_page",
                            "source_confluence_id": "conf-103",
                            "source_notion_id": "33333333333333333333333333333333",
                            "target_notion_id": stale_target_id,
                            "target_raw_title": "Stale Target",
                            "link_label": "Stale Target",
                        },
                    ],
                    "resolved_references": [],
                },
            )

            with patch("src.importer.ConfluenceClient") as mock_cli_cls:
                mock_cli = mock_cli_cls.return_value
                mock_cli.web_url = "https://example.atlassian.net/wiki"
                pages = {
                    "conf-101": {
                        "id": "conf-101",
                        "title": "Past P1",
                        "version": {"number": 1},
                        "space": {"key": "TEST"},
                        "body": {
                            "storage": {
                                "value": (
                                    '<p><ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-start:u-cur-1</ac:parameter></ac:structured-macro>'
                                    '<span>placeholder</span>'
                                    '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-end:u-cur-1</ac:parameter></ac:structured-macro></p>'
                                )
                            }
                        },
                    },
                    "conf-103": {
                        "id": "conf-103",
                        "title": "Past P3 (Already Updated)",
                        "version": {"number": 2},
                        "space": {"key": "TEST"},
                        "body": {"storage": {"value": "<p>No marker left here</p>"}},
                    },
                }
                fetched_ids = []

                def _get_page(pid, **kw):
                    fetched_ids.append(pid)
                    return pages.get(pid)

                mock_cli.get_page_by_id.side_effect = _get_page
                mock_cli.update_page.return_value = {"id": "conf-101"}

                imp = ConfluenceImporter(
                    url="https://example.atlassian.net/wiki",
                    username="u@example.com",
                    token="tok",
                    space_key="TEST",
                    page_workers=4,
                    registry_path=reg_path,
                    backward_resolve_scope="current_run",
                )
                imp.migration_map[cur_target_id] = {
                    "notion_id": cur_target_id,
                    "title": "Cur Target",
                    "confluence_id": "8001",
                    "space_key": "TEST",
                    "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/8001",
                    "node_type": "page",
                }
                imp.migration_map[stale_target_id] = {
                    "notion_id": stale_target_id,
                    "title": "Stale Target",
                    "confluence_id": "8003",
                    "space_key": "TEST",
                    "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/8003",
                    "node_type": "page",
                }

                resolved_cnt = imp.resolve_pending_external_references()
                self.assertEqual(resolved_cnt, 1)
                # external_migration_map 宛ての conf-102 には一切 HTTP GET しないこと
                self.assertNotIn("conf-102", fetched_ids)
                self.assertEqual(set(fetched_ids), {"conf-101", "conf-103"})
                mock_cli.update_page.assert_called_once()
                # u-ext-2 は保持され、u-cur-1 は解決済みへ、u-stale-3 は掃除されること
                remaining_ids = [r["id"] for r in imp._registry_data["unresolved_references"]]
                self.assertEqual(remaining_ids, ["u-ext-2"])
                self.assertEqual([r["id"] for r in imp._registry_data["resolved_references"]], ["u-cur-1"])


if __name__ == "__main__":
    unittest.main()
