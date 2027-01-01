import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.converter import NotionToConfluenceConverter
from src.extractor import (
    PageNode,
    count_migratable_nodes,
    find_subtree_node,
    is_aggregatable_row_subpage,
    subtree_contains_database,
)
from src.importer import ConfluenceImporter
from src.verifier import MigrationVerifier


def _pblock(text: str):
    return {
        "type": "paragraph",
        "paragraph": {"rich_text": [{"type": "text", "plain_text": text, "annotations": {}}]},
    }


class TestFindSubtreeNode(unittest.TestCase):
    def _sample_tree(self) -> PageNode:
        target = PageNode(id="11111111-2222-3333-4444-555555555555", title="Target Subtree", node_type="page")
        dup1 = PageNode(id="aaaa1111-2222-3333-4444-555555555555", title="Shared Name", node_type="page")
        dup2 = PageNode(id="bbbb1111-2222-3333-4444-555555555555", title="Shared Name", node_type="page")
        branch = PageNode(
            id="cccc1111-2222-3333-4444-555555555555",
            title="Parent Branch",
            node_type="page",
            children=[target, dup1],
        )
        return PageNode(
            id="00000000-0000-0000-0000-000000000000",
            title="Workspace Root",
            node_type="page",
            children=[branch, dup2],
        )

    def test_find_by_id_with_and_without_hyphens(self):
        root = self._sample_tree()
        found1 = find_subtree_node(root, "11111111-2222-3333-4444-555555555555")
        self.assertEqual(found1.title, "Target Subtree")
        found2 = find_subtree_node(root, "11111111222233334444555555555555")
        self.assertEqual(found2.id, found1.id)

    def test_find_by_unique_title(self):
        root = self._sample_tree()
        found = find_subtree_node(root, "Target Subtree")
        self.assertEqual(found.id, "11111111-2222-3333-4444-555555555555")

    def test_ambiguous_title_and_missing_raise_value_error(self):
        root = self._sample_tree()
        with self.assertRaises(ValueError):
            find_subtree_node(root, "Shared Name")
        with self.assertRaises(ValueError):
            find_subtree_node(root, "Does Not Exist")


class TestRowSubpageAggregationRules(unittest.TestCase):
    def test_small_leaf_and_small_nested_page_are_aggregatable(self):
        grand = PageNode(id="g1", title="Grand", node_type="page", blocks=[_pblock("g")])
        child = PageNode(id="c1", title="Small Child", node_type="page", blocks=[_pblock("c")], children=[grand])
        self.assertFalse(subtree_contains_database(child))
        self.assertTrue(is_aggregatable_row_subpage(child, max_blocks=50))

    def test_child_containing_database_or_child_db_block_is_excluded(self):
        nested_db = PageNode(id="db1", title="Nested DB", node_type="database")
        page_with_db = PageNode(id="c_db", title="Has DB", node_type="page", blocks=[_pblock("intro")], children=[nested_db])
        self.assertTrue(subtree_contains_database(page_with_db))
        self.assertFalse(is_aggregatable_row_subpage(page_with_db, max_blocks=50))

        page_with_child_db_block = PageNode(
            id="c_cdb",
            title="Has child_database block",
            node_type="page",
            blocks=[{"type": "child_database", "child_database": {"title": "Inline DB"}}],
        )
        self.assertTrue(subtree_contains_database(page_with_child_db_block))
        self.assertFalse(is_aggregatable_row_subpage(page_with_child_db_block, max_blocks=50))

    def test_large_child_exceeding_max_blocks_is_excluded(self):
        large = PageNode(
            id="c_big",
            title="Large Child",
            node_type="page",
            blocks=[_pblock(f"line {i}") for i in range(12)],
        )
        self.assertFalse(is_aggregatable_row_subpage(large, max_blocks=10))
        self.assertTrue(is_aggregatable_row_subpage(large, max_blocks=12))

    def test_count_migratable_nodes_reflects_aggregation(self):
        small_grand = PageNode(id="s1_g", title="Small Grand", node_type="page", blocks=[_pblock("sg")])
        small_sub = PageNode(id="s1", title="Small", node_type="page", blocks=[_pblock("s")], children=[small_grand])
        db_sub = PageNode(
            id="s_db",
            title="Sub With DB",
            node_type="page",
            blocks=[_pblock("intro")],
            children=[PageNode(id="inner_db", title="Inner DB", node_type="database", properties={"Name": {"type": "title"}})],
        )
        row = PageNode(
            id="r1",
            title="Row 1",
            node_type="database_row",
            blocks=[_pblock("row body")],
            children=[small_sub, db_sub],
        )
        db = PageNode(
            id="db_top",
            title="Top DB",
            node_type="database",
            properties={"Name": {"type": "title"}},
            children=[row],
        )
        root = PageNode(id="root", title="Root", node_type="page", children=[db])

        # individual mode without aggregation: root(1) + db(1) + row(1) + small_sub(1) + small_grand(1) + db_sub(1) + inner_db(1) = 7
        self.assertEqual(count_migratable_nodes(root, individual_db_child_threshold=10, aggregate_row_subpages=False), 7)
        # individual mode with aggregation: small_sub + small_grand -> 1 per-row aggregated page -> 6
        self.assertEqual(count_migratable_nodes(root, individual_db_child_threshold=10, aggregate_row_subpages=True), 6)
        # aggregated mode with aggregation: root(1) + db(1) + __details(1) + r1__subpages(1) + db_sub(1) + inner_db(1) = 6
        self.assertEqual(count_migratable_nodes(root, individual_db_child_threshold=0, aggregate_row_subpages=True), 6)


