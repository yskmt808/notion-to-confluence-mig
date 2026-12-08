import os
import tempfile
import unittest
from unittest.mock import patch

from src.extractor import PageNode, count_migratable_nodes
from src.importer import ConfluenceImporter
from src.registry import load_registry_file, save_registry_file
from src.verifier import MigrationVerifier


class TestOnlyUnmigrated(unittest.TestCase):
    def test_count_and_stats_exclude_migrated_nodes(self):
        import migrate

        top_id = "00001111222233334444555566667777"
        sub_a_id = "aaaa1111222233334444555566667777"
        sub_b_id = "bbbb1111222233334444555566667777"
        b1_id = "cccc1111222233334444555566667777"

        tree = PageNode(
            id=top_id,
            title="Top",
            node_type="page",
            children=[
                PageNode(id=sub_a_id, title="Sub A", node_type="page"),
                PageNode(id=sub_b_id, title="Sub B", node_type="page", children=[
                    PageNode(id=b1_id, title="B1", node_type="page"),
                ]),
            ],
        )

        self.assertEqual(count_migratable_nodes(tree, skip_notion_ids={top_id, sub_a_id}), 2)
        stats = migrate.collect_tree_stats(tree, skip_notion_ids={top_id, sub_a_id})
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["pages"], 2)

    def test_only_unmigrated_skips_existing_creates_remaining_and_resolves_links(self):
        top_id = "00001111222233334444555566667777"
        sub_a_id = "aaaa1111222233334444555566667777"
        sub_b_id = "bbbb1111222233334444555566667777"
        b1_id = "cccc1111222233334444555566667777"

        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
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
                        sub_a_id: {
                            "notion_id": sub_a_id,
                            "raw_title": "Subtree A",
                            "title": "Subtree A",
                            "confluence_id": "2001",
                            "space_key": "TEST",
                            "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/2001",
                            "node_type": "page",
                        },
                    },
                    "unresolved_references": [
                        {
                            "id": "u-bbbbbbbbbbbb",
                            "marker_id": "u-bbbbbbbbbbbb",
                            "ref_type": "link_to_page",
                            "source_confluence_id": "1001",
                            "source_notion_id": top_id,
                            "source_title": "Top Page",
                            "target_notion_id": sub_b_id,
                            "target_raw_title": "Subtree B",
                            "link_label": "Subtree B",
                        }
                    ],
                    "resolved_references": [],
                },
            )

            stored_pages = {
                "1001": {
                    "id": "1001",
                    "title": "Top Page",
                    "version": {"number": 1},
                    "space": {"key": "TEST"},
                    "body": {
                        "storage": {
                            "value": (
                                '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-start:u-bbbbbbbbbbbb</ac:parameter></ac:structured-macro>'
                                '<ac:structured-macro ac:name="note"><ac:rich-text-body><p>missing</p></ac:rich-text-body></ac:structured-macro>'
                                '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-end:u-bbbbbbbbbbbb</ac:parameter></ac:structured-macro>'
                            )
                        }
                    },
                }
            }
            created_titles = []

            with patch("src.importer.ConfluenceClient") as mock_cls:
                client = mock_cls.return_value
                client.base_url = "https://example.atlassian.net/wiki"
                client.web_url = "https://example.atlassian.net/wiki"
                client.get_page_by_title.return_value = None
                client.get_pages_by_title.return_value = []
                counter = {"n": 3000}

                def _create_page(**kw):
                    counter["n"] += 1
                    pid = str(counter["n"])
                    created_titles.append((kw.get("title"), kw.get("parent_id")))
                    stored_pages[pid] = {
                        "id": pid,
                        "title": kw.get("title", ""),
                        "version": {"number": 1},
                        "space": {"key": "TEST"},
                        "body": {"storage": {"value": kw.get("body", "")}},
                        "_links": {"webui": f"/spaces/TEST/pages/{pid}"},
                    }
                    return {"id": pid, "title": kw.get("title", ""), "_links": {"webui": f"/spaces/TEST/pages/{pid}"}}

                client.create_page.side_effect = _create_page
                client.get_page_by_id.side_effect = lambda pid, **kw: stored_pages.get(str(pid))

                def _update_page(**kw):
                    pid = str(kw["page_id"])
                    stored_pages[pid] = {
                        "id": pid,
                        "title": kw.get("title", ""),
                        "version": {"number": kw.get("current_version", 1) + 1},
                        "space": {"key": "TEST"},
                        "body": {"storage": {"value": kw.get("body", "")}},
                        "_links": {"webui": f"/spaces/TEST/pages/{pid}"},
                    }
                    return stored_pages[pid]

                client.update_page.side_effect = _update_page

                imp = ConfluenceImporter(
                    url="https://example.atlassian.net/wiki",
                    username="u@example.com",
                    token="tok",
                    space_key="TEST",
                    page_workers=1,
                    metadata_template="",
                    registry_path=reg_path,
                    only_unmigrated=True,
                )

                tree = PageNode(
                    id=top_id,
                    title="Top Page",
                    node_type="page",
                    children=[
                        PageNode(id=sub_a_id, title="Subtree A", node_type="page"),
                        PageNode(id=sub_b_id, title="Subtree B", node_type="page", children=[
                            PageNode(id=b1_id, title="B1", node_type="page"),
                        ]),
                    ],
                )
                mapping = imp.import_tree(tree)

            # Only Subtree B (under Top Page 1001) and B1 (under Subtree B) were created!
            self.assertEqual([t for t, _ in created_titles], ["Subtree B", "B1"])
            self.assertEqual(created_titles[0][1], "1001")
            self.assertNotIn(top_id, mapping)
            self.assertNotIn(sub_a_id, mapping)
            self.assertIn(sub_b_id, mapping)
            self.assertIn(b1_id, mapping)

            # Top Page (1001) backward-resolved its unresolved marker to Subtree B!
            self.assertIn('ri:content-title="Subtree B"', stored_pages["1001"]["body"]["storage"]["value"])
            self.assertNotIn("unresolved-start:", stored_pages["1001"]["body"]["storage"]["value"])

            reg_after = load_registry_file(reg_path)
            self.assertIn(sub_b_id, reg_after["nodes"])
            self.assertIn(b1_id, reg_after["nodes"])
            self.assertEqual(len(reg_after["unresolved_references"]), 0)
            self.assertEqual(len(reg_after["resolved_references"]), 1)

            # Verifier with skip_notion_ids verifies only newly migrated nodes without failing on skipped ones
            verifier = MigrationVerifier(client, skip_notion_ids={top_id: "1001", sub_a_id: "2001"})
            page_id_map = {k: v["confluence_id"] for k, v in mapping.items()}
            with patch.object(verifier, "verify_page_node", return_value={"status": "PASS", "issues": [], "warnings": []}) as mock_vp:
                res = verifier.verify_tree(tree, page_id_map)
            self.assertEqual(mock_vp.call_count, 2)
            self.assertTrue(all(r["status"] == "PASS" for r in res))

    def test_only_unmigrated_skips_bodyless_rows_of_already_migrated_aggregated_db(self):
        import migrate

        db_id = "dddd1111222233334444555566667777"
        details_id = f"{db_id}__details"
        row_body_id = "r1111111222233334444555566667777"
        row_bodyless_id = "r2221111222233334444555566667777"
        sub_done_id = "s1111111222233334444555566667777"
        sub_new_id = "s2221111222233334444555566667777"

        row_with_body = PageNode(
            id=row_body_id,
            title="Row Body",
            node_type="database_row",
            properties={"Name": {"type": "title", "title": [{"plain_text": "Row Body"}]}},
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "hello"}]}}],
            children=[
                PageNode(id=sub_done_id, title="Done Sub", node_type="page"),
                PageNode(
                    id=sub_new_id,
                    title="Unmigrated Sub With DB",
                    node_type="page",
                    children=[PageNode(id="inner111222233334444555566667777", title="Inner DB", node_type="database")],
                ),
            ],
        )
        # Bodyless row has properties (so not empty), but no body blocks -> never in registry.json in aggregated mode
        row_bodyless = PageNode(
            id=row_bodyless_id,
            title="Row Bodyless",
            node_type="database_row",
            properties={"Name": {"type": "title", "title": [{"plain_text": "Row Bodyless"}]}},
            blocks=[],
        )
        db = PageNode(
            id=db_id,
            title="Agg DB",
            node_type="database",
            properties={"Name": {"type": "title"}},
            children=[row_with_body, row_bodyless],
        )

        skip_ids = {db_id, details_id, row_body_id, f"{row_body_id}__subpages", sub_done_id}
        # Only Unmigrated Sub With DB + Inner DB = 2 (NOT row_bodyless!)
        self.assertEqual(
            count_migratable_nodes(db, individual_db_child_threshold=0, aggregate_row_subpages=True, skip_notion_ids=skip_ids),
            2,
        )
        stats = migrate.collect_tree_stats(
            db, individual_db_child_threshold=0, aggregate_row_subpages=True, skip_notion_ids=skip_ids
        )
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["database_rows"], 0)

        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            save_registry_file(
                reg_path,
                {
                    "nodes": {
                        db_id: {"notion_id": db_id, "title": "Agg DB", "confluence_id": "4001", "node_type": "database", "url": "https://x/db/4001"},
                        details_id: {"notion_id": details_id, "title": "Agg DB - 詳細ページ一覧", "confluence_id": "4002", "node_type": "page", "url": "https://x/pages/4002"},
                        row_body_id: {"notion_id": row_body_id, "title": "Row Body", "confluence_id": "4002", "node_type": "database_row", "url": "https://x/pages/4002#row"},
                        f"{row_body_id}__subpages": {"notion_id": f"{row_body_id}__subpages", "title": "Row Body - 子ページ集約", "confluence_id": "4003", "node_type": "page", "url": "https://x/pages/4003"},
                        sub_done_id: {"notion_id": sub_done_id, "title": "Done Sub", "confluence_id": "4003", "node_type": "page", "url": "https://x/pages/4003#sub"},
                    },
                    "unresolved_references": [],
                    "resolved_references": [],
                },
            )
            created_titles = []
            with patch("src.importer.ConfluenceClient") as mock_cls:
                client = mock_cls.return_value
                client.base_url = "https://example.atlassian.net/wiki"
                client.web_url = "https://example.atlassian.net/wiki"
                client.get_page_by_title.return_value = None
                client.get_database_by_title.return_value = None
                client.get_pages_by_title.return_value = []
                client.get_database_views.return_value = [{"id": "v1", "name": "Table", "type": "table"}]
                client.get_database_columns.return_value = []
                client.get_database_entries.return_value = []
                counter = {"n": 5000}

                def _cp(**kw):
                    counter["n"] += 1
                    pid = str(counter["n"])
                    created_titles.append((kw.get("title"), kw.get("parent_id")))
                    return {"id": pid, "title": kw.get("title", ""), "_links": {"webui": f"/spaces/TEST/pages/{pid}"}}

                client.create_page.side_effect = _cp
                client.create_database.side_effect = lambda **kw: {"id": "5099", "title": kw.get("title", ""), "_links": {"webui": "/spaces/TEST/database/5099"}}
                client.get_page_by_id.return_value = {"id": "5001", "version": {"number": 1}}
                client.update_page.side_effect = lambda **kw: {"id": kw["page_id"], "title": kw.get("title", ""), "_links": {"webui": f"/spaces/TEST/pages/{kw['page_id']}"}}

                imp = ConfluenceImporter(
                    url="https://example.atlassian.net/wiki",
                    username="u@example.com",
                    token="tok",
                    space_key="TEST",
                    page_workers=1,
                    metadata_template="",
                    individual_db_child_threshold=0,
                    aggregate_row_subpages=True,
                    registry_path=reg_path,
                    only_unmigrated=True,
                )
                mapping = imp.import_tree(db)

            # Row Bodyless was NOT created! Only Unmigrated Sub With DB (under details 4002) and Inner DB were created.
            self.assertEqual(created_titles, [("Unmigrated Sub With DB", "4002")])
            self.assertNotIn(row_bodyless_id, mapping)
            self.assertIn(sub_new_id, mapping)


if __name__ == "__main__":
    unittest.main()
