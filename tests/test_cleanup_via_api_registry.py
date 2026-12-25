import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
import io

from scripts.cleanup_via_api_registry import (
    cleanup_via_api_targets,
    main as cleanup_main,
    parse_via_api_log_created_nodes,
)
from src.delta_planner import load_snapshot, save_snapshot
from src.project_manager import add_group, get_env_paths, init_project
from src.registry import load_registry_file, save_registry_file


def _mk_id(ch: str) -> str:
    return ch * 32


class TestCleanupViaApiRegistry(unittest.TestCase):
    def test_parse_log_and_cleanup_dry_run_and_apply(self):
        db_top = _mk_id("a")
        db_ok = _mk_id("b")
        pg_new = _mk_id("c")
        pg_upd = _mk_id("d")
        db_top_uuid = f"{db_top[:8]}-{db_top[8:12]}-{db_top[12:16]}-{db_top[16:20]}-{db_top[20:]}"

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p1", base_dir=tmp, prod_space_key="SP")
            add_group(proj_dir, group_id="g1", group_name="Group1")
            paths = get_env_paths(proj_dir, "prod", "g1")
            os.makedirs(paths["runs_dir"], exist_ok=True)

            log_path = os.path.join(paths["runs_dir"], "20261225_140000_g1_final_via_api.log")
            with open(log_path, "w", encoding="utf-8") as f:
                f.write(f"14:00:01 [INFO] [Step 3/4] [1/3] 更新完了: [Existing] ({pg_upd} -> conf-upd)\n")
                f.write(f"14:00:02 [INFO] [Step 3/4] [2/3] 新規ページ作成中: [NewPage] ({pg_new}, parent=conf-p1)\n")
                f.write(f"14:00:03 [INFO] [Step 3/4] [2/3] 新規作成完了: [NewPage] ({pg_new} -> conf-new-p)\n")
                f.write(f"14:00:04 [WARNING] [Step 3/4] [1/2] 新規DB [TopDB] ({db_top}) の親ページを特定できないためスペース最上位に配置します (parent_notion_id=)\n")
                f.write(f"14:00:04 [INFO] [Step 3/4] [1/2] 新規DB抽出・作成開始: [TopDB] ({db_top}, mode=static_table (通常ページ), parent=None)\n")
                f.write(f"14:00:05 [INFO] [Step 3/4] [1/2] 新規DB作成完了: [TopDB] ({db_top} -> conf-db-top, mode=static_table)\n")
                f.write(f"14:00:06 [INFO] [Step 3/4] [2/2] 新規DB抽出・作成開始: [NestedDB] ({db_ok}, mode=aggregated, parent=conf-p1)\n")
                f.write(f"14:00:07 [INFO] [Step 3/4] [2/2] 新規DB作成完了: [NestedDB] ({db_ok} -> conf-db-ok, mode=aggregated)\n")

            parsed = parse_via_api_log_created_nodes(log_path)
            self.assertNotIn(pg_upd, parsed)
            self.assertEqual(set(parsed.keys()), {pg_new, db_top, db_ok})
            self.assertEqual(parsed[db_top]["is_top_level"], "true")
            self.assertEqual(parsed[db_ok]["is_top_level"], "false")

            save_registry_file(
                paths["registry"],
                {
                    "version": 1,
                    "nodes": {
                        db_top: {"confluence_id": "conf-db-top", "title": "TopDB", "node_type": "page"},
                        f"{db_top}__details": {"confluence_id": "conf-det", "title": "TopDB - 詳細", "node_type": "page"},
                        db_ok: {"confluence_id": "conf-db-ok", "title": "NestedDB", "node_type": "database"},
                        pg_new: {"confluence_id": "conf-new-p", "title": "NewPage", "node_type": "page"},
                        pg_upd: {"confluence_id": "conf-upd", "title": "Existing", "node_type": "page"},
                    },
                },
            )
            with open(paths["checkpoint"], "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "nodes": {
                            db_top_uuid: {"confluence_id": "conf-db-top", "pass1_done": True},
                            db_ok: {"confluence_id": "conf-db-ok", "pass1_done": True},
                        }
                    },
                    f,
                )
            save_snapshot(
                paths["snapshot"],
                {
                    "version": 1,
                    "captured_at": "2026-12-20T00:00:00+00:00",
                    "nodes": {
                        db_top: {"notion_id": db_top, "node_type": "database"},
                        db_ok: {"notion_id": db_ok, "node_type": "database"},
                    },
                },
            )

            # DRY-RUN (--types db --only-top-level): 書き換えない
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc1 = cleanup_main([
                    "p1", "g1", "--base-dir", tmp, "--env", "prod", "--phase", "final",
                    "--types", "db", "--only-top-level",
                ])
            self.assertEqual(rc1, 0)
            self.assertIn("TopDB", buf.getvalue())
            self.assertNotIn("NestedDB", buf.getvalue())
            self.assertIn(db_top, load_registry_file(paths["registry"])["nodes"])

            # APPLY: TopDB (+ __details) のみ削除し、バックアップ作成
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cleanup_main([
                    "p1", "g1", "--base-dir", tmp, "--env", "prod", "--phase", "final",
                    "--types", "db", "--only-top-level", "--apply",
                ])
            self.assertEqual(rc2, 0)
            reg_after = load_registry_file(paths["registry"])["nodes"]
            self.assertNotIn(db_top, reg_after)
            self.assertNotIn(f"{db_top}__details", reg_after)
            self.assertIn(db_ok, reg_after)
            self.assertIn(pg_new, reg_after)
            self.assertIn(pg_upd, reg_after)

            with open(paths["checkpoint"], "r", encoding="utf-8") as f:
                cp_after = json.load(f)["nodes"]
            self.assertNotIn(db_top_uuid, cp_after)
            self.assertIn(db_ok, cp_after)

            snap_after = load_snapshot(paths["snapshot"])["nodes"]
            self.assertNotIn(db_top, snap_after)
            self.assertIn(db_ok, snap_after)

            baks = [fn for fn in os.listdir(os.path.dirname(paths["registry"])) if ".bak_" in fn]
            self.assertTrue(baks)

    def test_delete_confluence_handles_static_table_as_page_and_preserves_failed_in_registry(self):
        from unittest.mock import MagicMock, patch

        db_static = _mk_id("a")
        db_native = _mk_id("b")
        db_fail = _mk_id("c")

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p2", base_dir=tmp, prod_space_key="SP")
            add_group(proj_dir, group_id="g1", group_name="Group1")
            paths = get_env_paths(proj_dir, "prod", "g1")
            os.makedirs(paths["runs_dir"], exist_ok=True)
            log_path = os.path.join(paths["runs_dir"], "20261225_150000_g1_final_via_api.log")
            with open(log_path, "w", encoding="utf-8") as f:
                f.write(f"15:00:01 [INFO] [Step 3/4] [1/3] 新規DB作成完了: [StaticDB] ({db_static} -> conf-static, mode=static_table)\n")
                f.write(f"15:00:02 [INFO] [Step 3/4] [2/3] 新規DB作成完了: [NativeDB] ({db_native} -> conf-native, mode=aggregated)\n")
                f.write(f"15:00:03 [INFO] [Step 3/4] [3/3] 新規DB作成完了: [FailDB] ({db_fail} -> conf-fail, mode=aggregated)\n")
            save_registry_file(
                paths["registry"],
                {
                    "version": 1,
                    "nodes": {
                        db_static: {"confluence_id": "conf-static", "title": "StaticDB", "node_type": "page"},
                        db_native: {"confluence_id": "conf-native", "title": "NativeDB", "node_type": "database"},
                        f"{db_native}__details": {"confluence_id": "conf-det", "title": "NativeDB - 詳細", "node_type": "page"},
                        db_fail: {"confluence_id": "conf-fail", "title": "FailDB", "node_type": "database"},
                    },
                },
            )

            mock_cli = MagicMock()
            mock_cli.delete_page.side_effect = lambda cid: True
            def _del_db(cid):
                if cid == "conf-fail":
                    mock_cli.last_delete_status = 500
                    return False
                mock_cli.last_delete_status = 204
                return True
            mock_cli.delete_database.side_effect = _del_db
            mock_cli.last_delete_status = 204

            buf = io.StringIO()
            with patch("scripts.cleanup_via_api_registry._build_delete_client_from_env", return_value=mock_cli), \
                 redirect_stdout(buf):
                rc = cleanup_main([
                    "p2", "g1", "--base-dir", tmp, "--env", "prod", "--phase", "final",
                    "--types", "db", "--delete-confluence", "--apply",
                ])

            self.assertEqual(rc, 0)
            deleted_pages = [c.args[0] for c in mock_cli.delete_page.call_args_list]
            deleted_dbs = [c.args[0] for c in mock_cli.delete_database.call_args_list]
            self.assertIn("conf-det", deleted_pages)
            self.assertIn("conf-static", deleted_pages)
            self.assertIn("conf-native", deleted_dbs)
            self.assertIn("conf-fail", deleted_dbs)
            # 失敗した FailDB はレジストリに保持されること
            reg_after = load_registry_file(paths["registry"])["nodes"]
            self.assertNotIn(db_static, reg_after)
            self.assertNotIn(db_native, reg_after)
            self.assertNotIn(f"{db_native}__details", reg_after)
            self.assertIn(db_fail, reg_after)


if __name__ == "__main__":
    unittest.main()
