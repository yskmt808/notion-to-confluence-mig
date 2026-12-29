import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from scripts import repair_failed_attachments as rfa
from src.project_manager import init_project
from src.registry import save_registry_file


class TestRepairFailedAttachments(unittest.TestCase):
    def test_parse_and_patch_aggregated_page_placeholders(self):
        with tempfile.TemporaryDirectory() as tmp:
            rep = os.path.join(tmp, "migration_issues_20261229.md")
            with open(rep, "w", encoding="utf-8") as f:
                f.write(
                    "- Failed to upload attachment [chart.png] to page 9001: attachment download error: UNEXPECTED_EOF_WHILE_READING\n"
                    "- Failed to upload attachment [chart.png] to page 9001: duplicate line\n"
                    "- Failed to upload attachment [spec.pdf] to page 9001: HTTP 503\n"
                    "- Failed to upload attachment [cover_abcd1234.jpg] to page 9002: cover API fetch failed\n"
                )
            items = rfa.parse_failed_attachments_from_reports([rep])
            self.assertEqual(len(items), 3)
            self.assertEqual([(i["page_id"], i["filename"]) for i in items], [
                ("9001", "chart.png"),
                ("9001", "spec.pdf"),
                ("9002", "cover_abcd1234.jpg"),
            ])

        agg_body = (
            '<h2><ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">row-1</ac:parameter></ac:structured-macro>Row 1</h2>'
            '<p><ac:image><ri:url ri:value="https://s3.example/chart.png?sig=1" /></ac:image></p>'
            '<h2><ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">row-2</ac:parameter></ac:structured-macro>Row 2</h2>'
            '<ac:structured-macro ac:name="note"><ac:rich-text-body><p>元ファイル（<code>spec.pdf</code>）がエクスポートZIP内に含まれていないため取り込めませんでした。</p></ac:rich-text-body></ac:structured-macro>'
            '<p>Keep this anchor link intact</p>'
        )
        body1, st1 = rfa.patch_page_body_for_attachment(
            agg_body, block_type="image", target_filename="chart.png", actual_filename="chart.png"
        )
        self.assertEqual(st1, "patched")
        self.assertIn('<ac:image><ri:attachment ri:filename="chart.png" /></ac:image>', body1)
        self.assertIn("row-1", body1)
        self.assertIn("row-2", body1)

        body2, st2 = rfa.patch_page_body_for_attachment(
            body1, block_type="pdf", target_filename="spec.pdf", actual_filename="spec.pdf"
        )
        self.assertEqual(st2, "patched")
        self.assertIn('<ac:structured-macro ac:name="viewpdf">', body2)
        self.assertIn("Keep this anchor link intact", body2)

    def test_main_recovers_aggregated_page_from_backfill_and_patches_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_att", base_dir=tmp, test_space_key="TESTSP", prod_space_key="PRODSP")
            rep_dir = os.path.join(proj_dir, "prod", "runs", "20261229_G1_pre_reports")
            os.makedirs(rep_dir, exist_ok=True)
            with open(os.path.join(rep_dir, "migration_issues_20261229.md"), "w", encoding="utf-8") as f:
                f.write(
                    "- Failed to upload attachment [chart.png] to page 9001: attachment download error: UNEXPECTED_EOF_WHILE_READING\n"
                    "- Failed to upload attachment [done.png] to page 9001: timeout\n"
                )

            r1 = "11111111111111111111111111111111"
            r2 = "22222222222222222222222222222222"
            save_registry_file(
                os.path.join(proj_dir, "prod", "registry.json"),
                {
                    "version": 1,
                    "nodes": {
                        r1: {"confluence_id": "9001", "node_type": "database_row", "title": "Row 1", "aggregated_page_title": "DB - 詳細ページ一覧"},
                        r2: {"confluence_id": "9001", "node_type": "database_row", "title": "Row 2", "aggregated_page_title": "DB - 詳細ページ一覧"},
                    },
                },
            )
            bf_rows_dir = os.path.join(proj_dir, "api_backfill", "dbs", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "rows")
            os.makedirs(bf_rows_dir, exist_ok=True)
            with open(os.path.join(bf_rows_dir, f"{r2}.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "id": r2,
                        "norm_id": r2,
                        "title": "Row 2",
                        "blocks": [
                            {
                                "id": "55555555-5555-5555-5555-555555555555",
                                "type": "image",
                                "image": {"type": "file", "file": {"url": "https://old.s3/chart.png"}},
                            }
                        ],
                        "children": [],
                    },
                    f,
                )

            mock_client = MagicMock()
            mock_client.get_page_attachments.return_value = [{"title": "done.png"}]
            mock_client.upload_attachment.return_value = {"results": [{"id": "att9", "title": "chart.png"}]}
            mock_client.get_page_by_id.return_value = {
                "id": "9001",
                "title": "DB - 詳細ページ一覧",
                "version": {"number": 3},
                "space": {"key": "PRODSP"},
                "body": {"storage": {"value": '<p><ac:image><ri:url ri:value="https://s3.example/chart.png" /></ac:image></p><p>keep</p>'}},
            }

            def _fake_get(url, headers=None, timeout=None):
                m = MagicMock()
                m.status_code = 200
                if "api.notion.com" in url:
                    m.json.return_value = {
                        "type": "image",
                        "image": {"type": "file", "file": {"url": "https://fresh.s3/chart.png"}},
                    }
                else:
                    m.content = b"PNG"
                return m

            out_json = os.path.join(tmp, "out.json")
            with patch.object(rfa, "_build_confluence_clients", return_value=(mock_client, mock_client)), \
                 patch("src.importer.requests.get", side_effect=_fake_get), \
                 patch.dict(os.environ, {"CONFLUENCE_URL": "https://ex/wiki", "CONFLUENCE_USERNAME": "u", "CONFLUENCE_API_TOKEN": "t", "NOTION_TOKEN": "ntn"}, clear=False):
                rc = rfa.main(["p_att", "--env", "prod", "--base-dir", tmp, "--no-zip", "--out-json", out_json, "--apply"])

            self.assertEqual(rc, 0)
            mock_client.upload_attachment.assert_called_once_with("9001", "chart.png", b"PNG")
            mock_client.update_page.assert_called_once()
            self.assertIn('ri:filename="chart.png"', mock_client.update_page.call_args.kwargs["body"])
            self.assertIn("<p>keep</p>", mock_client.update_page.call_args.kwargs["body"])
            with open(out_json, "r", encoding="utf-8") as f:
                summary = json.load(f)
            self.assertEqual(summary["counts"]["ALREADY_EXISTS"], 1)
            self.assertEqual(summary["counts"]["RECOVERED_PATCHED"], 1)


if __name__ == "__main__":
    unittest.main()
