import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import MagicMock

from scripts.diagnose_title_conflict import diagnose_registries


class TestDiagnoseTitleConflict(unittest.TestCase):
    def _write_registry(self, path: str, nodes: dict, space_key: str = "SP") -> None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"space_key": space_key, "nodes": nodes}, f, ensure_ascii=False)

    def test_detects_casefold_stale_and_suffix_matches_with_live_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = os.path.join(tmp, "registry.json")
            self._write_registry(
                reg_path,
                {
                    "11111111-1111-1111-1111-111111111111": {
                        "notion_id": "11111111111111111111111111111111",
                        "confluence_id": "101",
                        "title": "SPECS",
                        "node_type": "page",
                        "space_key": "SP",
                        "url": "https://example.atlassian.net/wiki/spaces/SP/pages/101",
                    },
                    "22222222-2222-2222-2222-222222222222": {
                        "notion_id": "22222222222222222222222222222222",
                        "confluence_id": "202",
                        "title": "Specs (2)",
                        "raw_title": "Specs",
                        "node_type": "page",
                        "space_key": "SP",
                        "url": "https://example.atlassian.net/wiki/spaces/SP/pages/202",
                    },
                    "33333333-3333-3333-3333-333333333333": {
                        "notion_id": "33333333333333333333333333333333",
                        "confluence_id": "303",
                        "title": "Specs",
                        "node_type": "page",
                        "space_key": "OTHER",
                        "url": "https://example.atlassian.net/wiki/spaces/OTHER/pages/303",
                    },
                    "44444444-4444-4444-4444-444444444444": {
                        "notion_id": "44444444444444444444444444444444",
                        "confluence_id": "404",
                        "title": "Specs",
                        "node_type": "database_row",
                        "space_key": "SP",
                        "url": "https://example.atlassian.net/wiki/spaces/SP/pages/404#row-4",
                        "aggregated_page_title": "SomeDB - 詳細ページ一覧",
                        "aggregated_anchor": "row-4",
                    },
                },
            )
            mock_client = MagicMock()
            mock_client.get_page_by_id.side_effect = lambda cid: (
                None if str(cid) == "101" else {"id": cid, "status": "current", "title": "Specs (2)"}
            )

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = diagnose_registries(
                    [reg_path],
                    titles=["Specs"],
                    notion_ids=["22222222222222222222222222222222"],
                    space_key="SP",
                    verify_live=True,
                    client=mock_client,
                )
            out = buf.getvalue()
            self.assertEqual(rc, 0)
            self.assertIn("[casefold] [SAME_SPACE] title='SPECS'", out)
            self.assertIn("NOT_FOUND (404/deleted?)", out)
            self.assertIn("[same_base] [SAME_SPACE] title='Specs (2)'", out)
            self.assertIn("[OTHER_SPACE:OTHER]", out)
            self.assertIn("[AGG_ROW]", out)
            self.assertIn("1 件あります（旧バージョンでは誤って ext_claimed=True になっていた箇所）", out)
            self.assertIn("ext_claimed=True", out)

    def test_list_duplicates_reports_casefold_collisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = os.path.join(tmp, "registry.json")
            self._write_registry(
                reg_path,
                {
                    "aaaa": {"notion_id": "aaaa", "confluence_id": "1", "title": "Report", "node_type": "page", "space_key": "SP"},
                    "bbbb": {"notion_id": "bbbb", "confluence_id": "2", "title": "report", "node_type": "page", "space_key": "SP"},
                },
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = diagnose_registries(
                    [reg_path],
                    titles=[],
                    notion_ids=[],
                    space_key="SP",
                    list_duplicates=True,
                )
            out = buf.getvalue()
            self.assertEqual(rc, 0)
            self.assertIn("重複タイトル: 1 グループ", out)
            self.assertIn("confluence_id=1", out)
            self.assertIn("confluence_id=2", out)


if __name__ == "__main__":
    unittest.main()
