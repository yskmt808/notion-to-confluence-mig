import json
import os
import tempfile
import unittest
import zipfile
from unittest.mock import MagicMock, patch

from scripts import run_prod_batch as rpb
from src.auto_split import get_split_progress_path, save_split_progress
from src.project_manager import add_group, get_env_paths, init_project


def _setup_prod_project(tmp: str, groups_spaces):
    proj_dir = init_project("p_prod", base_dir=tmp, test_space_key="TESTDEF", prod_space_key="PRODDEF")
    for gid, sp in groups_spaces:
        zp = os.path.join(tmp, f"{gid}.zip")
        with zipfile.ZipFile(zp, "w") as zf:
            zf.writestr("index.html", "<html></html>")
        add_group(proj_dir, gid, source_type="zip", pre_source_path=zp, confluence_space_key=sp)
    return proj_dir


class TestRunProdBatch(unittest.TestCase):
    def test_runs_all_groups_never_skips_attachments_and_scans_each_distinct_space(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = _setup_prod_project(tmp, [("g1", ""), ("g2", "PRODA"), ("g3", "PRODB")])
            cmds = []

            def _fake_run(cmd, *args, **kwargs):
                cmds.append(list(cmd))
                m = MagicMock(returncode=0, stdout="有効 UNDEFINED リンク: 0 件\n", stderr="")
                return m

            with patch.object(rpb.subprocess, "run", side_effect=_fake_run):
                rc = rpb.main([
                    "p_prod",
                    "--base-dir", tmp,
                    "--auto-split",
                    "--backfill-in-step2",
                    "--finalize-titles",
                    "--scan-undefined-links",
                    "--apply",
                ])

            self.assertEqual(rc, 0)
            # finalize-titles + g1 + g2 + g3 + 3スペース分の list_undefined_links
            self.assertEqual(len(cmds), 7)
            self.assertIn("finalize-titles", cmds[0])
            for g_cmd in cmds[1:4]:
                self.assertEqual(g_cmd[g_cmd.index("--env") + 1], "prod")
                self.assertNotIn("--skip-attachments", g_cmd)
                self.assertIn("--auto-split", g_cmd)
                self.assertIn("--backfill-in-step2", g_cmd)
            scanned_spaces = [c[c.index("--space-key") + 1] for c in cmds[4:7]]
            self.assertEqual(scanned_spaces, ["PRODDEF", "PRODA", "PRODB"])
            for s_cmd in cmds[4:7]:
                self.assertNotIn("--base-dir", s_cmd)
                self.assertNotIn("--project", s_cmd)
                self.assertEqual(s_cmd[2], proj_dir)

            prog = rpb.load_prod_batch_progress(rpb.get_prod_batch_progress_path(proj_dir, "pre"))
            self.assertEqual(prog["groups"]["g1"]["status"], "COMPLETED")
            self.assertEqual(prog["groups"]["g2"]["status"], "COMPLETED")
            self.assertEqual(prog["groups"]["g3"]["status"], "COMPLETED")

    def test_interrupt_and_resume_skips_completed_groups_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = _setup_prod_project(tmp, [("g1", "PRODDEF"), ("g2", "PRODA"), ("g3", "PRODB")])
            cmds_run1 = []

            def _fake_run1(cmd, *args, **kwargs):
                cmds_run1.append(list(cmd))
                if len(cmds_run1) == 2:
                    raise KeyboardInterrupt()
                return MagicMock(returncode=0, stdout="", stderr="")

            with patch.object(rpb.subprocess, "run", side_effect=_fake_run1):
                rc1 = rpb.main([
                    "p_prod",
                    "--base-dir", tmp,
                    "--auto-split",
                    "--apply",
                ])

            self.assertEqual(rc1, 130)
            self.assertEqual(len(cmds_run1), 2)
            prog = rpb.load_prod_batch_progress(rpb.get_prod_batch_progress_path(proj_dir, "pre"))
            self.assertEqual(prog["groups"]["g1"]["status"], "COMPLETED")
            self.assertEqual(prog["groups"]["g2"]["status"], "INTERRUPTED")
            self.assertNotIn("g3", prog["groups"])

            # 再開時は g1 をスキップして g2, g3 のみ実行する
            cmds_run2 = []

            def _fake_run2(cmd, *args, **kwargs):
                cmds_run2.append(list(cmd))
                return MagicMock(returncode=0, stdout="", stderr="")

            with patch.object(rpb.subprocess, "run", side_effect=_fake_run2):
                rc2 = rpb.main([
                    "p_prod",
                    "--base-dir", tmp,
                    "--auto-split",
                    "--apply",
                ])

            self.assertEqual(rc2, 0)
            self.assertEqual(len(cmds_run2), 2)
            self.assertEqual(cmds_run2[0][cmds_run2[0].index("run") + 2], "g2")
            self.assertEqual(cmds_run2[1][cmds_run2[1].index("run") + 2], "g3")

    def test_completed_group_with_pending_split_batch_is_not_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = _setup_prod_project(tmp, [("g1", "PRODDEF")])
            p1 = get_env_paths(proj_dir, "prod", "g1")
            os.makedirs(p1["runs_dir"], exist_ok=True)
            save_split_progress(
                get_split_progress_path(p1["runs_dir"], "prod", "g1", "pre"),
                {"batches": [{"index": 1, "status": "completed"}, {"index": 2, "status": "pending"}]},
            )
            rpb.save_prod_batch_progress(
                rpb.get_prod_batch_progress_path(proj_dir, "pre"),
                {"version": 1, "groups": {"g1": {"status": "COMPLETED"}}},
            )
            cmds = []
            with patch.object(rpb.subprocess, "run", side_effect=lambda c, *a, **kw: (cmds.append(list(c)), MagicMock(returncode=0, stdout="", stderr=""))[1]):
                # g1 に pending バッチが残っているためスキップされず再実行され、まだ pending なので INCOMPLETE 停止
                rc = rpb.main(["p_prod", "--base-dir", tmp, "--auto-split", "--apply"])
            self.assertEqual(rc, 1)
            self.assertEqual(len(cmds), 1)
            prog = rpb.load_prod_batch_progress(rpb.get_prod_batch_progress_path(proj_dir, "pre"))
            self.assertEqual(prog["groups"]["g1"]["status"], "INCOMPLETE")

    def test_stops_on_first_failure_by_default_and_skips_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = _setup_prod_project(tmp, [("g1", "PRODDEF"), ("g2", "PRODA")])
            cmds = []

            def _fake_run(cmd, *args, **kwargs):
                cmds.append(list(cmd))
                return MagicMock(returncode=1, stdout="", stderr="boom")

            with patch.object(rpb.subprocess, "run", side_effect=_fake_run):
                rc = rpb.main([
                    "p_prod",
                    "--base-dir", tmp,
                    "--auto-split",
                    "--scan-undefined-links",
                    "--apply",
                ])

            self.assertEqual(rc, 1)
            self.assertEqual(len(cmds), 1)
            prog = rpb.load_prod_batch_progress(rpb.get_prod_batch_progress_path(proj_dir, "pre"))
            self.assertEqual(prog["groups"]["g1"]["status"], "FAILED")
            self.assertNotIn("g2", prog["groups"])

    def test_filters_target_groups_by_planned_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_date", base_dir=tmp, test_space_key="TESTDEF", prod_space_key="PRODDEF")
            for gid, pd in (("g1", "2027-01-10"), ("g2", "2027-01-11"), ("g3", "2027-01-10"), ("g4", "")):
                zp = os.path.join(tmp, f"{gid}.zip")
                with zipfile.ZipFile(zp, "w") as zf:
                    zf.writestr("index.html", "<html></html>")
                add_group(proj_dir, gid, planned_date=pd, source_type="zip", pre_source_path=zp)

            cmds = []
            with patch.object(rpb.subprocess, "run", side_effect=lambda c, *a, **kw: (cmds.append(list(c)), MagicMock(returncode=0, stdout="", stderr=""))[1]):
                rc = rpb.main([
                    "p_date",
                    "--base-dir", tmp,
                    "--phase", "final",
                    "--via-api",
                    "--planned-date", "2027-01-10",
                    "--apply",
                ])

            self.assertEqual(rc, 0)
            ran_groups = [c[c.index("run") + 2] for c in cmds]
            self.assertEqual(ran_groups, ["g1", "g3"])
            for c in cmds:
                self.assertIn("--via-api", c)
                self.assertEqual(c[c.index("--phase") + 1], "final")

    def test_forwards_page_workers_and_preserves_in_resume_cmd(self):
        with tempfile.TemporaryDirectory() as tmp:
            _setup_prod_project(tmp, [("g1", "PRODDEF")])
            cmds = []
            with patch.object(
                rpb.subprocess,
                "run",
                side_effect=lambda c, *a, **kw: (cmds.append(list(c)), MagicMock(returncode=0, stdout="", stderr=""))[1],
            ):
                rc = rpb.main([
                    "p_prod",
                    "--base-dir", tmp,
                    "--page-workers", "3",
                    "--apply",
                ])

            self.assertEqual(rc, 0)
            self.assertEqual(len(cmds), 1)
            self.assertIn("--page-workers", cmds[0])
            self.assertEqual(cmds[0][cmds[0].index("--page-workers") + 1], "3")

            import argparse
            ns = argparse.Namespace(
                project_id="p_prod",
                groups="",
                skip_groups="",
                planned_date="",
                base_dir=tmp,
                phase="pre",
                full=False,
                via_api=False,
                page_workers=3,
                auto_split=True,
                split_min_pages=None,
                split_max_pages=None,
                backfill_in_step2=False,
                backfill_workers=None,
                backfill_rate_limit=None,
                backfill_max_full_scan_rows=None,
                scan_undefined_links=False,
                continue_on_error=False,
                apply=True,
            )
            resume_cmd = rpb._build_resume_cmd(ns)
            self.assertIn("--page-workers 3", resume_cmd)

            with self.assertRaises(SystemExit) as cm:
                rpb.main(["p_prod", "--base-dir", tmp, "--page-workers", "0"])
            self.assertEqual(cm.exception.code, 2)

    def test_project_manager_does_not_duplicate_page_workers_when_overridden(self):
        import argparse
        import project as proj_cli
        from src.project_manager import build_migrate_cli_args

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = _setup_prod_project(tmp, [("g1", "PRODDEF")])

            extra = proj_cli._collect_migrate_extra_args(argparse.Namespace(page_workers=2))
            self.assertEqual(extra, ["--page-workers", "2"])

            m_args = build_migrate_cli_args(proj_dir, "g1", env="prod", phase="pre", extra_args=extra)
            self.assertEqual(m_args.count("--page-workers"), 1)
            self.assertEqual(m_args[m_args.index("--page-workers") + 1], "2")


if __name__ == "__main__":
    unittest.main()