class TestConverterAggregatedRowSubpages(unittest.TestCase):
    def test_converter_renders_expand_and_anchor_in_both_modes(self):
        conv = NotionToConfluenceConverter()
        sub = PageNode(id="sub-1234", title="Sub Memo", node_type="page", blocks=[_pblock("hello sub")])
        row = PageNode(
            id="row-5678",
            title="Row A",
            node_type="database_row",
            blocks=[_pblock("row body")],
            properties={"Name": {"type": "title", "title": [{"plain_text": "Row A"}]}},
        )
        row._aggregated_subpages = [sub]

        row.parent_db_title = "Tasks"
        row.parent_db_url = "https://example.atlassian.net/db"
        header_html = conv.generate_page_content(row)
        self.assertIn('ac:name="expand"', header_html)
        self.assertIn("Sub Memo", header_html)
        self.assertIn("hello sub", header_html)
        self.assertIn('ac:name="anchor"', header_html)

        db_node = PageNode(id="db-9999", title="Tasks", node_type="database")
        details_html = conv.generate_aggregated_database_details_html(
            db_node=db_node,
            db_web_url="https://example.atlassian.net/db",
            row_entries=[(row, "entry-1")],
        )
        self.assertIn('ac:name="expand"', details_html)
        self.assertIn("Sub Memo", details_html)
        self.assertIn("hello sub", details_html)
        self.assertNotIn('ac:name="toc"', details_html)
        self.assertIn("目次（集約レコード一覧）", details_html)
        self.assertIn('<ac:link ac:anchor="row-row-5678"><ac:link-body>Row A</ac:link-body></ac:link>', details_html)

    def test_row_subpage_aggregation_html_has_manual_toc_and_record_backlink(self):
        conv = NotionToConfluenceConverter()
        sub1 = PageNode(
            id="sub-1",
            title="Sub One",
            node_type="page",
            blocks=[
                {"type": "heading_2", "heading_2": {"rich_text": [{"type": "text", "plain_text": "Inner Heading", "annotations": {}}]}},
                _pblock("body 1"),
            ],
        )
        row = PageNode(
            id="row-5678",
            title="Row A",
            node_type="database_row",
            blocks=[],
        )
        row._aggregated_subpages = [sub1]
        row.parent_db_url = "https://example.atlassian.net/db"
        row.entry_id = "entry-99"

        agg_html = conv.generate_row_subpage_aggregation_html(
            row_node=row,
            parent_title="Tasks - 詳細ページ一覧",
            parent_anchor="row-row-5678",
        )
        self.assertNotIn('ac:name="toc"', agg_html)
        self.assertIn("目次（集約子ページ一覧）", agg_html)
        self.assertIn('<ac:link ac:anchor="row-sub-1"><ac:link-body>📄 Sub One</ac:link-body></ac:link>', agg_html)
        self.assertNotIn('<ac:link-body>Inner Heading</ac:link-body>', agg_html)
        self.assertIn("レコードページへ戻る", agg_html)
        self.assertIn('ri:content-title="Tasks - 詳細ページ一覧"', agg_html)
        self.assertIn('ac:anchor="row-row-5678"', agg_html)
        self.assertIn("?entryId=entry-99", agg_html)
        self.assertIn('ac:anchor="row-subpages-top"', agg_html)
        self.assertIn("目次に戻る", agg_html)
        self.assertEqual(agg_html.count("レコードページへ戻る"), 2)

        # parent_url / _subpages_agg_page_url がある場合は <ri:page> ではなくページIDベース <a> を優先
        agg_url_html = conv.generate_row_subpage_aggregation_html(
            row_node=row,
            parent_title="Tasks - 詳細ページ一覧",
            parent_url="https://example.atlassian.net/wiki/spaces/SP/pages/777",
            parent_anchor="row-row-5678",
        )
        self.assertIn(
            '<a href="https://example.atlassian.net/wiki/spaces/SP/pages/777#row-row-5678">Row A</a>',
            agg_url_html,
        )
        self.assertNotIn("<ri:page", agg_url_html)

        row._subpages_agg_page_title = "Row With Subpages - 子ページまとめ"
        row._subpages_agg_page_url = "https://example.atlassian.net/wiki/spaces/SP/pages/888"
        row_detail_html = conv._generate_database_row_content(row)
        self.assertIn(
            '<a href="https://example.atlassian.net/wiki/spaces/SP/pages/888">Row With Subpages - 子ページまとめ</a>',
            row_detail_html,
        )
        self.assertNotIn("<ri:page", row_detail_html)

        agg_db_html = conv.generate_aggregated_database_details_html(
            db_node=PageNode(id="db-1", title="Tasks", node_type="database", children=[row]),
            db_web_url="https://example.atlassian.net/wiki/spaces/SP/database/100",
            row_entries=[(row, "entry-99")],
        )
        self.assertIn(
            '<a href="https://example.atlassian.net/wiki/spaces/SP/pages/888">Row With Subpages - 子ページまとめ</a>',
            agg_db_html,
        )
        self.assertNotIn("<ri:page", agg_db_html)


