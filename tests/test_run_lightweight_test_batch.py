import json
import os
import tempfile
import unittest
import zipfile
from unittest.mock import MagicMock, patch

from scripts import run_lightweight_test_batch as rltb
from src.auto_split import get_split_progress_path, save_split_progress
from src.project_manager import add_group, get_env_paths, init_project


class TestRunLightweightTestBatch(unittest.TestCase):
    def test_select_target_groups_and_status(self):
        groups = [{"group_id": "g1"}, {"group_id": "g2"}, {"group_id": "g3"}]
        self.assertEqual(rltb.select_target_groups(groups, [], ["g2"]), ["g1", "g3"])
        self.assertEqual(rltb.select_target_groups(groups, ["g3", "g1"], []), ["g3", "g1"])
        with self.assertRaises(ValueError):
            rltb.select_target_groups(groups, ["unknown"], [])

        self.assertEqual(rltb.determine_group_status(130, True, None), "INTERRUPTED")
        self.assertEqual(rltb.determine_group_status(1, True, None), "FAILED")
        self.assertEqual(
            rltb.determine_group_status(0, True, {"completed": 1, "pending": 2, "failed": 0, "running": 0}),
            "INCOMPLETE",
        )
        self.assertEqual(
            rltb.determine_group_status(0, True, {"completed": 3, "pending": 0, "failed": 0, "running": 0}),
            "OK",
        )
        self.assertEqual(rltb.determine_group_status(0, False, None), "DRY_RUN")

    def test_main_runs_groups_detects_incomplete_split_and_writes_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_ltb", base_dir=tmp, test_space_key="TESTSP", prod_space_key="PRODSP")
            z1 = os.path.join(tmp, "g1.zip")
            z2 = os.path.join(tmp, "g2.zip")
            for zp in (z1, z2):
                with zipfile.ZipFile(zp, "w") as zf:
                    zf.writestr("index.html", "<html></html>")
            add_group(proj_dir, "g1", source_type="zip", pre_source_path=z1)
            add_group(proj_dir, "g2", source_type="zip", pre_source_path=z2)

            p1 = get_env_paths(proj_dir, "test", "g1")
            p2 = get_env_paths(proj_dir, "test", "g2")
            os.makedirs(p1["runs_dir"], exist_ok=True)
            os.makedirs(p2["runs_dir"], exist_ok=True)

            # g1 は全バッチ完了、g2 は rc=0 でも pending バッチ残あり -> INCOMPLETE 検知
            save_split_progress(
                get_split_progress_path(p1["runs_dir"], "test", "g1", "pre"),
                {"batches": [{"index": 1, "status": "completed"}]},
            )
            save_split_progress(
                get_split_progress_path(p2["runs_dir"], "test", "g2", "pre"),
                {"batches": [{"index": 1, "status": "completed"}, {"index": 2, "status": "pending"}]},
            )

            # g1 用の新規 migration_issues_*.md を模擬
            rep_dir = os.path.join(p1["runs_dir"], "20261228_g1_pre_reports")
            os.makedirs(rep_dir, exist_ok=True)
            with open(os.path.join(rep_dir, "migration_issues_20261228_160000.md"), "w", encoding="utf-8") as f:
                f.write(
                    "# 移行サマリー\n"
                    "- **Step 2 Pass2 失敗**: 1 件\n"
                    "- **テレメトリ エラー**: 0 件\n"
                    "- **移行中の警告**: 2 件\n"
                    "\n## 1. Step 2 失敗一覧 (1 件)\n"
                    "- sample err line\n"
                    "\n## 2. 警告一覧 (2 件)\n"
                    "- sample warn line\n"
                )

            cmds = []

            def _fake_run(cmd, *args, **kwargs):
                cmds.append(list(cmd))
                m = MagicMock()
                m.returncode = 0
                m.stdout = "有効 UNDEFINED リンク: 0 件\n"
                m.stderr = ""
                return m

            with patch.object(rltb.subprocess, "run", side_effect=_fake_run):
                rc = rltb.main([
                    "p_ltb",
                    "--base-dir", tmp,
                    "--auto-split",
                    "--backfill-in-step2",
                    "--backfill-workers", "4",
                    "--backfill-rate-limit", "3.0",
                    "--backfill-max-full-scan-rows", "0",
                    "--apply",
                    "--finalize-titles",
                    "--scan-undefined-links",
                ])

            self.assertEqual(rc, 1)  # g2 が INCOMPLETE のため全体 exit code 1
            # finalize-titles + g1 + g2 + list_undefined_links
            self.assertEqual(len(cmds), 4)
            self.assertIn("finalize-titles", cmds[0])
            self.assertIn("--skip-attachments", cmds[1])
            self.assertIn("--env", cmds[1])
            self.assertEqual(cmds[1][cmds[1].index("--env") + 1], "test")
            self.assertIn("--auto-split", cmds[1])
            self.assertIn("--backfill-in-step2", cmds[1])
            self.assertEqual(cmds[1][cmds[1].index("--backfill-workers") + 1], "4")
            self.assertEqual(cmds[1][cmds[1].index("--backfill-rate-limit") + 1], "3.0")
            self.assertEqual(cmds[1][cmds[1].index("--backfill-max-full-scan-rows") + 1], "0")
            self.assertIn("--skip-attachments", cmds[2])
            self.assertIn("--backfill-in-step2", cmds[2])
            self.assertIn("list_undefined_links.py", cmds[3][1])
            self.assertNotIn("--base-dir", cmds[3])
            self.assertIn("--space-key", cmds[3])
            self.assertEqual(cmds[3][cmds[3].index("--space-key") + 1], "TESTSP")
            self.assertNotIn("--project", cmds[3])
            self.assertEqual(cmds[3][2], proj_dir)

            summary_jsons = [n for n in os.listdir(p1["runs_dir"]) if n.startswith("lightweight_test_summary_") and n.endswith(".json")]
            summary_mds = [n for n in os.listdir(p1["runs_dir"]) if n.startswith("lightweight_test_summary_") and n.endswith(".md")]
            self.assertEqual(len(summary_jsons), 1)
            self.assertEqual(len(summary_mds), 1)

            with open(os.path.join(p1["runs_dir"], summary_jsons[0]), "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["overall_status"], "FAIL")
            by_g = {g["group_id"]: g for g in data["groups"]}
            self.assertEqual(by_g["g1"]["status"], "OK")
            self.assertEqual(by_g["g1"]["errors_count"], 1)
            self.assertEqual(by_g["g1"]["warnings_count"], 2)
            self.assertEqual(by_g["g2"]["status"], "INCOMPLETE")
            self.assertEqual(by_g["g2"]["split_status"]["pending"], 1)

    def test_interrupt_stops_immediately_saves_partial_summary_and_skips_scan(self):
        for mode in ("rc130", "sigint"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                proj_dir = init_project("p_int", base_dir=tmp, test_space_key="TESTSP", prod_space_key="PRODSP")
                for gid in ("g1", "g2", "g3"):
                    zp = os.path.join(tmp, f"{gid}.zip")
                    with zipfile.ZipFile(zp, "w") as zf:
                        zf.writestr("index.html", "<html></html>")
                    add_group(proj_dir, gid, source_type="zip", pre_source_path=zp)

                p1 = get_env_paths(proj_dir, "test", "g1")
                cmds = []

                def _fake_run(cmd, *args, **kwargs):
                    cmds.append(list(cmd))
                    if len(cmds) == 2:
                        if mode == "sigint":
                            raise KeyboardInterrupt()
                        m = MagicMock()
                        m.returncode = 130
                        return m
                    m = MagicMock()
                    m.returncode = 0
                    return m

                with patch.object(rltb.subprocess, "run", side_effect=_fake_run):
                    rc = rltb.main([
                        "p_int",
                        "--base-dir", tmp,
                        "--auto-split",
                        "--backfill-in-step2",
                        "--scan-undefined-links",
                        "--apply",
                    ])

                self.assertEqual(rc, 130)
                # g1, g2 のみ実行し、g3 および list_undefined_links へは進まない
                self.assertEqual(len(cmds), 2)
                summary_jsons = [n for n in os.listdir(p1["runs_dir"]) if n.startswith("lightweight_test_summary_") and n.endswith(".json")]
                self.assertEqual(len(summary_jsons), 1)
                with open(os.path.join(p1["runs_dir"], summary_jsons[0]), "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.assertEqual(data["overall_status"], "INTERRUPTED")
                self.assertEqual(data["remaining_groups"], ["g2", "g3"])
                self.assertIsNone(data["undefined_links_scan"])
                by_g = {g["group_id"]: g for g in data["groups"]}
                self.assertEqual(by_g["g1"]["status"], "OK")
                self.assertEqual(by_g["g2"]["status"], "INTERRUPTED")

    def test_undefined_links_scan_surfaces_stderr_on_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_ul", base_dir=tmp, test_space_key="TESTSP", prod_space_key="PRODSP")
            mock_proc = MagicMock(returncode=2, stdout="", stderr="error: something broke\n")
            with patch.object(rltb.subprocess, "run", return_value=mock_proc):
                res = rltb._run_undefined_links_scan("p_ul", tmp, proj_dir=proj_dir)
            self.assertEqual(res["returncode"], 2)
            self.assertTrue(any("something broke" in ln for ln in res["summary_lines"]))
            md = rltb.render_markdown_report({
                "project_id": "p_ul",
                "apply": True,
                "phase": "pre",
                "auto_split": False,
                "started_at": "t0",
                "finished_at": "t1",
                "total_elapsed_sec": 0.1,
                "overall_status": "OK",
                "groups": [],
                "undefined_links_scan": res,
            })
            self.assertIn("(**失敗**)", md)
            self.assertIn("something broke", md)


if __name__ == "__main__":
    unittest.main()
