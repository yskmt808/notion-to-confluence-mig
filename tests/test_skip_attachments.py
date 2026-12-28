import os
import tempfile
import unittest
import zipfile
from unittest.mock import MagicMock, patch

from src.converter import NotionToConfluenceConverter
from src.extractor import PageNode
from src.importer import ConfluenceImporter
from src.project_manager import add_group, init_project


class TestSkipAttachments(unittest.TestCase):
    def test_converter_emits_placeholders_without_ri_attachment(self):
        conv = NotionToConfluenceConverter()
        conv.skip_attachments = True

        blocks = [
            {
                "id": "11111111-1111-1111-1111-111111111111",
                "type": "image",
                "image": {"file": {"url": "img.png"}, "caption": [{"plain_text": "cap"}]},
                "_attachment_filename": "img.png",
                "_attachment_uploaded": True,
            },
            {
                "id": "22222222-2222-2222-2222-222222222222",
                "type": "pdf",
                "pdf": {"file": {"url": "doc.pdf"}},
                "_attachment_filename": "doc.pdf",
                "_attachment_uploaded": True,
            },
            {
                "id": "33333333-3333-3333-3333-333333333333",
                "type": "file",
                "file": {"file": {"url": "sheet.xlsx"}},
                "_attachment_filename": "sheet.xlsx",
                "_display_name": "sheet.xlsx",
                "_attachment_uploaded": True,
            },
            {
                "id": "44444444-4444-4444-4444-444444444444",
                "type": "video",
                "video": {"file": {"url": "clip.mp4"}},
                "_attachment_filename": "clip.mp4",
                "_attachment_uploaded": True,
            },
            {
                "id": "55555555-5555-5555-5555-555555555555",
                "type": "video",
                "video": {"external": {"url": "https://www.youtube.com/watch?v=abc123"}},
            },
            {
                "id": "66666666-6666-6666-6666-666666666666",
                "type": "audio",
                "audio": {"file": {"url": "voice.wav"}},
                "_attachment_filename": "voice.wav",
                "_attachment_uploaded": True,
            },
            {
                "id": "77777777-7777-7777-7777-777777777777",
                "type": "equation",
                "equation": {"expression": "E = mc^2"},
            },
        ]
        node = PageNode(id="node-1", title="Sample", node_type="page", blocks=blocks)
        setattr(node, "_legacy_inline_cover", True)
        setattr(node, "_cover_filename", "cover.png")

        out = conv.generate_page_content(node)
        self.assertNotIn("<ri:attachment", out)
        self.assertIn("[添付画像省略: img.png]", out)
        self.assertIn("[添付PDF省略: doc.pdf]", out)
        self.assertIn("[添付ファイル省略: sheet.xlsx]", out)
        self.assertIn("[添付動画省略: clip.mp4]", out)
        self.assertIn("[添付音声省略: voice.wav]", out)
        self.assertIn("E = mc^2", out)
        self.assertIn("[数式画像省略]", out)
        # 外部動画埋め込み (YouTube) は維持される
        self.assertIn("https://www.youtube.com/watch?v=abc123", out)
        # レガシーインラインカバー画像も省略される
        self.assertNotIn("cover.png", out)

    def test_importer_skip_attachments_never_uploads(self):
        imp = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="u",
            token="t",
            space_key="SP",
            skip_attachments=True,
        )
        imp.client = MagicMock()
        self.assertTrue(imp.converter.skip_attachments)

        blocks = [
            {
                "id": "b1",
                "type": "image",
                "image": {"file": {"url": "a.png"}},
                "_attachment_bytes": b"PNGDATA",
                "_attachment_filename": "a.png",
            },
            {
                "id": "b2",
                "type": "toggle",
                "toggle": {"rich_text": []},
                "children_blocks": [
                    {
                        "id": "b3",
                        "type": "file",
                        "file": {"file": {"url": "b.bin"}},
                        "_attachment_bytes": b"DATA",
                        "_attachment_filename": "b.bin",
                    }
                ],
            },
        ]
        node = PageNode(
            id="p1",
            title="P1",
            node_type="page",
            blocks=blocks,
            cover={"type": "file", "file": {"url": "c.jpg"}, "_local_bytes": b"JPG", "_filename": "c.jpg"},
        )
        sp = PageNode(id="sp1", title="SP1", node_type="page", blocks=[{"id": "b4", "type": "pdf", "_attachment_bytes": b"PDF"}])
        setattr(node, "_aggregated_subpages", [sp])

        imp._process_cover(node, "101")
        imp._process_attachments(node.blocks, "101")
        imp._process_aggregated_attachments([node], "101", page_title="Agg")
        imp._upload_aggregated_subpages_attachments(node, "101", page_title="SubAgg")

        imp.client.upload_attachment.assert_not_called()
        imp.client.set_page_cover.assert_not_called()
        self.assertFalse(node._cover_uploaded)
        self.assertTrue(blocks[0]["_skipped_attachment"])
        self.assertTrue(blocks[1]["children_blocks"][0]["_skipped_attachment"])
        self.assertTrue(sp.blocks[0]["_skipped_attachment"])

    def test_project_cli_blocks_skip_attachments_in_prod_and_passes_in_test(self):
        import project as proj_cli

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_skip_att", base_dir=tmp, test_space_key="TESTSP", prod_space_key="PRODSP")
            zp = os.path.join(tmp, "g1.zip")
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            add_group(proj_dir, "g1", source_type="zip", pre_source_path=zp)

            # prod では安全ガードにより exit code 2 で停止
            rc_prod = proj_cli.main(
                ["--base-dir", tmp, "run", "p_skip_att", "g1", "--env", "prod", "--skip-attachments"]
            )
            self.assertEqual(rc_prod, 2)

            # test では subprocess に --skip-attachments が渡る
            captured_cmds = []

            def _fake_run(cmd, *args, **kwargs):
                captured_cmds.append(list(cmd))
                m = MagicMock()
                m.returncode = 0
                return m

            with patch.object(proj_cli.subprocess, "run", side_effect=_fake_run), patch.dict(
                os.environ, {"NOTION_TOKEN": "dummy-tok"}, clear=False
            ):
                rc_test = proj_cli.main(
                    ["--base-dir", tmp, "run", "p_skip_att", "g1", "--env", "test", "--skip-attachments"]
                )
            self.assertEqual(rc_test, 0)
            self.assertEqual(len(captured_cmds), 1)
            self.assertIn("--skip-attachments", captured_cmds[0])
            self.assertNotIn("--hydrate-missing-attachments-via-api", captured_cmds[0])

    def test_verifier_skips_missing_cover_issue_when_skip_attachments(self):
        from src.verifier import MigrationVerifier

        mock_client = MagicMock()
        mock_client.get_page_by_id.return_value = {
            "id": "101",
            "title": "Covered Page",
            "body": {"storage": {"value": "<p>hello</p>"}, "view": {"value": "<p>hello</p>"}},
            "ancestors": [],
        }
        mock_client.get_page_property.return_value = None

        node = PageNode(
            id="p-cov",
            title="Covered Page",
            node_type="page",
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "hello"}]}}],
            cover={"type": "file", "file": {"url": "c.jpg"}, "_filename": "c.jpg"},
        )

        # 通常モードではカバー画像未設定エラーが出る
        res_normal = MigrationVerifier(mock_client, skip_attachments=False).verify_page_node(node, "101")
        self.assertTrue(any("Cover image detected in Notion" in iss for iss in res_normal["issues"]))

        # 軽量移行モード (--skip-attachments) ではカバー画像未設定エラーを除外する
        res_skip = MigrationVerifier(mock_client, skip_attachments=True).verify_page_node(node, "101")
        self.assertFalse(any("Cover image detected in Notion" in iss for iss in res_skip["issues"]))


if __name__ == "__main__":
    unittest.main()
