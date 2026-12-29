import json
import os
import tempfile
import unittest
from unittest.mock import patch

import project
from src.project_manager import add_group, get_env_paths, init_project
from src.project_rollback import rollback_group
from src.registry import load_registry_file, save_registry_file


class TestRollbackSkipConfluenceDelete(unittest.TestCase):
    def test_skip_confluence_delete_cleans_only_target_group_local_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_rb", base_dir=tmp, test_space_key="TEST1", prod_space_key="PROD1")
            add_group(proj_dir, "g1", pre_source_path="sources/pre/g1", source_type="zip_dir", test_confluence_space_key="TEST1")
            add_group(proj_dir, "g2", pre_source_path="sources/pre/g2", source_type="zip_dir", test_confluence_space_key="TEST2")

            p1 = get_env_paths(proj_dir, "test", "g1")
            p2 = get_env_paths(proj_dir, "test", "g2")
            os.makedirs(p1["runs_dir"], exist_ok=True)
            os.makedirs(os.path.dirname(p1["checkpoint"]), exist_ok=True)
            os.makedirs(os.path.dirname(p1["snapshot"]), exist_ok=True)

            # manifest for g1
            m_dir = os.path.join(p1["runs_dir"], "20261229_g1_pre")
            os.makedirs(m_dir, exist_ok=True)
            n1 = "11111111111111111111111111111111"
            n2 = "22222222222222222222222222222222"
            with open(os.path.join(m_dir, "run_manifest.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "group_id": "g1",
                        "env": "test",
                        "phase": "pre",
                        "created_nodes": [
                            {"notion_id": n1, "confluence_id": "101", "title": "G1 Page", "node_type": "page", "url": "https://ex/wiki/spaces/TEST1/pages/101"},
                        ],
                    },
                    f,
                )

            save_registry_file(
                p1["registry"],
                {
                    "version": 1,
                    "nodes": {
                        n1: {"notion_id": n1, "confluence_id": "101", "title": "G1 Page", "space_key": "TEST1"},
                        n2: {"notion_id": n2, "confluence_id": "201", "title": "G2 Page", "space_key": "TEST2"},
                    },
                    "resolved_references": [
                        {"source_confluence_id": "201", "target_notion_id": n1, "resolved_confluence_id": "101"},
                    ],
                },
            )

            # files for g1 and g2
            cp_dir = os.path.dirname(p1["checkpoint"])
            g1_files = [
                p1["checkpoint"],
                p1["snapshot"],
                os.path.join(cp_dir, "g1_checkpoint_pre_batch001.json"),
                os.path.join(cp_dir, "g1_retry_20261229.json"),
                os.path.join(p1["runs_dir"], "auto_split_progress_test_g1_pre.json"),
            ]
            g2_files = [
                p2["checkpoint"],
                os.path.join(p2["runs_dir"], "auto_split_progress_test_g2_pre.json"),
            ]
            for fp in g1_files + g2_files:
                with open(fp, "w", encoding="utf-8") as f:
                    f.write("{}")

            res = rollback_group(
                project_dir=proj_dir,
                env="test",
                group_id="g1",
                phase="all",
                apply=True,
                confluence_client=None,
                skip_confluence_delete=True,
            )

            self.assertTrue(res["skip_confluence_delete"])
            self.assertEqual(res["confluence_deleted"], 0)
            self.assertEqual(res["confluence_planned"], 1)
            self.assertEqual(res["registry_removed_count"], 1)
            self.assertTrue(res["registry_backup_path"] and os.path.exists(res["registry_backup_path"]))
            for fp in g1_files:
                self.assertFalse(os.path.exists(fp), f"should be removed: {fp}")
            for fp in g2_files:
                self.assertTrue(os.path.exists(fp), f"should remain: {fp}")

            reg_after = load_registry_file(p1["registry"])
            self.assertNotIn(n1, reg_after["nodes"])
            self.assertIn(n2, reg_after["nodes"])

            # CLI smoke check: does not require building Confluence client
            with patch.object(project, "_build_confluence_client_from_env", side_effect=AssertionError("must not be called")):
                rc = project.main(["--base-dir", tmp, "rollback", "p_rb", "g1", "--env", "test", "--phase", "all", "--skip-confluence-delete", "--apply"])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
