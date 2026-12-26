import os
import tempfile
import unittest
import zipfile
from unittest.mock import MagicMock, patch

from scripts import repair_linked_db_view_sources as repair_cli
from src.api_enricher import NotionApiEnricher
from src.project_manager import add_group, get_env_paths, init_project
from src.registry import save_registry_file


class TestRepairLinkedDbViewSources(unittest.TestCase):
    def test_replace_native_embed_db_urls_boundary_and_ambiguity(self):
        body = (
            '<p>A</p>'
            '<ac:structured-macro ac:name="native-embed:database" ac:schema-version="1" data-layout="default">'
            '<ac:parameter ac:name="url">https://x/spaces/S/database/111?savedViewId=old-v</ac:parameter>'
            '</ac:structured-macro>'
            '<ac:structured-macro ac:name="native-embed:database" ac:schema-version="1" data-layout="default">'
            '<ac:parameter ac:name="url">https://x/spaces/S/database/1119?savedViewId=keep</ac:parameter>'
            '</ac:structured-macro>'
        )
        new_body, cnt, status = repair_cli.replace_native_embed_db_urls(
            body,
            old_db_cid="111",
            new_db_url="https://x/spaces/S/database/222?savedViewId=new-v",
            expected_count=1,
        )
        self.assertEqual(status, "ok")
        self.assertEqual(cnt, 1)
        self.assertIn("https://x/spaces/S/database/222?savedViewId=new-v", new_body)
        # 1119 は境界一致しないため維持されること
        self.assertIn("https://x/spaces/S/database/1119?savedViewId=keep", new_body)

        # 件数不一致は ambiguous
        _, cnt2, status2 = repair_cli.replace_native_embed_db_urls(
            body, old_db_cid="111", new_db_url="https://x/spaces/S/database/222", expected_count=2
        )
        self.assertEqual(status2, "ambiguous")
        self.assertEqual(cnt2, 1)

    def test_run_repair_dry_run_and_apply(self):
        db_a = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        db_b = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        db_ext = "cccccccc-cccc-cccc-cccc-cccccccccccc"
        ds_b = "dddddddd-dddd-dddd-dddd-dddddddddddd"
        ds_ext = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
        page_id = "11111111-1111-1111-1111-111111111111"
        lv_b = "22222222-2222-2222-2222-222222222222"
        lv_ext = "33333333-3333-3333-3333-333333333333"

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_rep", base_dir=tmp, prod_space_key="PROD", prod_parent_id="999")
            add_group(proj_dir, group_id="g1", group_name="G1")
            paths = get_env_paths(proj_dir, "prod", "g1")

            # ZIP (誤った推測 database_id=db_a を持つ linked_block 2 件)
            zip_path = os.path.join(tmp, "export.zip")
            page_html = (
                "<!DOCTYPE html><html><head><title>Hub</title></head><body>"
                "<div class='page-body'>"
                f"<div id='{lv_b}' class='collection-content'><div class='collection-title'>Tasks</div></div>"
                f"<div id='{lv_ext}' class='collection-content'><div class='collection-title'>ExtDB</div></div>"
                "</div></body></html>"
            )
            db_a_html = "<!DOCTYPE html><html><head><title>Tasks</title></head><body></body></html>"
            db_b_html = "<!DOCTYPE html><html><head><title>Tasks</title></head><body></body></html>"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr(f"Hub {page_id.replace('-', '')}.html", page_html)
                zf.writestr(f"Hub/Tasks {db_a.replace('-', '')}.html", db_a_html)
                zf.writestr(f"Hub/Tasks {db_a.replace('-', '')}.csv", "Name\nrow1\n")
                zf.writestr(f"Hub/Tasks {db_b.replace('-', '')}.html", db_b_html)
                zf.writestr(f"Hub/Tasks {db_b.replace('-', '')}.csv", "Name\nrow2\n")

            save_registry_file(
                paths["registry"],
                {
                    "version": 1,
                    "nodes": {
                        page_id.replace("-", ""): {"confluence_id": "5001", "title": "Hub", "node_type": "page", "url": "https://x/spaces/PROD/pages/5001"},
                        db_a.replace("-", ""): {"confluence_id": "6001", "title": "Tasks", "node_type": "database", "url": "https://x/spaces/PROD/database/6001"},
                        db_b.replace("-", ""): {"confluence_id": "6002", "title": "Tasks (2)", "node_type": "database", "url": "https://x/spaces/PROD/database/6002"},
                    },
                },
            )

            def _fake_get(url, **kwargs):
                r = MagicMock(ok=True, status_code=200)
                if f"database_id={db_a}" in url:
                    r.json.return_value = {"results": [{"id": "va1"}]}
                elif f"database_id={db_b}" in url:
                    r.json.return_value = {"results": [{"id": "vb1"}]}
                elif f"database_id={lv_b}" in url:
                    r.json.return_value = {"results": [{"id": "vbl"}]}
                elif f"database_id={lv_ext}" in url:
                    r.json.return_value = {"results": [{"id": "vel"}]}
                elif "/v1/views/va1" in url:
                    r.json.return_value = {"id": "va1", "name": "All", "type": "table", "data_source_id": "99999999-9999-9999-9999-999999999999", "configuration": {}}
                elif "/v1/views/vb1" in url:
                    r.json.return_value = {"id": "vb1", "name": "All", "type": "table", "data_source_id": ds_b, "configuration": {}}
                elif "/v1/views/vbl" in url:
                    r.json.return_value = {"id": "vbl", "name": "BoardB", "type": "board", "data_source_id": ds_b, "configuration": {}}
                elif "/v1/views/vel" in url:
                    r.json.return_value = {"id": "vel", "name": "ExtV", "type": "table", "data_source_id": ds_ext, "configuration": {}}
                elif f"/v1/data_sources/{ds_ext}" in url:
                    r.json.return_value = {"id": ds_ext, "parent": {"type": "database_id", "database_id": db_ext}}
                else:
                    r.ok = False
                    r.status_code = 404
                    r.json.return_value = {}
                return r

            mock_client = MagicMock()
            mock_client.get_page_by_id.return_value = {
                "id": "5001",
                "title": "Hub",
                "version": {"number": 3},
                "space": {"key": "PROD"},
                "body": {
                    "storage": {
                        "value": (
                            '<ac:structured-macro ac:name="native-embed:database" ac:schema-version="1" data-layout="default">'
                            '<ac:parameter ac:name="url">https://x/spaces/PROD/database/6001?savedViewId=old-v</ac:parameter>'
                            '</ac:structured-macro>'
                        )
                    }
                },
            }
            mock_client.get_database_views.return_value = [{"id": "new-board-v", "name": "BoardB"}]

            # 1) DRY-RUN
            with patch("requests.get", side_effect=_fake_get):
                res_dry = repair_cli.run_repair(
                    project_id="p_rep",
                    group_id="g1",
                    env="prod",
                    base_dir=tmp,
                    zip_paths_override=[zip_path],
                    apply=False,
                    enricher=NotionApiEnricher("tok", max_workers=1),
                    confluence_client=mock_client,
                )
            mock_client.update_page.assert_not_called()
            statuses = [a["status"] for a in res_dry["actions"]]
            self.assertIn("would_update", statuses)
            self.assertTrue(os.path.exists(res_dry["report_path"]))

            # 2) APPLY
            with patch("requests.get", side_effect=_fake_get):
                res_apply = repair_cli.run_repair(
                    project_id="p_rep",
                    group_id="g1",
                    env="prod",
                    base_dir=tmp,
                    zip_paths_override=[zip_path],
                    apply=True,
                    enricher=NotionApiEnricher("tok", max_workers=1),
                    confluence_client=mock_client,
                )
            mock_client.update_page.assert_called_once()
            call_kw = mock_client.update_page.call_args.kwargs
            self.assertEqual(call_kw["page_id"], "5001")
            self.assertEqual(call_kw["current_version"], 3)
            self.assertIn("https://x/spaces/PROD/database/6002?savedViewId=new-board-v", call_kw["body"])
            self.assertNotIn("database/6001", call_kw["body"])
            self.assertEqual(res_apply["stats"]["mismatched"], 1)


if __name__ == "__main__":
    unittest.main()