class TestImporterAndVerifierRowSubpageAggregation(unittest.TestCase):
    def _make_mock_importer(self, individual_threshold: int = 10) -> ConfluenceImporter:
        with patch("src.importer.ConfluenceClient") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            counter = {"n": 100}

            def _next_id():
                counter["n"] += 1
                return str(counter["n"])

            mock_client.get_page_by_title.return_value = None
            mock_client.get_database_by_title.return_value = None
            mock_client.get_pages_by_title.return_value = []
            mock_client.create_page.side_effect = lambda **kw: {
                "id": _next_id(),
                "title": kw.get("title", ""),
                "_links": {"webui": f"/spaces/TEST/pages/{counter['n']}"},
            }
            mock_client.get_page_by_id.return_value = {"id": "101", "version": {"number": 1}}
            mock_client.update_page.side_effect = lambda **kw: {
                "id": kw["page_id"],
                "title": kw.get("title", ""),
                "_links": {"webui": f"/spaces/TEST/pages/{kw['page_id']}"},
            }
            mock_client.create_database.side_effect = lambda **kw: {
                "id": _next_id(),
                "title": kw.get("title", ""),
                "_links": {"webui": f"/spaces/TEST/database/{counter['n']}"},
            }
            mock_client.create_database_entry.side_effect = lambda **kw: {"id": _next_id()}
            mock_client.create_database_view.return_value = {"id": "view-1"}
            mock_client.get_database_views.return_value = [{"id": "view-1", "name": "Table"}]
            mock_client.get_database_columns.return_value = []
            mock_client.get_database_entries.return_value = []

            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="user@example.com",
                token="token",
                space_key="TEST",
                page_workers=1,
                metadata_template="",
                individual_db_child_threshold=individual_threshold,
                aggregate_row_subpages=True,
                row_subpage_max_blocks=50,
                verify_resume_remote=False,
            )
            return imp

    def test_individual_mode_aggregates_small_subpage_and_keeps_db_subpage(self):
        small_sub = PageNode(id="sub-small", title="Small Note", node_type="page", blocks=[_pblock("small body")])
        inner_db = PageNode(
            id="inner-db",
            title="Inner DB",
            node_type="database",
            properties={"Name": {"type": "title"}},
            children=[],
        )
        db_sub = PageNode(
            id="sub-with-db",
            title="Sub With DB",
            node_type="page",
            blocks=[_pblock("parent of db")],
            children=[inner_db],
        )
        row = PageNode(
            id="row-1",
            title="Row 1",
            node_type="database_row",
            blocks=[_pblock("row body")],
            properties={"Name": {"type": "title", "title": [{"plain_text": "Row 1"}]}},
            children=[small_sub, db_sub],
        )
        db = PageNode(
            id="db-1",
            title="Main DB",
            node_type="database",
            properties={"Name": {"type": "title"}},
            children=[row],
        )

        imp = self._make_mock_importer(individual_threshold=10)
        imp._import_node_recursive(db, parent_id="root-1", overwrite=False)

        # Small Note was aggregated into Row 1's independent subpage aggregation page (row-1__subpages)
        self.assertIn("row-1__subpages", imp.migration_map)
        row_sub_agg_id = imp.migration_map["row-1__subpages"]["confluence_id"]
        self.assertNotEqual(row_sub_agg_id, imp.migration_map["row-1"]["confluence_id"])
        self.assertIn("sub-small", imp.migration_map)
        self.assertEqual(imp.migration_map["sub-small"]["confluence_id"], row_sub_agg_id)
        self.assertIn("#", imp.migration_map["sub-small"]["url"])
        # Sub With DB and Inner DB were created as separate nodes
        self.assertIn("sub-with-db", imp.migration_map)
        self.assertIn("inner-db", imp.migration_map)
        self.assertNotEqual(
            imp.migration_map["sub-with-db"]["confluence_id"],
            imp.migration_map["row-1"]["confluence_id"],
        )

        # Verifier should not fail for sub-small
        verifier = MigrationVerifier(imp.client, individual_db_child_threshold=10, aggregate_row_subpages=True)
        imp.client.get_page_by_id.return_value = {
            "id": "101",
            "title": "Main DB",
            "body": {"storage": {"value": "<p>ok</p>"}},
            "ancestors": [{"id": "root-1"}],
        }
        # Only check that verify_tree skips sub-small (no "No Confluence page ID mapped" for sub-small)
        page_id_map = {k: v["confluence_id"] for k, v in imp.migration_map.items()}
        # Remove sub-small from page_id_map to simulate verify_tree checking absence
        page_id_map.pop("sub-small", None)
        with patch.object(verifier, "verify_database_node", return_value={"status": "PASS", "issues": [], "warnings": []}), \
             patch.object(verifier, "verify_page_node", return_value={"status": "PASS", "issues": [], "warnings": []}):
            res = verifier.verify_tree(db, page_id_map, expected_parent_id="root-1")
        self.assertTrue(all("Small Note" not in (r.get("title") or "") for r in res))

    def test_aggregated_mode_aggregates_small_subpage_even_on_bodyless_row(self):
        small_sub = PageNode(id="sub-small", title="Small Note", node_type="page", blocks=[_pblock("small body")])
        inner_db = PageNode(
            id="inner-db",
            title="Inner DB",
            node_type="database",
            properties={"Name": {"type": "title"}},
            children=[],
        )
        db_sub = PageNode(
            id="sub-with-db",
            title="Sub With DB",
            node_type="page",
            blocks=[_pblock("parent of db")],
            children=[inner_db],
        )
        row = PageNode(
            id="row-1",
            title="Row 1",
            node_type="database_row",
            blocks=[],
            properties={"Name": {"type": "title", "title": [{"plain_text": "Row 1"}]}},
            children=[small_sub, db_sub],
        )
        db = PageNode(
            id="db-1",
            title="Agg DB",
            node_type="database",
            properties={"Name": {"type": "title"}},
            children=[row],
        )

        imp = self._make_mock_importer(individual_threshold=0)
        imp.page_workers = 4
        imp._import_node_recursive(db, parent_id="root-1", overwrite=False)

        agg_id = imp.migration_map["db-1__details"]["confluence_id"]
        self.assertIn("row-1__subpages", imp.migration_map)
        row_sub_agg_id = imp.migration_map["row-1__subpages"]["confluence_id"]
        self.assertNotEqual(row_sub_agg_id, agg_id)
        self.assertIn("sub-small", imp.migration_map)
        self.assertEqual(imp.migration_map["sub-small"]["confluence_id"], row_sub_agg_id)
        self.assertIn("#", imp.migration_map["sub-small"]["url"])
        self.assertIn("sub-with-db", imp.migration_map)
        self.assertIn("inner-db", imp.migration_map)
        self.assertNotEqual(imp.migration_map["sub-with-db"]["confluence_id"], agg_id)

        # Pass 2 must update each page at most once (no concurrent duplicate updates on __details or __subpages)
        imp.client.update_page.reset_mock()
        imp._resolve_and_update_page_links(db)
        updated_pids = [
            (call.kwargs.get("page_id") or call.args[0])
            for call in imp.client.update_page.call_args_list
        ]
        self.assertEqual(len(updated_pids), len(set(updated_pids)))
        self.assertIn(agg_id, updated_pids)
        self.assertIn(row_sub_agg_id, updated_pids)

    def test_row_subpage_agg_records_shell_created_and_resumes_body_update(self):
        import os
        from src.checkpoint import MigrationCheckpoint

        with tempfile.TemporaryDirectory() as tmpdir:
            cp_path = os.path.join(tmpdir, "cp.json")
            cp = MigrationCheckpoint(cp_path)
            sub = PageNode(id="sub-1", title="Sub 1", node_type="page", blocks=[_pblock("sub body")])
            row = PageNode(id="row-1", title="Row 1", node_type="database_row", blocks=[_pblock("row")], children=[sub])
            row._aggregated_subpages = [sub]

            imp = ConfluenceImporter("https://example.atlassian.net/wiki", "u", "t", "SP", checkpoint=cp)
            imp.client = MagicMock()
            imp.client.create_page.return_value = {"id": "sub-agg-99", "_links": {"webui": "/spaces/SP/pages/sub-agg-99"}}
            imp.client.get_page_by_id.return_value = {"id": "sub-agg-99", "version": {"number": 1}}
            # 1回目: create_page 成功後に update_page が 500 で失敗
            imp.client.update_page.side_effect = RuntimeError("500 MissingAttributeException")

            with self.assertRaises(RuntimeError):
                imp._provision_row_subpage_agg_page(
                    row_node=row, parent_id="agg-1", parent_title="DB - 詳細", overwrite=False, is_resume=False
                )

            self.assertTrue(cp.is_shell_created("row-1__subpages"))
            self.assertFalse(cp.is_pass1_done("row-1__subpages"))

            # 2回目 (is_resume=True): create_page は呼ばず shell_created から再開して update_page + record_pass1 を完了すること
            imp.client.create_page.reset_mock()
            imp.client.update_page.side_effect = None
            imp.client.update_page.return_value = {"id": "sub-agg-99", "version": {"number": 2}}

            res_id = imp._provision_row_subpage_agg_page(
                row_node=row, parent_id="agg-1", parent_title="DB - 詳細", overwrite=False, is_resume=True
            )
            self.assertEqual(res_id, "sub-agg-99")
            imp.client.create_page.assert_not_called()
            imp.client.update_page.assert_called()
            self.assertTrue(cp.is_pass1_done("row-1__subpages"))


