import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from scripts import refresh_recreated_refs as rrr
from src.project_manager import init_project
from src.registry import save_registry_file


class TestRefreshRecreatedRefs(unittest.TestCase):
    def test_build_map_and_dry_run_vs_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_ref", base_dir=tmp, test_space_key="TESTSP", prod_space_key="PRODSP")
            env_dir = os.path.join(proj_dir, "test")
            os.makedirs(env_dir, exist_ok=True)
            old_bak = os.path.join(env_dir, "registry.json.bak_20261230_010000")
            cur_reg = os.path.join(env_dir, "registry.json")

            save_registry_file(old_bak, {
                "version": 1,
                "nodes": {
                    "aaaa1111222233334444555566667777": {
                        "confluence_id": "1001",
                        "url": "https://x/spaces/TESTSP/database/1001",
                        "space_key": "TESTSP",
                        "aggregated_detail_page_id": "2001",
                    },
                    "bbbb1111222233334444555566667777": {
                        "confluence_id": "3001",
                        "url": "https://x/spaces/TESTSP/pages/3001",
                        "space_key": "TESTSP",
                    },
                },
            })
            save_registry_file(cur_reg, {
                "version": 1,
                "nodes": {
                    "aaaa1111222233334444555566667777": {
                        "confluence_id": "1009",
                        "url": "https://x/spaces/TESTSP/database/1009",
                        "space_key": "TESTSP",
                        "aggregated_detail_page_id": "2009",
                        "aggregated_detail_page_url": "https://x/spaces/TESTSP/pages/2009",
                    },
                    "bbbb1111222233334444555566667777": {
                        "confluence_id": "3001",
                        "url": "https://x/spaces/TESTSP/pages/3001",
                        "space_key": "TESTSP",
                    },
                },
            })

            fake_client = MagicMock()
            fake_client.search_pages_containing_text.return_value = ["9001"]
            fake_client.get_page_by_id.return_value = {
                "id": "9001",
                "title": "Ref Page",
                "space": {"key": "TESTSP"},
                "version": {"number": 4},
                "body": {"storage": {"value": '<p><a href="https://x/spaces/TESTSP/database/1001">DB</a> <a href="https://x/spaces/TESTSP/pages/2001">Agg</a></p>'}},
            }
            fake_client.update_page.return_value = {"id": "9001"}

            with patch.object(rrr, "_build_confluence_client", return_value=fake_client):
                rc_dry = rrr.main(["p_ref", "--base-dir", tmp, "--env", "test"])
            self.assertEqual(rc_dry, 0)
            fake_client.update_page.assert_not_called()

            fake_client.reset_mock()
            with patch.object(rrr, "_build_confluence_client", return_value=fake_client):
                rc_apply = rrr.main(["p_ref", "--base-dir", tmp, "--env", "test", "--apply"])
            self.assertEqual(rc_apply, 0)
            self.assertEqual(fake_client.get_page_by_id.call_count, 1)
            self.assertEqual(fake_client.update_page.call_count, 1)
            new_body = fake_client.update_page.call_args.kwargs["body"]
            self.assertIn("/database/1009", new_body)
            self.assertIn("/pages/2009", new_body)
            self.assertNotIn("1001", new_body)
            self.assertNotIn("2001", new_body)


if __name__ == "__main__":
    unittest.main()
