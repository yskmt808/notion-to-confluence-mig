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
                "body": {"storage": {"value": '<p><ac:image><ri:attachment ri:filename="done.png" /></ac:image></p><p><ac:image><ri:url ri:value="https://s3.example/chart.png" /></ac:image></p><p>keep</p>'}},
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

    def test_patch_matches_s3_url_uuid_anchor_sanitized_stem_and_plain_pdf(self):
        file_uuid = "99999999-8888-7777-6666-555555555555"
        ws_uuid = "11111111-2222-3333-4444-555555555555"
        bid = "abcdef12-3456-7890-abcd-ef1234567890"
        bid_norm = bid.replace("-", "")

        # 1. URL UUID 一致（汎用名 image.png でも誤爆しない）
        body_uuid = (
            f'<p><ac:image><ri:url ri:value="https://prod-files-secure.s3.us-west-2.amazonaws.com/{ws_uuid}/aaaa0000-0000-0000-0000-000000000000/image.png?sig=1" /></ac:image></p>'
            f'<p><ac:image><ri:url ri:value="https://prod-files-secure.s3.us-west-2.amazonaws.com/{ws_uuid}/{file_uuid}/image.png?sig=2" /></ac:image></p>'
        )
        patched_u, st_u = rfa.patch_page_body_for_attachment(
            body_uuid,
            block_type="image",
            target_filename="image_abcdef12.png",
            actual_filename="image_abcdef12.png",
            source_url=f"https://prod-files-secure.s3.us-west-2.amazonaws.com/{ws_uuid}/{file_uuid}/image.png?sig=old",
        )
        self.assertEqual(st_u, "patched")
        self.assertIn("aaaa0000-0000-0000-0000-000000000000/image.png", patched_u)
        self.assertIn('<ac:image><ri:attachment ri:filename="image_abcdef12.png" /></ac:image>', patched_u)

        # 2. block_id アンカー一致（アンカーを保持しつつ <ac:image> を置換）
        body_anc = (
            f'<p><ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">{bid_norm}</ac:parameter></ac:structured-macro>'
            '<ac:image><ri:url ri:value="https://other.example/x.png" /></ac:image></p>'
        )
        patched_a, st_a = rfa.patch_page_body_for_attachment(
            body_anc,
            block_type="image",
            target_filename="renamed_abcdef12.png",
            actual_filename="renamed_abcdef12.png",
            block_id=bid,
        )
        self.assertEqual(st_a, "patched")
        self.assertIn(f'<ac:parameter ac:name="">{bid_norm}</ac:parameter>', patched_a)
        self.assertIn('<ac:image><ri:attachment ri:filename="renamed_abcdef12.png" /></ac:image>', patched_a)

        # 3. converter の sanitized '<stem>_<id8>.png' が URL エンコード済みスペース名に一致
        body_stem = (
            '<p><ac:image><ri:url ri:value="https://example.com/%E3%82%B9%E3%82%AF%E3%83%AA%E3%83%BC%E3%83%B3%E3%82%B7%E3%83%A7%E3%83%83%E3%83%88%202026-12-29.png?sig=x" /></ac:image></p>'
        )
        patched_s, st_s = rfa.patch_page_body_for_attachment(
            body_stem,
            block_type="image",
            target_filename="スクリーンショット_2026-12-29_abcdef12.png",
            actual_filename="スクリーンショット_2026-12-29_abcdef12.png",
        )
        self.assertEqual(st_s, "patched")
        self.assertIn('ri:filename="スクリーンショット_2026-12-29_abcdef12.png"', patched_s)

        # 4. pdf の URL なしフォールバック (<p>📄 filename</p>)
        patched_p, st_p = rfa.patch_page_body_for_attachment(
            "<p>📄 design_spec.pdf</p>",
            block_type="pdf",
            target_filename="design_spec.pdf",
            actual_filename="design_spec.pdf",
        )
        self.assertEqual(st_p, "patched")
        self.assertIn('<ac:structured-macro ac:name="viewpdf">', patched_p)

    def test_already_uploaded_attachment_still_patches_body_without_reupload(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_att2", base_dir=tmp, test_space_key="TESTSP", prod_space_key="PRODSP")
            rep_dir = os.path.join(proj_dir, "prod", "runs", "20261229_G1_pre_reports")
            os.makedirs(rep_dir, exist_ok=True)
            with open(os.path.join(rep_dir, "migration_issues_20261229.md"), "w", encoding="utf-8") as f:
                f.write("- Failed to upload attachment [chart_abcdef12.png] to page 9001: UNEXPECTED_EOF_WHILE_READING\n")

            r1 = "11111111111111111111111111111111"
            file_uuid = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"
            save_registry_file(
                os.path.join(proj_dir, "prod", "registry.json"),
                {"version": 1, "nodes": {r1: {"confluence_id": "9001", "node_type": "page", "title": "P1"}}},
            )
            bf_rows_dir = os.path.join(proj_dir, "api_backfill", "dbs", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "rows")
            os.makedirs(bf_rows_dir, exist_ok=True)
            with open(os.path.join(bf_rows_dir, f"{r1}.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "id": r1,
                        "norm_id": r1,
                        "title": "P1",
                        "blocks": [
                            {
                                "id": "abcdef12-3456-7890-abcd-ef1234567890",
                                "type": "image",
                                "image": {
                                    "type": "file",
                                    "file": {"url": f"https://prod-files-secure.s3.us-west-2.amazonaws.com/ws/{file_uuid}/chart.png?old=1"},
                                },
                            }
                        ],
                        "children": [],
                    },
                    f,
                )

            mock_client = MagicMock()
            mock_client.get_page_attachments.return_value = [{"title": "chart_abcdef12.png"}]
            mock_client.get_page_by_id.return_value = {
                "id": "9001",
                "title": "P1",
                "version": {"number": 2},
                "space": {"key": "PRODSP"},
                "body": {
                    "storage": {
                        "value": f'<p><ac:image><ri:url ri:value="https://prod-files-secure.s3.us-west-2.amazonaws.com/ws/{file_uuid}/chart.png?mig=1" /></ac:image></p>'
                    }
                },
            }

            with patch.object(rfa, "_build_confluence_clients", return_value=(mock_client, mock_client)), \
                 patch.dict(os.environ, {"CONFLUENCE_URL": "https://ex/wiki", "CONFLUENCE_USERNAME": "u", "CONFLUENCE_API_TOKEN": "t"}, clear=False):
                out_dry = os.path.join(tmp, "dry.json")
                rc_dry = rfa.main(["p_att2", "--env", "prod", "--base-dir", tmp, "--no-zip", "--out-json", out_dry])
                self.assertEqual(rc_dry, 0)
                with open(out_dry, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["counts"]["READY_TO_PATCH_BODY"], 1)
                mock_client.upload_attachment.assert_not_called()
                mock_client.update_page.assert_not_called()

                out_app = os.path.join(tmp, "app.json")
                rc_app = rfa.main(["p_att2", "--env", "prod", "--base-dir", tmp, "--no-zip", "--out-json", out_app, "--apply"])
                self.assertEqual(rc_app, 0)
                with open(out_app, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["counts"]["RECOVERED_PATCHED"], 1)
                mock_client.upload_attachment.assert_not_called()
                mock_client.update_page.assert_called_once()
                self.assertIn('ri:filename="chart_abcdef12.png"', mock_client.update_page.call_args.kwargs["body"])

    def test_empty_existing_and_force_reupload_replace_existing_attachment(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_att3", base_dir=tmp, test_space_key="TESTSP", prod_space_key="PRODSP")
            rep_dir = os.path.join(proj_dir, "prod", "runs", "20261229_G1_pre_reports")
            os.makedirs(rep_dir, exist_ok=True)
            with open(os.path.join(rep_dir, "migration_issues_20261229.md"), "w", encoding="utf-8") as f:
                f.write("- Failed to upload attachment [broken.png] to page 9001: UNEXPECTED_EOF_WHILE_READING\n")

            r1 = "11111111111111111111111111111111"
            save_registry_file(
                os.path.join(proj_dir, "prod", "registry.json"),
                {"version": 1, "nodes": {r1: {"confluence_id": "9001", "node_type": "page", "title": "P1"}}},
            )
            bf_rows_dir = os.path.join(proj_dir, "api_backfill", "dbs", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "rows")
            os.makedirs(bf_rows_dir, exist_ok=True)
            with open(os.path.join(bf_rows_dir, f"{r1}.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "id": r1,
                        "norm_id": r1,
                        "title": "P1",
                        "blocks": [{"id": "55555555-5555-5555-5555-555555555555", "type": "image", "image": {"type": "file", "file": {"url": "https://old.s3/broken.png"}}}],
                        "children": [],
                    },
                    f,
                )

            def _fake_get(url, headers=None, timeout=None):
                m = MagicMock()
                m.status_code = 200
                if "api.notion.com" in url:
                    m.json.return_value = {"type": "image", "image": {"type": "file", "file": {"url": "https://fresh.s3/broken.png"}}}
                else:
                    m.content = b"NEWPNG"
                return m

            # 1) size=0B は --force-reupload なしでも自動再アップロード
            mock_c1 = MagicMock()
            mock_c1.get_page_attachments.return_value = [{"id": "att1", "title": "broken.png", "extensions": {"fileSize": 0, "mediaType": "image/png"}}]
            mock_c1.upload_attachment.return_value = {"results": [{"id": "att1", "title": "broken.png"}]}
            mock_c1.get_page_by_id.return_value = {
                "id": "9001",
                "title": "P1",
                "version": {"number": 1},
                "space": {"key": "PRODSP"},
                "body": {"storage": {"value": '<p><ac:image><ri:attachment ri:filename="broken.png" /></ac:image></p>'}},
            }
            with patch.object(rfa, "_build_confluence_clients", return_value=(mock_c1, mock_c1)), \
                 patch("src.importer.requests.get", side_effect=_fake_get), \
                 patch.dict(os.environ, {"CONFLUENCE_URL": "https://ex/wiki", "CONFLUENCE_USERNAME": "u", "CONFLUENCE_API_TOKEN": "t", "NOTION_TOKEN": "ntn"}, clear=False):
                out1 = os.path.join(tmp, "out1.json")
                rc1 = rfa.main(["p_att3", "--env", "prod", "--base-dir", tmp, "--no-zip", "--out-json", out1, "--apply"])
                self.assertEqual(rc1, 0)
                mock_c1.upload_attachment.assert_called_once_with("9001", "broken.png", b"NEWPNG")
                with open(out1, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["counts"]["RECOVERED_ALREADY_LINKED"], 1)

            # 2) size>0 でも --force-reupload 指定で上書き再アップロード
            mock_c2 = MagicMock()
            mock_c2.get_page_attachments.return_value = [{"id": "att1", "title": "broken.png", "extensions": {"fileSize": 123, "mediaType": "image/png"}}]
            mock_c2.upload_attachment.return_value = {"results": [{"id": "att1", "title": "broken.png"}]}
            mock_c2.get_page_by_id.return_value = {
                "id": "9001",
                "title": "P1",
                "version": {"number": 1},
                "space": {"key": "PRODSP"},
                "body": {"storage": {"value": '<p><ac:image><ri:attachment ri:filename="broken.png" /></ac:image></p>'}},
            }
            with patch.object(rfa, "_build_confluence_clients", return_value=(mock_c2, mock_c2)), \
                 patch("src.importer.requests.get", side_effect=_fake_get), \
                 patch.dict(os.environ, {"CONFLUENCE_URL": "https://ex/wiki", "CONFLUENCE_USERNAME": "u", "CONFLUENCE_API_TOKEN": "t", "NOTION_TOKEN": "ntn"}, clear=False):
                out2 = os.path.join(tmp, "out2.json")
                rc2 = rfa.main(["p_att3", "--env", "prod", "--base-dir", tmp, "--no-zip", "--force-reupload", "--out-json", out2, "--apply"])
                self.assertEqual(rc2, 0)
                mock_c2.upload_attachment.assert_called_once_with("9001", "broken.png", b"NEWPNG")
                with open(out2, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["counts"]["RECOVERED_ALREADY_LINKED"], 1)

    def test_generic_image_basename_never_overwrites_other_blocks(self):
        # 別UUIDの image.png 2箇所があるページで、UUID不一致時に image.png 文字列へフォールバックしないこと
        body = (
            '<p><ac:image><ri:url ri:value="https://prod-files-secure.s3.us-west-2.amazonaws.com/ws/aaaa0000-0000-0000-0000-000000000000/image.png?sig=1" /></ac:image></p>'
            '<p><ac:image><ri:url ri:value="https://prod-files-secure.s3.us-west-2.amazonaws.com/ws/bbbb0000-0000-0000-0000-000000000000/image.png?sig=2" /></ac:image></p>'
        )
        out, st = rfa.patch_page_body_for_attachment(
            body,
            block_type="image",
            target_filename="image_1c8d73dd.png",
            actual_filename="image_1c8d73dd.png",
            source_url="https://prod-files-secure.s3.us-west-2.amazonaws.com/ws/cccc0000-0000-0000-0000-000000000000/image.png?sig=old",
        )
        self.assertEqual(st, "not_found")
        self.assertEqual(out, body)

        # 具体的なファイル名でも Tier 2 は最大1件のみ置換すること
        body2 = (
            '<p><ac:image><ri:url ri:value="https://s3.example/monthly_report_q4.png?sig=1" /></ac:image></p>'
            '<p><ac:image><ri:url ri:value="https://s3.example/monthly_report_q4.png?sig=2" /></ac:image></p>'
        )
        out2, st2 = rfa.patch_page_body_for_attachment(
            body2,
            block_type="image",
            target_filename="monthly_report_q4.png",
            actual_filename="monthly_report_q4.png",
        )
        self.assertEqual(st2, "patched")
        self.assertEqual(out2.count('ri:filename="monthly_report_q4.png"'), 1)
        self.assertEqual(out2.count("<ri:url "), 1)

    def test_max_upload_mb_skips_oversized_zip_and_api_attachments_without_download(self):
        # 1) HEAD Content-Length / Range Content-Range fallback
        with patch.object(rfa.requests, "head") as mock_head:
            mock_head.return_value = MagicMock(status_code=200, headers={"Content-Length": str(120 * 1024 * 1024)})
            self.assertEqual(rfa._probe_remote_file_size("https://s3.example/big.mp4"), 120 * 1024 * 1024)

        with patch.object(rfa.requests, "head", return_value=MagicMock(status_code=403, headers={})), \
             patch.object(rfa.requests, "get") as mock_get:
            rng_resp = MagicMock(status_code=206, headers={"Content-Range": "bytes 0-0/150000000"})
            rng_resp.__enter__.return_value = rng_resp
            rng_resp.__exit__.return_value = False
            mock_get.return_value = rng_resp
            self.assertEqual(rfa._probe_remote_file_size("https://s3.example/big2.mp4"), 150000000)

        # 2) main() で zip_bytes と api_block の超過がともに SKIPPED_TOO_LARGE になり upload/fetch が呼ばれないこと
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_big", base_dir=tmp, test_space_key="TESTSP", prod_space_key="PRODSP")
            rep_dir = os.path.join(proj_dir, "prod", "runs", "20261231_G1_pre_reports")
            os.makedirs(rep_dir, exist_ok=True)
            with open(os.path.join(rep_dir, "migration_issues_20261231.md"), "w", encoding="utf-8") as f:
                f.write(
                    "- Failed to upload attachment [big_api.mp4] to page 9001: 413\n"
                    "- Failed to upload attachment [big_zip.mp4] to page 9002: 413\n"
                )
            n1 = "11111111111111111111111111111111"
            n2 = "22222222222222222222222222222222"
            save_registry_file(
                os.path.join(proj_dir, "prod", "registry.json"),
                {
                    "version": 1,
                    "nodes": {
                        n1: {"confluence_id": "9001", "node_type": "page", "title": "P1"},
                        n2: {"confluence_id": "9002", "node_type": "page", "title": "P2"},
                    },
                },
            )
            bf_rows_dir = os.path.join(proj_dir, "api_backfill", "dbs", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "rows")
            os.makedirs(bf_rows_dir, exist_ok=True)
            with open(os.path.join(bf_rows_dir, f"{n1}.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "id": n1,
                        "norm_id": n1,
                        "title": "P1",
                        "blocks": [{
                            "id": "55555555-5555-5555-5555-555555555555",
                            "type": "video",
                            "video": {"type": "file", "file": {"url": "https://old.s3/big_api.mp4"}},
                        }],
                        "children": [],
                    },
                    f,
                )

            class _FakeZipNode:
                id = n2
                blocks = [{
                    "id": "66666666-6666-6666-6666-666666666666",
                    "type": "file",
                    "file": {"type": "file", "file": {"url": "big_zip.mp4"}},
                    "_attachment_filename": "big_zip.mp4",
                    "_attachment_bytes": b"x" * (2 * 1024 * 1024),
                }]

            mock_client = MagicMock()
            mock_client.get_page_attachments.return_value = []
            out_json = os.path.join(tmp, "out.json")
            with patch.object(rfa, "_build_confluence_clients", return_value=(mock_client, mock_client)), \
                 patch.object(rfa, "load_groups", return_value=[{"group_id": "G1"}]), \
                 patch.object(rfa, "_load_group_tree_index", return_value={n2: _FakeZipNode()}), \
                 patch.object(rfa, "_probe_notion_api_file_size", return_value=150 * 1024 * 1024), \
                 patch.object(rfa.ConfluenceImporter, "_fetch_notion_api_file_bytes") as mock_fetch, \
                 patch.dict(os.environ, {"NOTION_TOKEN": "tok", "CONFLUENCE_URL": "https://x", "CONFLUENCE_USERNAME": "u", "CONFLUENCE_API_TOKEN": "t"}):
                rc = rfa.main(["p_big", "--env", "prod", "--base-dir", tmp, "--max-upload-mb", "1", "--out-json", out_json, "--apply"])
            self.assertEqual(rc, 0)
            with open(out_json, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["counts"]["SKIPPED_TOO_LARGE"], 2)
            mock_fetch.assert_not_called()
            mock_client.upload_attachment.assert_not_called()


if __name__ == "__main__":
    unittest.main()
