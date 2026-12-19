import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from scripts import wait_split_jobs
from src.auto_split import get_batch_checkpoint_path, get_split_progress_path, save_split_progress
from src.project_manager import add_group, init_project


def _write_progress(runs_dir: str, env: str, group_id: str, phase: str, statuses):
    path = get_split_progress_path(runs_dir, env, group_id, phase)
    batches = [
        {
            "index": i,
            "subtree_ids": [f"{group_id}-{i}"],
            "titles": [f"Sub {i}"],
            "estimated_pages": 100,
            "status": st,
        }
        for i, st in enumerate(statuses, start=1)
    ]
    save_split_progress(
        path,
        {
            "version": 1,
            "env": env,
            "group_id": group_id,
            "phase": phase,
            "total_pages": 100 * len(batches),
            "batches": batches,
        },
    )
    return path


class TestWaitSplitJobs(unittest.TestCase):
    def test_waits_until_all_groups_completed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = init_project(os.path.join(tmpdir, "p1"), "p1", test_space_key="TS")
            add_group(proj, group_id="G1", group_name="G1", source_type="zip_dir", pre_source_path="/tmp/z")
            add_group(proj, group_id="G2", group_name="G2", source_type="zip_dir", pre_source_path="/tmp/z")
            runs_dir = os.path.join(proj, "test", "runs")
            cp_g1 = get_batch_checkpoint_path(os.path.join(proj, "test", "checkpoints", "G1_checkpoint.json"), "pre", 2)

            _write_progress(runs_dir, "test", "G1", "pre", ["completed", "running"])
            os.makedirs(os.path.dirname(cp_g1), exist_ok=True)
            with open(cp_g1, "w", encoding="utf-8") as f:
                json.dump({"status": "IN_PROGRESS", "stats": {"pass1_completed": 20, "pass2_completed": 5}}, f)
            # G2 はまだ進捗ファイル未作成の状態からスタート

            logs = []
            sleep_calls = []

            def fake_sleep(sec):
                sleep_calls.append(sec)
                if len(sleep_calls) == 1:
                    _write_progress(runs_dir, "test", "G1", "pre", ["completed", "completed"])
                    _write_progress(runs_dir, "test", "G2", "pre", ["running"])
                elif len(sleep_calls) == 2:
                    _write_progress(runs_dir, "test", "G2", "pre", ["completed"])

            rc, summaries = wait_split_jobs.wait_for_split_groups(
                proj_dir=proj,
                group_ids=["G1", "G2"],
                env="test",
                phase="pre",
                interval_sec=5.0,
                sleep_fn=fake_sleep,
                print_fn=logs.append,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(len(sleep_calls), 2)
            self.assertTrue(all(s["overall_status"] == "completed" for s in summaries))
            joined = "\n".join(logs)
            self.assertIn("G2: missing", joined)
            self.assertIn("P1:20/P2:5", joined)
            self.assertIn("全ジョブが完了しました", joined)

    def test_fail_on_failed_flag_vs_default_continue(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = init_project(os.path.join(tmpdir, "p2"), "p2", test_space_key="TS")
            add_group(proj, group_id="G1", group_name="G1", source_type="zip_dir", pre_source_path="/tmp/z")
            runs_dir = os.path.join(proj, "prod", "runs")
            _write_progress(runs_dir, "prod", "G1", "pre", ["completed", "failed"])

            # --fail-on-failed 指定時は即 1 終了
            logs_fail = []
            rc_fail, _ = wait_split_jobs.wait_for_split_groups(
                proj_dir=proj,
                group_ids=["G1"],
                env="prod",
                phase="pre",
                fail_on_failed=True,
                sleep_fn=lambda _: self.fail("sleep should not be called"),
                print_fn=logs_fail.append,
            )
            self.assertEqual(rc_fail, 1)
            self.assertIn("失敗状態のグループを検知", "\n".join(logs_fail))

            # デフォルトは再開・完了まで待機継続
            def recover(_sec):
                _write_progress(runs_dir, "prod", "G1", "pre", ["completed", "completed"])

            rc_ok, _ = wait_split_jobs.wait_for_split_groups(
                proj_dir=proj,
                group_ids=["G1"],
                env="prod",
                phase="pre",
                fail_on_failed=False,
                sleep_fn=recover,
                print_fn=lambda _msg: None,
            )
            self.assertEqual(rc_ok, 0)

    def test_timeout_and_quiet_mode(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = init_project(os.path.join(tmpdir, "p3"), "p3", test_space_key="TS")
            add_group(proj, group_id="G1", group_name="G1", source_type="zip_dir", pre_source_path="/tmp/z")
            runs_dir = os.path.join(proj, "test", "runs")
            _write_progress(runs_dir, "test", "G1", "pre", ["running"])

            now = [0.0]
            logs = []

            def fake_mono():
                return now[0]

            def fake_sleep(sec):
                now[0] += sec

            rc, _ = wait_split_jobs.wait_for_split_groups(
                proj_dir=proj,
                group_ids=["G1"],
                env="test",
                phase="pre",
                interval_sec=10.0,
                timeout_sec=25.0,
                quiet=True,
                sleep_fn=fake_sleep,
                monotonic_fn=fake_mono,
                print_fn=logs.append,
            )
            self.assertEqual(rc, 124)
            # quiet=True のため変化のない途中ログは1回だけ、最後にタイムアウト行
            self.assertEqual(len(logs), 2)
            self.assertIn("タイムアウト", logs[-1])

    def test_cli_main_and_keyboard_interrupt(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = init_project(os.path.join(tmpdir, "p4"), "p4", test_space_key="TS")
            add_group(proj, group_id="G1", group_name="G1", source_type="zip_dir", pre_source_path="/tmp/z")
            runs_dir = os.path.join(proj, "test", "runs")
            _write_progress(runs_dir, "test", "G1", "pre", ["completed"])

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = wait_split_jobs.main(["p4", "G1", "--base-dir", tmpdir, "--env", "test"])
            self.assertEqual(rc, 0)
            self.assertIn("G1: completed 1/1 (100.0%)", buf.getvalue())

            with patch.object(wait_split_jobs, "wait_for_split_groups", side_effect=KeyboardInterrupt()):
                buf_int = io.StringIO()
                with contextlib.redirect_stdout(buf_int):
                    rc_int = wait_split_jobs.main(["p4", "G1", "--base-dir", tmpdir, "--env", "test"])
            self.assertEqual(rc_int, 130)


if __name__ == "__main__":
    unittest.main()