class TestMigrateCliSubtreeOption(unittest.TestCase):
    def test_dry_run_with_subtree_id_and_aggregate_row_subpages(self):
        import migrate

        small_sub = PageNode(id="sub-1", title="Small Sub", node_type="page", blocks=[_pblock("sub")])
        row = PageNode(id="row-1", title="Row 1", node_type="database_row", blocks=[_pblock("row")], children=[small_sub])
        db = PageNode(id="db-1", title="Subtree DB", node_type="database", properties={"Name": {"type": "title"}}, children=[row])
        root = PageNode(id="root-0", title="Full Root", node_type="page", children=[db])

        mock_extractor = MagicMock()
        mock_extractor.extract_tree.return_value = root

        with patch("migrate.MultiZipExtractor", return_value=mock_extractor), \
             tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "dummy.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            with patch.object(sys, "argv", [
                "migrate.py", "--zip", str(zip_path), "--dry-run",
                "--subtree-id", "db-1", "--aggregate-row-subpages", "--row-subpage-max-blocks", "25",
            ]):
                migrate.main()

    def test_collect_tree_stats_reflects_row_subpage_aggregation_in_breakdown(self):
        import migrate

        small_sub = PageNode(id="sub-1", title="Small Sub", node_type="page", blocks=[_pblock("sub")])
        row = PageNode(id="row-1", title="Row 1", node_type="database_row", blocks=[_pblock("row")], children=[small_sub])
        db = PageNode(id="db-1", title="DB", node_type="database", properties={"Name": {"type": "title"}}, children=[row])
        root = PageNode(id="root-0", title="Root", node_type="page", children=[db])

        raw_stats = migrate.collect_tree_stats(root, aggregate_row_subpages=False)
        agg_stats = migrate.collect_tree_stats(root, aggregate_row_subpages=True)
        self.assertEqual(raw_stats["pages"], 2)
        self.assertEqual(raw_stats["aggregated_row_subpages"], 0)
        self.assertEqual(agg_stats["pages"], 1)
        self.assertEqual(agg_stats["aggregated_row_subpages"], 1)

    def test_dry_run_with_exclude_child_subtrees_keeps_leaves_and_prunes_branches(self):
        import migrate

        leaf_page = PageNode(
            id="aaaa1111222233334444555566667777",
            title="Leaf Page",
            node_type="page",
            blocks=[_pblock("leaf body")],
        )
        branch_child = PageNode(
            id="bbbb1111222233334444555566667777",
            title="Branch Subtree",
            node_type="page",
            children=[PageNode(id="cccc1111222233334444555566667777", title="Grandchild", node_type="page")],
        )
        db_child = PageNode(
            id="dddd1111222233334444555566667777",
            title="Child DB",
            node_type="database",
            properties={"Name": {"type": "title"}},
        )
        root = PageNode(
            id="00001111222233334444555566667777",
            title="Top Page",
            node_type="page",
            blocks=[
                {"id": "aaaa1111222233334444555566667777", "type": "child_page", "child_page": {"title": "Leaf Page"}},
                {"id": "bbbb1111222233334444555566667777", "type": "child_page", "child_page": {"title": "Branch Subtree"}},
                {"id": "dddd1111222233334444555566667777", "type": "child_database", "child_database": {"title": "Child DB"}},
            ],
            children=[leaf_page, branch_child, db_child],
        )

        mock_extractor = MagicMock()
        mock_extractor.extract_tree.return_value = root

        with patch("migrate.MultiZipExtractor", return_value=mock_extractor), \
             tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "dummy.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            with patch.object(sys, "argv", [
                "migrate.py", "--zip", str(zip_path), "--dry-run",
                "--subtree-id", "00001111222233334444555566667777", "--exclude-child-subtrees",
            ]):
                migrate.main()

        self.assertEqual([c.id for c in root.children], ["aaaa1111222233334444555566667777"])
        self.assertFalse(root.blocks[0].get("_is_unresolved_external_page", False))
        self.assertTrue(root.blocks[1].get("_is_unresolved_external_page"))
        self.assertTrue(root.blocks[2].get("_is_unresolved_external_db"))

    def test_invalid_ipv6_url_does_not_crash_is_notion_page_link_target(self):
        from src.extractor import is_broken_or_placeholder_url, is_notion_page_link_target

        self.assertFalse(is_notion_page_link_target("https://[host]/path"))
        self.assertFalse(is_notion_page_link_target("https://example.com/[id]"))
        self.assertTrue(is_broken_or_placeholder_url("https://[host]/path"))

    def test_subtree_auto_resolves_parent_id_from_zip_and_registry(self):
        import migrate
        from src.registry import save_registry_file

        child = PageNode(id="aaaa1111222233334444555566667777", title="Subtree A", node_type="page", blocks=[])
        root = PageNode(id="00001111222233334444555566667777", title="Top Page", node_type="page", children=[child])

        mock_extractor = MagicMock()
        mock_extractor.extract_tree.return_value = root

        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "dummy.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            reg_path = Path(tmpdir) / "registry.json"
            save_registry_file(
                str(reg_path),
                {
                    "nodes": {
                        "00001111222233334444555566667777": {
                            "notion_id": "00001111222233334444555566667777",
                            "raw_title": "Top Page",
                            "title": "Top Page",
                            "confluence_id": "999888",
                            "space_key": "TEST",
                            "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/999888",
                            "node_type": "page",
                        }
                    },
                    "unresolved_references": [],
                    "resolved_references": [],
                },
            )
            with patch("migrate.MultiZipExtractor", return_value=mock_extractor), \
                 patch("migrate.validate_api_credentials"), \
                 patch("migrate.ConfluenceImporter") as mock_imp_cls, \
                 patch("migrate.MigrationVerifier") as mock_ver_cls, \
                 patch.dict("os.environ", {
                     "CONFLUENCE_URL": "https://example.atlassian.net/wiki",
                     "CONFLUENCE_USERNAME": "u@example.com",
                     "CONFLUENCE_API_TOKEN": "tok",
                     "CONFLUENCE_SPACE_KEY": "TEST",
                 }, clear=True), \
                 patch.object(sys, "argv", [
                     "migrate.py", "--zip", str(zip_path),
                     "--subtree-id", "Subtree A",
                     "--registry", str(reg_path),
                     "--no-dashboard", "--no-verify",
                 ]):
                mock_imp_cls.return_value.import_tree.return_value = {}
                mock_imp_cls.return_value.get_unresolved_references.return_value = []
                migrate.main()

            call_args = mock_imp_cls.return_value.import_tree.call_args
            self.assertEqual(call_args.kwargs.get("parent_id"), "999888")

    def test_multiple_subtree_ids_cli_and_importer(self):
        from src.extractor import (
            normalize_subtree_queries,
            extract_subtrees_container,
            count_migratable_nodes,
        )
        from src.importer import ConfluenceImporter

        self.assertEqual(
            normalize_subtree_queries(["id1, id2", "id2", "id3", "id1"]),
            ["id1", "id2", "id3"],
        )

        leaf_a1 = PageNode(id="aaaa1111111111111111111111111111", title="Leaf A1", node_type="page")
        sub_a = PageNode(id="aaaa0000000000000000000000000000", title="Subtree A", node_type="page", children=[leaf_a1])
        sub_b = PageNode(id="bbbb0000000000000000000000000000", title="Subtree B", node_type="page")
        parent_a = PageNode(id="pppp1111111111111111111111111111", title="Parent A", node_type="page", children=[sub_a])
        root = PageNode(id="root0000", title="Workspace", node_type="page", children=[parent_a, sub_b])

        # Ancestor (sub_a) covers descendant (leaf_a1) -> collapses to single subtree (sub_a)
        single_tree, single_parent = extract_subtrees_container(root, ["Subtree A", "Leaf A1"])
        self.assertIs(single_tree, sub_a)
        self.assertIs(single_parent, parent_a)

        # Two disjoint subtrees -> virtual container
        container, container_parent = extract_subtrees_container(root, ["Subtree A", "Subtree B"])
        self.assertIsNone(container_parent)
        self.assertTrue(getattr(container, "_is_virtual_container", False))
        self.assertEqual([c.title for c in container.children], ["Subtree A", "Subtree B"])
        self.assertEqual(count_migratable_nodes(container), 3)

        # Importer skips creating virtual container page and uses per-subtree _resolved_parent_id
        sub_a._resolved_parent_id = "conf-parent-a"
        mock_client = MagicMock()
        mock_client.auth = ("u", "t")
        mock_client.get_space_id.return_value = "sp-1"
        created_calls = []

        def fake_create_page(space_key, title, body, parent_id=None):
            cid = f"cid-{len(created_calls) + 1}"
            created_calls.append((title, parent_id, cid))
            return {"id": cid, "_links": {"webui": f"/pages/{cid}"}}

        mock_client.create_page.side_effect = fake_create_page
        mock_client.get_page_by_title.return_value = None
        imp = ConfluenceImporter("https://example.atlassian.net/wiki", "u", "t", space_key="TEST")
        imp.client = mock_client
        imp.import_tree(container, parent_id="default-parent", overwrite=False)

        created_titles_and_parents = [(t, p) for t, p, _ in created_calls]
        self.assertNotIn("(複数サブツリー統合)", [t for t, _ in created_titles_and_parents])
        self.assertIn(("Subtree A", "conf-parent-a"), created_titles_and_parents)
        self.assertIn(("Subtree B", "default-parent"), created_titles_and_parents)
        self.assertIn(("Leaf A1", "cid-1"), created_titles_and_parents)

    def test_migrate_main_multiple_subtree_ids_dry_run(self):
        import io
        import migrate
        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "multi_sub.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("dummy.txt", "x")
            sub_a = PageNode(id="aaaa0000000000000000000000000000", title="Sub A", node_type="page")
            sub_b = PageNode(id="bbbb0000000000000000000000000000", title="Sub B", node_type="page")
            sub_c = PageNode(id="cccc0000000000000000000000000000", title="Sub C", node_type="page")
            root = PageNode(id="root0000", title="Root", node_type="page", children=[sub_a, sub_b, sub_c])
            mock_extractor = MagicMock()
            mock_extractor.extract_tree.return_value = root

            buf = io.StringIO()
            with patch("migrate.MultiZipExtractor", return_value=mock_extractor), \
                 patch("sys.stdout", buf), \
                 patch.object(sys, "argv", [
                     "migrate.py", "--zip", str(zip_path),
                     "--subtree-id", "Sub A", "Sub B",
                     "--no-step1-cache", "--dry-run", "--no-dashboard",
                 ]):
                migrate.main()
            out = buf.getvalue()
            self.assertIn("複数サブツリー抽出", out)
            self.assertIn("[Sub A]", out)
            self.assertIn("[Sub B]", out)
            self.assertNotIn("[Sub C]", out)

    def test_aggregated_subpage_cannot_overwrite_subpages_agg_page(self):
        import json
        import os
        from src.importer import ConfluenceImporter

        sub_id = "sub-agg-1"
        row_id = "row-agg-1"
        sub_node = PageNode(id=sub_id, title="Child Sub", node_type="page", blocks=[_pblock("sub body")])
        row_node = PageNode(id=row_id, title="Row 1", node_type="database_row", blocks=[_pblock("row body")], children=[sub_node])

        client = MagicMock()
        client.web_url = "https://example.atlassian.net/wiki"
        client.get_page_by_id.return_value = {"id": "conf-subagg", "title": "Row 1 - 子ページ集約 (2)", "status": "current", "version": {"number": 1}}
        client.get_page_by_title.return_value = None
        client.get_database_by_title.return_value = None
        client.create_page.return_value = {"id": "conf-new-sub", "_links": {"webui": "/spaces/SP/pages/conf-new-sub"}}

        imp = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="u@example.com",
            token="tok",
            space_key="SP",
            aggregate_row_subpages=True,
            row_subpage_max_blocks=50,
            page_workers=1,
        )
        imp.client = client
        agg_entry = {
            "confluence_id": "conf-subagg",
            "title": "Child Sub",
            "space_key": "SP",
            "url": "https://example.atlassian.net/wiki/spaces/SP/pages/conf-subagg#row-subagg1",
            "node_type": "page",
            "aggregated_page_title": "Row 1 - 子ページ集約 (2)",
            "aggregated_anchor": "row-subagg1",
        }
        imp.migration_map[sub_id] = dict(agg_entry)
        imp.external_migration_map[sub_id] = dict(agg_entry)

        # 1. save_inpage_repair_candidates must not attach sub_agg_id to aggregated subpage
        imp.converter.inpage_repair_candidates = [{
            "page_id": sub_id,
            "page_title": "Child Sub",
            "block_id": "blk-1",
            "link_text": "sec",
            "status": "unresolved_in_page_link",
        }]
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "cand.json")
            imp.save_inpage_repair_candidates(output_path=out_path)
            with open(out_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
        self.assertNotIn("confluence_page_id", saved[0])
        self.assertTrue(saved[0].get("is_aggregated_target"))
        self.assertEqual(saved[0].get("status"), "skipped_aggregated_target")

        # 2. Pass 2 _resolve_and_update_single_node must skip aggregated entry
        self.assertFalse(imp._resolve_and_update_single_node(sub_node))
        client.update_page.assert_not_called()

        # 3. _provision_page_shell must not reuse sub_agg_id from external_migration_map
        cid, _, _, _ = imp._provision_page_shell(sub_node, parent_id="conf-parent", overwrite=True)
        self.assertEqual(cid, "conf-new-sub")

        # 4. Resuming a pass1-done database_row must still aggregate small subpages and skip standalone child import
        cp = MagicMock()
        cp.is_pass1_done.side_effect = lambda nid: nid == row_id
        cp.is_shell_created.return_value = False
        cp.get_node_info.side_effect = lambda nid: {
            row_id: {"confluence_id": "conf-row", "title": "Row 1", "url": "https://example.atlassian.net/wiki/spaces/SP/pages/conf-row"},
        }.get(nid)
        imp.checkpoint = cp
        imp.verify_resume_remote = False
        with patch.object(imp, "_provision_row_subpage_agg_page") as mock_prov, \
             patch.object(imp, "_import_children_concurrently") as mock_imp_children:
            imp._import_node_recursive(row_node, parent_id="conf-db", overwrite=True)
        mock_prov.assert_called_once()
        mock_imp_children.assert_not_called()


if __name__ == "__main__":
    unittest.main()
