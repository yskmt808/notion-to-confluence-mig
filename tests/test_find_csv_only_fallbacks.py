import os
import tempfile
import unittest
import zipfile

from scripts.find_csv_only_fallbacks import build_redo_commands, find_csv_only_fallbacks
from src.project_manager import add_group, init_project
from src.registry import save_registry_file


class TestFindCsvOnlyFallbacks(unittest.TestCase):
    def test_finds_fallback_dbs_excludes_manual_and_already_fixed(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_fb", base_dir=tmp, test_space_key="TESTSP", prod_space_key="PRODSP")
            for gid in ("G1", "G2"):
                zp = os.path.join(tmp, f"{gid}.zip")
                with zipfile.ZipFile(zp, "w") as zf:
                    zf.writestr("index.html", "<html></html>")
                add_group(proj_dir, gid, source_type="zip", pre_source_path=zp)

            # G1 の triage で db_manual を手動 csv_only 指定
            triage_dir = os.path.join(proj_dir, "triage")
            os.makedirs(triage_dir, exist_ok=True)
            with open(os.path.join(triage_dir, "G1_db_triage.csv"), "w", encoding="utf-8-sig") as f:
                f.write("db_id,db_title,migration_mode\n")
                f.write("11111111111111111111111111111111,ManualDB,csv_only\n")

            # registry: db_fixed は既に database として作成済み、db_date は page（フォールバック状態）
            reg_path = os.path.join(proj_dir, "test", "registry.json")
            save_registry_file(
                reg_path,
                {
                    "version": 1,
                    "nodes": {
                        "22222222222222222222222222222222": {"confluence_id": "502", "node_type": "database"},
                        "33333333333333333333333333333333": {"confluence_id": "503", "node_type": "page"},
                        "44444444444444444444444444444444": {"confluence_id": "504", "node_type": "page"},
                    },
                },
            )

            rep1 = os.path.join(proj_dir, "test", "runs", "20261229_010000_G1_pre_batch001_reports")
            rep2 = os.path.join(proj_dir, "test", "runs", "20261229_020000_G2_pre_reports")
            os.makedirs(rep1, exist_ok=True)
            os.makedirs(rep2, exist_ok=True)
            with open(os.path.join(rep1, "migration_issues_20261229_010000.md"), "w", encoding="utf-8") as f:
                f.write(
                    "- Failed to create native Confluence Database for [ManualDB] (ID: 11111111-1111-1111-1111-111111111111) (invalid date format). Falling back to csv_only Confluence page.\n"
                    "- Failed to create native Confluence Database for [FixedDB] (ID: 22222222-2222-2222-2222-222222222222) (invalid date format). Falling back to csv_only Confluence page.\n"
                    "- Failed to create native Confluence Database for [DateErrDB] (ID: 33333333-3333-3333-3333-333333333333) (HTTP 400 Invalid date: {'start': None}). Falling back to csv_only Confluence page.\n"
                )
            with open(os.path.join(rep2, "migration_issues_20261229_020000.md"), "w", encoding="utf-8") as f:
                f.write(
                    "- Failed to create native Confluence Database for [OtherErrDB] (ID: 44444444-4444-4444-4444-444444444444) (HTTP 500 internal error). Falling back to csv_only Confluence page.\n"
                )

            all_fb = find_csv_only_fallbacks(proj_dir, env="test")
            by_title = {r["title"]: r for r in all_fb}
            self.assertEqual(by_title["ManualDB"]["status"], "MANUAL_CSV_ONLY")
            self.assertEqual(by_title["FixedDB"]["status"], "ALREADY_FIXED")
            self.assertEqual(by_title["DateErrDB"]["status"], "NEEDS_REDO")
            self.assertTrue(by_title["DateErrDB"]["is_date_error"])
            self.assertEqual(by_title["OtherErrDB"]["status"], "NEEDS_REDO")
            self.assertFalse(by_title["OtherErrDB"]["is_date_error"])

            date_only = find_csv_only_fallbacks(proj_dir, env="test", only_date_errors=True)
            cmds = build_redo_commands("p_fb", "test", date_only, skip_attachments=True)
            self.assertEqual(
                cmds,
                [".venv/bin/python project.py redo-subtree p_fb G1 --env test --subtree-id 33333333-3333-3333-3333-333333333333 --skip-attachments --apply"],
            )


if __name__ == "__main__":
    unittest.main()
