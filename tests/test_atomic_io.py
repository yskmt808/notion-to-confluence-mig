import os
import tempfile
import unittest
from unittest.mock import patch

from src.atomic_io import atomic_write_text, replace_file_with_retry
from src.registry import load_registry_file, save_registry_file


def _win_perm_err(winerr: int, msg: str) -> PermissionError:
    err = PermissionError(13, msg)
    err.winerror = winerr
    return err


class TestAtomicIoResilience(unittest.TestCase):
    def test_replace_retries_on_transient_winerror5_and_32(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src = os.path.join(tmpdir, "src.tmp")
            dst = os.path.join(tmpdir, "dst.json")
            with open(src, "w", encoding="utf-8") as f:
                f.write('{"ok":true}')

            real_replace = os.replace
            calls = {"n": 0}

            def flaky_replace(s, d):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise _win_perm_err(5, "[WinError 5] アクセスが拒否されました。")
                if calls["n"] == 2:
                    raise _win_perm_err(32, "[WinError 32] プロセスはファイルにアクセスできません。")
                return real_replace(s, d)

            with patch("src.atomic_io.time.sleep") as mock_sleep:
                replace_file_with_retry(src, dst, replace_fn=flaky_replace)

            self.assertEqual(calls["n"], 3)
            self.assertEqual(mock_sleep.call_count, 2)
            self.assertFalse(os.path.exists(src))
            with open(dst, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), '{"ok":true}')

    def test_winerror5_after_completed_replace_recovers_when_dst_matches(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            real_replace = os.replace

            def replace_succeeds_then_raises_winerror5(s, d):
                real_replace(s, d)
                raise _win_perm_err(5, "[WinError 5] アクセスが拒否されました。")

            with patch("src.atomic_io.os.replace", side_effect=replace_succeeds_then_raises_winerror5), \
                 patch("src.atomic_io.time.sleep"):
                save_registry_file(
                    reg_path,
                    {
                        "nodes": {"abc": {"notion_id": "abc", "confluence_id": "123", "title": "T"}},
                        "unresolved_references": [],
                        "resolved_references": [],
                    },
                )

            loaded = load_registry_file(reg_path)
            self.assertEqual(loaded["nodes"]["abc"]["confluence_id"], "123")

    def test_vanished_tmp_without_dst_update_triggers_full_rewrite_recovery(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "data.json")
            with open(target, "w", encoding="utf-8") as f:
                f.write('{"version":0}')

            real_replace = os.replace
            calls = {"n": 0}

            def delete_tmp_and_fail_first(s, d):
                calls["n"] += 1
                if calls["n"] == 1:
                    if os.path.exists(s):
                        os.remove(s)
                    raise _win_perm_err(5, "[WinError 5] アクセスが拒否されました。")
                return real_replace(s, d)

            with patch("src.atomic_io.os.replace", side_effect=delete_tmp_and_fail_first), \
                 patch("src.atomic_io.time.sleep"):
                atomic_write_text(target, '{"version":1}')

            self.assertEqual(calls["n"], 2)
            with open(target, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), '{"version":1}')

    def test_persistent_winerror5_raises_and_cleans_up_temp_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "registry.json")
            with patch("src.atomic_io.os.replace", side_effect=_win_perm_err(5, "[WinError 5] denied")), \
                 patch("src.atomic_io.time.sleep"):
                with self.assertRaises(PermissionError):
                    atomic_write_text(target, '{"x":1}', max_retries=2, max_write_attempts=1)

            leftovers = [n for n in os.listdir(tmpdir) if n.endswith(".tmp")]
            self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
