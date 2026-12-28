import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock

from src.api_backfill import (
    NotionBackfillClient,
    backfill_database_rows,
    collect_backfill_candidate_dbs,
    overlay_backfill_onto_tree,
)
from src.extractor import PageNode


class TestApiBackfill(unittest.TestCase):
    def test_collect_backfill_candidate_dbs_filters_modes_and_complete_dbs(self):
        r_ok = PageNode(id="11111111-1111-1111-1111-111111111111", title="Ok", node_type="database_row")
        setattr(r_ok, "_source_html_path", "db/ok.html")
        r_miss = PageNode(id="db1_row_1", title="Miss", node_type="database_row")

        db_target = PageNode(id="aaaa1111-1111-1111-1111-111111111111", title="課題管理", node_type="database", children=[r_ok, r_miss])
        db_complete = PageNode(id="bbbb1111-1111-1111-1111-111111111111", title="CompleteDB", node_type="database", children=[r_ok])
        db_static = PageNode(id="cccc1111-1111-1111-1111-111111111111", title="StaticDB", node_type="database", children=[r_miss])
        db_skip = PageNode(id="dddd1111-1111-1111-1111-111111111111", title="SkipDB", node_type="database", children=[r_miss])
        root = PageNode(id="root", title="Root", node_type="page", children=[db_target, db_complete, db_static, db_skip])

        overrides = {
            db_static.id: "static_table",
            db_skip.id: "skip",
        }
        cands = collect_backfill_candidate_dbs(root, db_mode_overrides=overrides)
        self.assertEqual([c["title"] for c in cands], ["課題管理", "StaticDB"])
        self.assertEqual(cands[0]["total_rows"], 2)
        self.assertEqual(cands[0]["with_html_rows"], 1)
        self.assertEqual(cands[0]["without_html_rows"], 1)
        self.assertEqual(cands[0]["real_uuid_ids"], {"11111111111111111111111111111111"})

        cands_filtered = collect_backfill_candidate_dbs(root, db_mode_overrides=overrides, only_db_queries=["nope"])
        self.assertEqual(cands_filtered, [])

    def test_backfill_incremental_cache_and_deferred_large_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_id = "aaaa1111-1111-1111-1111-111111111111"
            db_norm = db_id.replace("-", "")
            row_body_id = "22222222-2222-2222-2222-222222222222"
            row_empty_id = "33333333-3333-3333-3333-333333333333"
            row_zip_id = "11111111-1111-1111-1111-111111111111"

            cand = {
                "db_id": db_id,
                "norm_id": db_norm,
                "title": "課題管理",
                "total_rows": 3,
                "with_html_rows": 1,
                "without_html_rows": 2,
                "real_uuid_ids": {row_zip_id.replace("-", "")},
            }

            client = MagicMock(spec=NotionBackfillClient)
            api_rows_v1 = [
                {"id": row_zip_id, "norm_id": row_zip_id.replace("-", ""), "title": "ZipRow", "last_edited_time": "2026-12-01T00:00:00.000Z", "properties": {}},
                {"id": row_body_id, "norm_id": row_body_id.replace("-", ""), "title": "BodyRow", "last_edited_time": "2026-12-01T00:00:00.000Z", "properties": {}},
                {"id": row_empty_id, "norm_id": row_empty_id.replace("-", ""), "title": "EmptyRow", "last_edited_time": "2026-12-01T00:00:00.000Z", "properties": {}},
            ]
            client.query_database_rows.return_value = {"status": "ok", "rows": api_rows_v1}
            client.fetch_block_children_recursive.side_effect = lambda rid: (
                {"status": "ok", "has_body": True, "blocks": [{"id": "b1", "type": "paragraph"}]}
                if rid == row_body_id
                else {"status": "ok", "has_body": False, "blocks": []}
            )

            # 閾値超過時は DEFERRED_LARGE_DB（ブロック取得なし）
            res_def = backfill_database_rows(cand, tmp, client, max_full_scan_rows=1)
            self.assertEqual(res_def["status"], "DEFERRED_LARGE_DB")
            client.fetch_block_children_recursive.assert_not_called()

            # 1回目: body 1件保存 + empty 1件メタのみ保存
            res1 = backfill_database_rows(cand, tmp, client, max_full_scan_rows=100)
            self.assertEqual(res1["status"], "OK")
            self.assertEqual(res1["fetched_body_rows"], 1)
            self.assertEqual(res1["fetched_empty_rows"], 1)
            db_dir = os.path.join(tmp, "dbs", db_norm)
            self.assertTrue(os.path.exists(os.path.join(db_dir, "rows", f"{row_body_id.replace('-', '')}.json")))
            self.assertFalse(os.path.exists(os.path.join(db_dir, "rows", f"{row_empty_id.replace('-', '')}.json")))

            # 2回目（変更なし）: ブロック再取得 0 回
            client.fetch_block_children_recursive.reset_mock()
            res2 = backfill_database_rows(cand, tmp, client, max_full_scan_rows=100)
            self.assertEqual(res2["cached_unchanged"], 2)
            self.assertEqual(res2["to_fetch_count"], 0)
            client.fetch_block_children_recursive.assert_not_called()

            # 3回目（BodyRow だけ更新、EmptyRow は削除）: BodyRow 1件だけ再取得
            api_rows_v2 = [
                api_rows_v1[0],
                {**api_rows_v1[1], "last_edited_time": "2026-12-20T00:00:00.000Z"},
            ]
            client.query_database_rows.return_value = {"status": "ok", "rows": api_rows_v2}
            client.fetch_block_children_recursive.reset_mock()
            res3 = backfill_database_rows(cand, tmp, client, max_full_scan_rows=100)
            self.assertEqual(res3["to_fetch_count"], 1)
            self.assertEqual(res3["fetched_body_rows"], 1)
            self.assertEqual(res3["deleted_in_api"], 1)
            client.fetch_block_children_recursive.assert_called_once_with(row_body_id)

            # meta.json に deleted_in_api が記録されていること
            with open(os.path.join(db_dir, "meta.json"), "r", encoding="utf-8") as f:
                meta = json.load(f)
            self.assertTrue(meta["rows"][row_empty_id.replace("-", "")]["deleted_in_api"])

            # オーバーレイ検証: 仮 ID 行が実 UUID + 本文ブロックで補完されること
            zip_real = PageNode(id=row_zip_id, title="ZipRow", node_type="database_row", blocks=[{"id": "orig", "type": "paragraph"}])
            synth_body = PageNode(id=f"{db_id}_row_1", title="BodyRow", node_type="database_row", blocks=[])
            db_node = PageNode(id=db_id, title="課題管理", node_type="database", children=[zip_real, synth_body])
            ov = overlay_backfill_onto_tree(db_node, tmp)
            self.assertEqual(ov["dbs_applied"], 1)
            self.assertEqual(ov["rows_replaced_id"], 1)
            self.assertEqual(ov["rows_hydrated_body"], 1)
            self.assertEqual(synth_body.id, row_body_id)
            self.assertEqual(len(synth_body.blocks), 1)
            self.assertTrue(getattr(synth_body, "_api_backfilled", False))
            self.assertEqual(zip_real.blocks[0]["id"], "orig")

    def test_build_migrate_cli_args_auto_attaches_api_backfill_dir(self):
        import zipfile
        from src.project_manager import add_group, build_migrate_cli_args, init_project

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_bf", base_dir=tmp, test_space_key="TESTSP", prod_space_key="PRODSP")
            zp = os.path.join(tmp, "g1.zip")
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            add_group(proj_dir, "g1", source_type="zip", pre_source_path=zp)

            # api_backfill/dbs がないときは付与しない
            args_without = build_migrate_cli_args(proj_dir, "g1", env="test", phase="pre")
            self.assertNotIn("--api-backfill-dir", args_without)

            # api_backfill/dbs が存在すれば test/prod 両方に自動付与される
            bf_dir = os.path.join(proj_dir, "api_backfill")
            os.makedirs(os.path.join(bf_dir, "dbs"), exist_ok=True)
            for env_name in ("test", "prod"):
                args_with = build_migrate_cli_args(proj_dir, "g1", env=env_name, phase="pre")
                self.assertIn("--api-backfill-dir", args_with)
                self.assertEqual(args_with[args_with.index("--api-backfill-dir") + 1], bf_dir)


if __name__ == "__main__":
    unittest.main()
