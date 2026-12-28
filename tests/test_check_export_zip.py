import csv
import json
import os
import tempfile
import unittest
import zipfile
from unittest.mock import MagicMock

from scripts import check_export_zip as cez
from src.extractor import PageNode


class TestCheckExportZip(unittest.TestCase):
    def test_check_zip_archives_detects_corrupt_and_zero_byte(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_zip = os.path.join(tmp, "bad.zip")
            with open(bad_zip, "wb") as f:
                f.write(b"not a zip")
            rep_bad = cez.check_zip_archives([bad_zip], verify_crc=True)
            self.assertEqual(len(rep_bad["corrupt_zips"]), 1)
            verdict, fails, _ = cez.evaluate_verdict(rep_bad, {})
            self.assertEqual(verdict, "FAIL")
            self.assertTrue(fails)

            warn_zip = os.path.join(tmp, "warn.zip")
            with zipfile.ZipFile(warn_zip, "w") as zf:
                zf.writestr("empty.html", "")
                zf.writestr("empty.csv", "")
                zf.writestr("ok.html", "<html><body>" + ("x" * 100) + "</body></html>")
            rep_warn = cez.check_zip_archives([warn_zip], verify_crc=True)
            self.assertEqual(rep_warn["corrupt_zips"], [])
            self.assertEqual(rep_warn["crc_errors"], [])
            self.assertEqual(rep_warn["zero_byte_html"], ["empty.html"])
            self.assertEqual(rep_warn["zero_byte_csv"], ["empty.csv"])
            verdict2, _, warns2 = cez.evaluate_verdict(rep_warn, {})
            self.assertEqual(verdict2, "WARN")
            self.assertEqual(len(warns2), 2)

    def test_analyze_extracted_tree_detects_partial_html_and_registry_exclusion(self):
        row1 = PageNode(id="aaaa1111-0000-0000-0000-000000000001", title="R1", node_type="database_row")
        setattr(row1, "_source_html_path", "DB/R1.html")
        row2 = PageNode(id="aaaa1111-0000-0000-0000-000000000002", title="R2", node_type="database_row")
        db = PageNode(id="dddd1111-0000-0000-0000-000000000001", title="MyDB", node_type="database", children=[row1, row2])

        ext_page_id = "eeee1111-0000-0000-0000-000000000001"
        missing_child_id = "cccc1111-0000-0000-0000-000000000001"
        root = PageNode(
            id="00000000-0000-0000-0000-000000000001",
            title="Root",
            node_type="page",
            blocks=[
                {"id": missing_child_id, "type": "child_page", "child_page": {"title": "MissingChild"}},
                {
                    "id": "b1",
                    "type": "link_to_page",
                    "link_to_page": {"page_id": ext_page_id},
                },
                {
                    "id": "img1",
                    "type": "image",
                    "_attachment_missing_in_zip": True,
                    "_missing_attachment_warning": "missing foo.png",
                    "_filename": "foo.png",
                },
            ],
            children=[db],
        )

        # レジストリなし: missing_child + ext_page の両方が未解決
        db_stats, summary = cez.analyze_extracted_tree(root)
        self.assertEqual(len(db_stats), 1)
        self.assertEqual(db_stats[0]["total_rows"], 2)
        self.assertEqual(db_stats[0]["with_html_rows"], 1)
        self.assertEqual(db_stats[0]["without_html_rows"], 1)
        self.assertTrue(db_stats[0]["partial_html"])
        self.assertEqual(summary["partial_html_dbs_count"], 1)
        self.assertEqual(len(summary["missing_attachments"]), 1)

        # レジストリで ext_page_id が既知なら unresolved_page_refs から除外される
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = os.path.join(tmp, "registry.json")
            with open(reg_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "nodes": {
                            ext_page_id: {
                                "notion_id": ext_page_id,
                                "title": "OtherGroupPage",
                                "node_type": "page",
                                "confluence_id": "999",
                            }
                        }
                    },
                    f,
                )
            _, summary2 = cez.analyze_extracted_tree(root, registry_path=reg_path)
            self.assertEqual(len(summary2["unresolved_page_refs"]), 0)
            self.assertEqual(len(summary2["missing_child_pages"]), 1)
            self.assertEqual(summary2["missing_child_pages"][0]["target_id"], missing_child_id)

    def test_run_api_checks_respects_threshold_20_and_samples_missing_html(self):
        def _make_db(db_id: str, title: str, total: int, with_html: int):
            rows = []
            for i in range(total):
                rid = f"{i+1:08x}-0000-0000-0000-000000000000"
                rows.append({"id": rid, "norm_id": rid.replace("-", ""), "title": f"Row{i+1}"})
            without = rows[with_html:]
            return {
                "db_id": db_id,
                "norm_id": db_id.replace("-", ""),
                "title": title,
                "path": title,
                "total_rows": total,
                "with_html_rows": with_html,
                "without_html_rows": len(without),
                "partial_html": 0 < with_html < total,
                "row_norm_ids": [r["norm_id"] for r in rows],
                "sample_candidate_rows": without,
            }

        db_small = _make_db("11111111-0000-0000-0000-000000000001", "Small19", 19, 0)
        db_ok_20 = _make_db("22222222-0000-0000-0000-000000000002", "Ok20", 20, 0)
        db_miss = _make_db("33333333-0000-0000-0000-000000000003", "MissingDetail", 20, 5)
        db_403 = _make_db("44444444-0000-0000-0000-000000000004", "Forbidden", 25, 0)

        checker = MagicMock(spec=cez.LightweightNotionChecker)

        def _fake_query(db_id: str, max_pages: int = 50):
            if db_id == db_ok_20["db_id"]:
                return {"status": "ok", "row_ids": set(db_ok_20["row_norm_ids"]), "truncated": False, "pages_fetched": 1}
            if db_id == db_miss["db_id"]:
                # API側には余分な1行がある
                extra = "ffffffff000000000000000000000099"
                return {
                    "status": "ok",
                    "row_ids": set(db_miss["row_norm_ids"]) | {extra},
                    "truncated": False,
                    "pages_fetched": 1,
                }
            if db_id == db_403["db_id"]:
                return {"status": "skipped_inaccessible", "http_status": 403, "row_ids": set(), "truncated": False, "pages_fetched": 0}
            raise AssertionError(f"Unexpected query for {db_id}")

        def _fake_body(row_id: str):
            # MissingDetail の先頭欠損行だけ本文ありと返す
            if row_id == db_miss["sample_candidate_rows"][0]["id"]:
                return {"status": "ok", "has_body": True}
            return {"status": "ok", "has_body": False}

        checker.query_database_row_ids.side_effect = _fake_query
        checker.check_row_has_body.side_effect = _fake_body

        summary = cez.run_api_checks_on_dbs(
            [db_small, db_ok_20, db_miss, db_403],
            checker=checker,
            row_threshold=20,
            sample_size=5,
        )
        self.assertEqual(db_small["api_check"]["status"], "below_threshold")
        self.assertEqual(db_403["api_check"]["status"], "skipped_inaccessible")
        self.assertEqual(summary["checked_dbs"], 2)
        self.assertEqual(summary["skipped_dbs"], 1)
        self.assertEqual(len(summary["row_count_mismatch_dbs"]), 1)
        self.assertEqual(summary["row_count_mismatch_dbs"][0]["missing_in_zip_count"], 1)
        self.assertEqual(len(summary["confirmed_missing_html_dbs"]), 1)
        self.assertEqual(summary["confirmed_missing_html_dbs"][0]["sampled"], 5)
        self.assertEqual(len(summary["confirmed_missing_html_dbs"][0]["confirmed_rows"]), 1)

        verdict, fails, _ = cez.evaluate_verdict(
            {"corrupt_zips": [], "crc_errors": []},
            {"missing_child_pages": [], "partial_html_dbs_count": 0, "missing_attachments": []},
            summary,
        )
        self.assertEqual(verdict, "FAIL")
        self.assertEqual(len(fails), 2)

    def test_run_api_checks_handles_synthetic_ids_for_bodyless_and_missing_html_dbs(self):
        # WBS パターン: ZIP=20(実UUID=5 + 仮ID=15), API=20, 本文なし -> OK（誤検知しない）
        real_wbs = [f"{i+1:08x}000000000000000000000000" for i in range(5)]
        api_only_wbs = [f"aa{i+1:06x}000000000000000000000000" for i in range(15)]
        db_wbs = {
            "db_id": "11111111-1111-1111-1111-111111111111",
            "norm_id": "11111111111111111111111111111111",
            "title": "WBS",
            "path": "WBS",
            "total_rows": 20,
            "with_html_rows": 5,
            "without_html_rows": 15,
            "partial_html": True,
            "row_norm_ids": real_wbs + [f"11111111111111111111111111111111_row_{i}" for i in range(15)],
            "sample_candidate_rows": [{"id": f"db_row_{i}", "norm_id": f"db_row_{i}", "title": f"Row{i}"} for i in range(15)],
        }
        # 課題管理パターン: ZIP=20(実UUID=2 + 仮ID=18), API=20, 仮ID側の実UUIDをサンプリングして本文あり検知 -> FAIL
        real_issue = [f"{i+1:08x}000000000000000000000001" for i in range(2)]
        api_only_issue = [f"bb{i+1:06x}000000000000000000000001" for i in range(18)]
        db_issue = {
            "db_id": "22222222-2222-2222-2222-222222222222",
            "norm_id": "22222222222222222222222222222222",
            "title": "課題管理",
            "path": "課題管理",
            "total_rows": 20,
            "with_html_rows": 2,
            "without_html_rows": 18,
            "partial_html": True,
            "row_norm_ids": real_issue + [f"22222222222222222222222222222222_row_{i}" for i in range(18)],
            "sample_candidate_rows": [{"id": f"issue_row_{i}", "norm_id": f"issue_row_{i}", "title": f"I{i}"} for i in range(18)],
        }

        checker = MagicMock(spec=cez.LightweightNotionChecker)
        checker.query_database_row_ids.side_effect = [
            {"status": "ok", "row_ids": set(real_wbs + api_only_wbs), "truncated": False, "pages_fetched": 1},
            {"status": "ok", "row_ids": set(real_issue + api_only_issue), "truncated": False, "pages_fetched": 1},
        ]

        def _fake_body(row_id: str):
            return {"status": "ok", "has_body": row_id in api_only_issue}

        checker.check_row_has_body.side_effect = _fake_body
        summary = cez.run_api_checks_on_dbs([db_wbs, db_issue], checker=checker, row_threshold=20, sample_size=5)

        self.assertEqual(db_wbs["api_check"]["synthetic_row_count"], 15)
        self.assertEqual(db_wbs["api_check"]["missing_in_zip_count"], 0)
        self.assertEqual(db_wbs["api_check"]["sampled_missing_html"], 5)
        self.assertEqual(len(db_wbs["api_check"]["confirmed_missing_html_rows"]), 0)

        self.assertEqual(db_issue["api_check"]["missing_in_zip_count"], 0)
        self.assertEqual(db_issue["api_check"]["sampled_missing_html"], 5)
        self.assertEqual(len(db_issue["api_check"]["confirmed_missing_html_rows"]), 5)
        self.assertEqual(summary["row_count_mismatch_dbs"], [])
        self.assertEqual(len(summary["confirmed_missing_html_dbs"]), 1)
        self.assertEqual(summary["confirmed_missing_html_dbs"][0]["title"], "課題管理")

    def test_cli_outputs_json_and_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            zp = os.path.join(tmp, "sample.zip")
            html_body = (
                "<html><head><title>Root Page</title></head>"
                "<body><article><header><h1 class=\"page-title\">Root Page</h1></header>"
                "<div class=\"page-body\"><p>Hello world content padding " + ("a" * 80) + "</p></div>"
                "</article></body></html>"
            )
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr("Root Page 0123456789abcdef0123456789abcdef.html", html_body)

            json_out = os.path.join(tmp, "report.json")
            csv_out = os.path.join(tmp, "report.csv")
            rc = cez.main(["--zip", zp, "--json-out", json_out, "--csv-out", csv_out])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(json_out))
            with open(json_out, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["verdict"], "OK")
            self.assertEqual(data["tree"]["total_pages"], 1)
            # DBが0件なので CSV は出力されなくてよい（_write_csv_report は db_stats 非空時）
            self.assertFalse(os.path.exists(csv_out))

            # CSV 出力ヘルパー単体検証
            cez._write_csv_report(
                csv_out,
                [
                    {
                        "db_id": "d1",
                        "title": "T1",
                        "path": "Root / T1",
                        "total_rows": 25,
                        "with_html_rows": 10,
                        "without_html_rows": 15,
                        "partial_html": True,
                        "api_check": {"status": "ok", "api_row_count": 25, "missing_in_zip_count": 0, "extra_in_zip_count": 0, "sampled_missing_html": 5, "confirmed_missing_html_rows": []},
                    }
                ],
            )
            with open(csv_out, "r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["partial_html"], "yes")
            self.assertEqual(rows[0]["sampled_missing_html"], "5")

    def test_find_unconsumed_zip_htmls_and_split_dir_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            zp = os.path.join(tmp, "split_issue.zip")
            root_html_path = "Root 00000000000000000000000000000001.html"
            # Root に Root 0000-0001/ (1件) と Root/ (未取り込みの 課題 配下2件) が併存するケースを模擬
            page_ok = "Root 0000-0001/Ok 11111111111111111111111111111111.html"
            orphan_top = "Root/課題 22222222222222222222222222222222.html"
            orphan_sub = "Root/課題 22222222222222222222222222222222/Child 33333333333333333333333333333333.html"
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr(root_html_path, "<html><body>root</body></html>")
                zf.writestr(page_ok, "<html><body>ok</body></html>")
                zf.writestr(orphan_top, "<html><body>orphan</body></html>")
                zf.writestr(orphan_sub, "<html><body>orphan child</body></html>")

            root = PageNode(id="00000000000000000000000000000001", title="Root", node_type="page")
            setattr(root, "_source_html_path", root_html_path)
            ok_child = PageNode(id="11111111111111111111111111111111", title="Ok", node_type="page")
            setattr(ok_child, "_source_html_path", page_ok)
            root.children = [ok_child]

            info = cez.find_unconsumed_zip_htmls([zp], root)
            self.assertEqual(info["unconsumed_uuid_count"], 2)
            self.assertEqual(len(info["unconsumed_uuid_groups"]), 1)
            self.assertEqual(info["unconsumed_uuid_groups"][0]["html_count"], 2)
            self.assertIn("課題", info["unconsumed_uuid_groups"][0]["top_path"])
            self.assertEqual(len(info["split_dir_conflicts"]), 1)
            self.assertEqual(info["split_dir_conflicts"][0]["html"], root_html_path)
            self.assertEqual(len(info["split_dir_conflicts"][0]["hit_dirs"]), 2)

            verdict, fails, warns = cez.evaluate_verdict({"corrupt_zips": [], "crc_errors": []}, info)
            self.assertEqual(verdict, "FAIL")
            self.assertTrue(any("未取り込み" in f for f in fails))
            self.assertTrue(any("複数の子フォルダ候補" in w for w in warns))

            # scope_dirs_nfc で別ルート配下を指定すれば対象外 HTML は未取り込みカウントされない
            info_scoped = cez.find_unconsumed_zip_htmls([zp], root, scope_dirs_nfc=["OtherRoot/"])
            self.assertEqual(info_scoped["unconsumed_uuid_count"], 0)
            self.assertEqual(info_scoped["split_dir_conflicts"], [])

    def test_find_nodes_in_tree_and_scope_dirs(self):
        child = PageNode(id="22222222-2222-2222-2222-222222222222", title="課題", node_type="page")
        setattr(child, "_source_html_path", "Root/課題 22222222222222222222222222222222.html")
        grand = PageNode(id="33333333-3333-3333-3333-333333333333", title="SubItem", node_type="page")
        child.children = [grand]
        root = PageNode(id="00000000-0000-0000-0000-000000000001", title="TargetRoot", node_type="page", children=[child])
        setattr(root, "_source_html_path", "TargetRoot 00000000000000000000000000000001.html")

        dirs = cez.collect_scope_dirs_for_subtree(root)
        self.assertIn("TargetRoot/", dirs)
        self.assertIn("TargetRoot 0000-0001/", dirs)

        hits = cez.find_nodes_in_tree(root, ["課題"])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["depth"], 1)
        self.assertEqual(hits[0]["direct_children"], 1)
        self.assertEqual(hits[0]["descendants"], 1)
        self.assertEqual(hits[0]["path"], "TargetRoot / 課題")


if __name__ == "__main__":
    unittest.main()
