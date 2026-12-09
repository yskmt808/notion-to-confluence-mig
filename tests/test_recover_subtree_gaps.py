import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from scripts.recover_subtree_gaps import apply_recovery, scan_subtree_gaps
from src.converter import NotionToConfluenceConverter
from src.extractor import PageNode
from src.importer import ConfluenceImporter
from src.registry import load_registry_file, save_registry_file


class TestRecoverSubtreeGaps(unittest.TestCase):
    def test_scan_and_apply_recovery(self):
        db_node = PageNode(
            id="dddd0000-0000-0000-0000-000000000001",
            title="Projects",
            node_type="database",
            properties={
                "schema": {"案件名": {"type": "title"}, "ステータス": {"type": "select"}},
                "title_column": "案件名",
                "_db_description": "DB説明",
            },
            children=[
                PageNode(
                    id="rrrr0000-0000-0000-0000-000000000001",
                    title="Alpha",
                    node_type="database_row",
                    properties={"案件名": {"type": "title", "value": "Alpha"}, "ステータス": {"type": "select", "value": "Open"}},
                    blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "Body text"}]}}],
                )
            ],
        )
        missing_page = PageNode(
            id="pppp0000-0000-0000-0000-000000000002",
            title="LeftBehindPage",
            node_type="page",
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "Hi"}]}}],
        )
        root = PageNode(
            id="pppp0000-0000-0000-0000-000000000001",
            title="Root",
            node_type="page",
            children=[db_node, missing_page],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "reg.json")
            save_registry_file(
                reg_path,
                {
                    "nodes": {
                        "pppp0000000000000000000000000001": {
                            "notion_id": "pppp0000000000000000000000000001",
                            "title": "Root",
                            "confluence_id": "conf-root",
                            "space_key": "TEST",
                            "node_type": "page",
                        },
                        "dddd0000000000000000000000000001": {
                            "notion_id": "dddd0000000000000000000000000001",
                            "title": "Projects",
                            "confluence_id": "conf-db-1",
                            "space_key": "TEST",
                            "node_type": "database",
                        },
                    },
                    "unresolved_references": [],
                    "resolved_references": [],
                },
            )
            reg_data = load_registry_file(reg_path, default_space_key="TEST")
            gaps = scan_subtree_gaps(root, reg_data["nodes"], NotionToConfluenceConverter())

            self.assertEqual([p["title"] for p in gaps["missing_pages"]], ["LeftBehindPage"])
            self.assertEqual(len(gaps["missing_db_records"]), 1)
            self.assertEqual(gaps["missing_db_records"][0]["confluence_db_id"], "conf-db-1")
            self.assertEqual(len(gaps["missing_db_properties"]), 1)
            self.assertEqual(gaps["missing_db_properties"][0]["single_select_fields"], ["ステータス"])
            self.assertEqual(len(gaps["missing_db_wrappers"]), 1)

            with patch("src.importer.ConfluenceClient") as mock_cli_cls:
                cli = mock_cli_cls.return_value
                cli.web_url = "https://example.atlassian.net/wiki"
                cli.base_url = "https://example.atlassian.net/wiki"
                cli.get_page_by_title.return_value = None
                cli.get_database_by_title.return_value = None
                cli.create_page.return_value = {"id": "conf-new-1", "_links": {"webui": "/spaces/TEST/pages/conf-new-1"}}
                cli.get_page_by_id.return_value = {"id": "conf-new-1", "version": {"number": 1}}
                cli.update_page.return_value = {"id": "conf-new-1", "_links": {"webui": "/spaces/TEST/pages/conf-new-1"}}

                imp = ConfluenceImporter(
                    url="https://example.atlassian.net/wiki",
                    username="u@example.com",
                    token="tok",
                    space_key="TEST",
                    registry_path=reg_path,
                    only_unmigrated=True,
                )
                counts = apply_recovery(root, gaps, imp, reg_path)
                self.assertEqual(counts["recovered_pages_and_dbs"], 1)
                self.assertEqual(counts["recovered_db_detail_pages"], 1)
                self.assertEqual(counts["updated_db_properties"], 1)
                cli.update_database_field_options.assert_called_once_with(
                    "conf-db-1",
                    single_select_fields=["ステータス"],
                    multi_select_fields=[],
                )


if __name__ == "__main__":
    unittest.main()
