import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

from scripts.cleanup_zip_delta_registry import (
    main as cleanup_zip_main,
    parse_zip_delta_manifest_created_nodes,
    parse_zip_delta_report_created_nodes,
)
from src.delta_planner import load_snapshot, save_snapshot
from src.project_manager import add_group, get_env_paths, init_project
from src.registry import load_registry_file, save_registry_file


def _mk_id(ch: str) -> str:
    return ch * 32


class TestCleanupZipDeltaRegistry(unittest.TestCase):
    def test_parse_report_and_manifest_skips_newer_via_api_and_applies_cleanup(self):
        db_top = _mk_id("a")
        db_ok = _mk_id("b")
        pg_new = _mk_id("c")
        pg_upd = _mk_id("d")
        db_via_api = _mk_id("e")
        db_top_uuid = f"{db_top[:8]}-{db_top[8:12]}-{db_top[12:16]}-{db_top[16:20]}-{db_top[20:]}"

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("pz1", base_dir=tmp, prod_space_key="SP")
            add_group(proj_dir, group_id="g1", group_name="Group1")
            paths = get_env_paths(proj_dir, "prod", "g1")
            os.makedirs(paths["runs_dir"], exist_ok=True)

            # ZIP 差分実行（20261226_120000）
            zip_run_dir = os.path.join(paths["runs_dir"], "20261226_120000_g1_final")
            os.makedirs(zip_run_dir, exist_ok=True)
            manifest_path = os.path.join(zip_run_dir, "run_manifest.json")
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "group_id": "g1",
                        "phase": "final",
                        "created_nodes": [
                            {"notion_id": db_top, "confluence_id": "conf-db-top", "title": "TopDB", "node_type": "database"},
                            {"notion_id": db_top, "confluence_id": "conf-wrap-top", "title": "TopDB (wrapper)", "node_type": "page"},
                            {"notion_id": db_ok, "confluence_id": "conf-db-ok", "title": "NestedDB", "node_type": "database"},
                            {"notion_id": pg_new, "confluence_id": "conf-new-p", "title": "NewPage", "node_type": "page"},
                        ],
                    },
                    f,
                )

            report_path = os.path.join(paths["runs_dir"], "20261226_120000_g1_final_delta_report.md")
            with open(report_path, "w", encoding="utf-8") as f:
                f.write(
                    "# 差分転送レポート\n\n"
                    "## 手動操作が必要な項目（要対応）\n\n"
                    "### 3. 親ページ未特定のためスペース最上位に配置された要素 (1 件)\n\n"
                    f"- [ ] [database] **TopDB** (Notion: `{db_top}` / Confluence: `conf-db-top` / 元親ID: `空`)\n\n"
                    "## 自動反映済み一覧\n\n"
                    "### 更新ページ (1 件)\n"
                    f"- **UpdatedPage** (`{pg_upd}` -> `conf-upd`)\n\n"
                    "### 新規作成ページ (1 件)\n"
                    f"- **NewPage** (`{pg_new}` -> `conf-new-p`, parent=`conf-p1`)\n\n"
                    "### 新規作成DB (1 件)\n"
                    f"- **NestedDB** (`{db_ok}` -> `conf-db-ok`, mode=`aggregated`, parent=`conf-p1`)\n"
                )

            # より新しい via-api 実行が存在しても ZIP 差分レポート側が優先されること
            via_run_dir = os.path.join(paths["runs_dir"], "20261226_150000_g1_final")
            os.makedirs(via_run_dir, exist_ok=True)
            with open(os.path.join(via_run_dir, "run_manifest.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "group_id": "g1",
                        "phase": "final",
                        "created_nodes": [
                            {"notion_id": db_via_api, "confluence_id": "conf-via", "title": "ViaApiDB", "node_type": "database"},
                        ],
                    },
                    f,
                )
            with open(os.path.join(paths["runs_dir"], "20261226_150000_g1_final_via_api_report.md"), "w", encoding="utf-8") as f:
                f.write("# via-api\n")

            parsed_m = parse_zip_delta_manifest_created_nodes(manifest_path)
            self.assertEqual(parsed_m[db_top]["node_type"], "database")
            self.assertEqual(parsed_m[db_top]["confluence_id"], "conf-db-top")

            parsed_r = parse_zip_delta_report_created_nodes(report_path)
            self.assertNotIn(pg_upd, parsed_r)
            self.assertEqual(parsed_r[db_top]["is_top_level"], "true")
            self.assertEqual(parsed_r[db_ok]["is_top_level"], "false")
            self.assertEqual(parsed_r[pg_new]["is_top_level"], "false")

            save_registry_file(
                paths["registry"],
                {
                    "version": 1,
                    "nodes": {
                        db_top: {"confluence_id": "conf-db-top", "title": "TopDB", "node_type": "database"},
                        f"{db_top}__wrapper": {"confluence_id": "conf-wrap-top", "title": "TopDB (wrapper)", "node_type": "page"},
                        f"{db_top}__details": {"confluence_id": "conf-det-top", "title": "TopDB - 詳細", "node_type": "page"},
                        db_ok: {"confluence_id": "conf-db-ok", "title": "NestedDB", "node_type": "database"},
                        pg_new: {"confluence_id": "conf-new-p", "title": "NewPage", "node_type": "page"},
                        pg_upd: {"confluence_id": "conf-upd", "title": "UpdatedPage", "node_type": "page"},
                        db_via_api: {"confluence_id": "conf-via", "title": "ViaApiDB", "node_type": "database"},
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
                    "captured_at": "2026-12-26T00:00:00+00:00",
                    "nodes": {
                        db_top: {"notion_id": db_top, "node_type": "database"},
                        db_ok: {"notion_id": db_ok, "node_type": "database"},
                    },
                },
            )

            # DRY-RUN
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc1 = cleanup_zip_main([
                    "pz1", "g1", "--base-dir", tmp, "--env", "prod", "--phase", "final",
                    "--types", "db", "--only-top-level",
                ])
            self.assertEqual(rc1, 0)
            self.assertIn("TopDB", buf.getvalue())
            self.assertNotIn("NestedDB", buf.getvalue())
            self.assertNotIn("ViaApiDB", buf.getvalue())
            self.assertIn(db_top, load_registry_file(paths["registry"])["nodes"])

            # APPLY
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cleanup_zip_main([
                    "pz1", "g1", "--base-dir", tmp, "--env", "prod", "--phase", "final",
                    "--types", "db", "--only-top-level", "--apply",
                ])
            self.assertEqual(rc2, 0)
            self.assertNotIn("--via-api", buf2.getvalue())

            reg_after = load_registry_file(paths["registry"])["nodes"]
            self.assertNotIn(db_top, reg_after)
            self.assertNotIn(f"{db_top}__wrapper", reg_after)
            self.assertNotIn(f"{db_top}__details", reg_after)
            self.assertIn(db_ok, reg_after)
            self.assertIn(pg_new, reg_after)
            self.assertIn(pg_upd, reg_after)
            self.assertIn(db_via_api, reg_after)

            with open(paths["checkpoint"], "r", encoding="utf-8") as f:
                cp_after = json.load(f)["nodes"]
            self.assertNotIn(db_top_uuid, cp_after)
            self.assertIn(db_ok, cp_after)

            snap_after = load_snapshot(paths["snapshot"])["nodes"]
            self.assertNotIn(db_top, snap_after)
            self.assertIn(db_ok, snap_after)

            baks = [fn for fn in os.listdir(os.path.dirname(paths["registry"])) if ".bak_" in fn]
            self.assertTrue(baks)

    def test_delete_confluence_static_table_and_preserves_failed(self):
        db_static = _mk_id("a")
        db_fail = _mk_id("b")

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("pz2", base_dir=tmp, prod_space_key="SP")
            add_group(proj_dir, group_id="g1", group_name="Group1")
            paths = get_env_paths(proj_dir, "prod", "g1")
            os.makedirs(paths["runs_dir"], exist_ok=True)
            report_path = os.path.join(paths["runs_dir"], "20261226_130000_g1_final_delta_report.md")
            with open(report_path, "w", encoding="utf-8") as f:
                f.write(
                    "## 自動反映済み一覧\n\n"
                    "### 新規作成DB (2 件)\n"
                    f"- **StaticDB** (`{db_static}` -> `conf-static`, mode=`static_table`, parent=`p1`)\n"
                    f"- **FailDB** (`{db_fail}` -> `conf-fail`, mode=`aggregated`, parent=`p1`)\n"
                )
            save_registry_file(
                paths["registry"],
                {
                    "version": 1,
                    "nodes": {
                        db_static: {"confluence_id": "conf-static", "title": "StaticDB", "node_type": "page"},
                        f"{db_static}__details": {"confluence_id": "conf-det", "title": "StaticDB - 詳細", "node_type": "page"},
                        db_fail: {"confluence_id": "conf-fail", "title": "FailDB", "node_type": "database"},
                    },
                },
            )

            mock_cli = MagicMock()
            mock_cli.delete_page.return_value = True
            mock_cli.delete_database.return_value = False
            mock_cli.last_delete_status = 500

            buf = io.StringIO()
            with patch("scripts.cleanup_zip_delta_registry._build_delete_client_from_env", return_value=mock_cli), \
                 redirect_stdout(buf):
                rc = cleanup_zip_main([
                    "pz2", "g1", "--base-dir", tmp, "--env", "prod", "--phase", "final",
                    "--delete-confluence", "--apply",
                ])

            self.assertEqual(rc, 0)
            deleted_pages = [c.args[0] for c in mock_cli.delete_page.call_args_list]
            deleted_dbs = [c.args[0] for c in mock_cli.delete_database.call_args_list]
            self.assertEqual(deleted_pages, ["conf-det", "conf-static"])
            self.assertEqual(deleted_dbs, ["conf-fail"])

            reg_after = load_registry_file(paths["registry"])["nodes"]
            self.assertNotIn(db_static, reg_after)
            self.assertNotIn(f"{db_static}__details", reg_after)
            self.assertIn(db_fail, reg_after)


if __name__ == "__main__":
    unittest.main()
