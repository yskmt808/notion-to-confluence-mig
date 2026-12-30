import os
import tempfile
import unittest
import zipfile

from scripts.find_shared_folder_siblings import scan_zips_for_shared_folder_siblings


class TestFindSharedFolderSiblings(unittest.TestCase):
    def test_detects_four_split_zip_same_name_dbs_with_unsuffixed_folder(self):
        id_2025 = "1c6d000000000000000000000000a393"
        id_2024 = "1f87000000000000000000000000fcd4"
        with tempfile.TemporaryDirectory() as tmp:
            z1 = os.path.join(tmp, "part1.zip")
            z2 = os.path.join(tmp, "part2.zip")
            z3 = os.path.join(tmp, "part3.zip")
            z4 = os.path.join(tmp, "part4.zip")

            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr(f"Parent/同名DB {id_2025}.csv", "Name\nRow2025A\n")
                zf.writestr(f"Parent/同名DB {id_2024}.csv", "Name\nRow2024B\n")
                zf.writestr("Parent/同名DB 1f87-fcd4/R1 aaaa0000000000000000000000000001.html", "<html/>")
                # 競合しない通常DBは検出されないこと
                zf.writestr("Parent/単独DB 99990000000000000000000000009999.csv", "Name\nOnly\n")
                zf.writestr("Parent/単独DB/O1 bbbb0000000000000000000000000001.html", "<html/>")
            with zipfile.ZipFile(z2, "w") as zf:
                zf.writestr("Parent/同名DB/Row2025A aaaa0000000000000000000000000002.html", "<html/>")
                zf.writestr("Parent/同名DB 1c6d-a393/R2 aaaa0000000000000000000000000003.html", "<html/>")
            with zipfile.ZipFile(z3, "w") as zf:
                zf.writestr("Parent/同名DB/Row2024B aaaa0000000000000000000000000004.html", "<html/>")
                zf.writestr("Parent/同名DB 1f87-fcd4/R3 aaaa0000000000000000000000000005.html", "<html/>")
            with zipfile.ZipFile(z4, "w") as zf:
                zf.writestr("Parent/同名DB/Row2024C aaaa0000000000000000000000000006.html", "<html/>")

            findings = scan_zips_for_shared_folder_siblings(
                [z1, z2, z3, z4],
                triage_modes={id_2025: "static_table", id_2024: "aggregated"},
            )
            self.assertEqual(len(findings), 1)
            f = findings[0]
            self.assertEqual(f["canon_path"], "Parent/同名DB")
            self.assertEqual(f["db_csv_count"], 2)
            self.assertEqual(f["unsuffixed_html_total"], 3)
            self.assertEqual(
                f["unsuffixed_dir_html_counts"],
                {"part2.zip": 1, "part3.zip": 1, "part4.zip": 1},
            )
            modes = {s["short"]: s["triage_mode"] for s in f["siblings"]}
            self.assertEqual(modes, {"1c6d-a393": "static_table", "1f87-fcd4": "aggregated"})


if __name__ == "__main__":
    unittest.main()
