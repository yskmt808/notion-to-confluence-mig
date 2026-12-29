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
            client.fetch_child_nodes_recursive.return_value = []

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

    def test_backfill_resumes_legacy_row_children_only_and_overlays_child_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_id = "aaaa1111-1111-1111-1111-111111111111"
            db_norm = db_id.replace("-", "")
            row_id = "22222222-2222-2222-2222-222222222222"
            row_norm = row_id.replace("-", "")
            child_id = "44444444-4444-4444-4444-444444444444"

            db_dir = os.path.join(tmp, "dbs", db_norm)
            rows_dir = os.path.join(db_dir, "rows")
            os.makedirs(rows_dir, exist_ok=True)
            # 旧版キャッシュ（children_fetched なし・child_page 参照あり）
            with open(os.path.join(rows_dir, f"{row_norm}.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "id": row_id,
                        "norm_id": row_norm,
                        "title": "ParentRow",
                        "last_edited_time": "2026-12-01T00:00:00.000Z",
                        "blocks": [{"id": child_id, "type": "child_page", "child_page": {"title": "SubPage"}}],
                        "comments": [],
                    },
                    f,
                )
            with open(os.path.join(db_dir, "meta.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "version": 1,
                        "db_id": db_id,
                        "norm_id": db_norm,
                        "title": "DB",
                        "rows": {
                            row_norm: {
                                "id": row_id,
                                "title": "ParentRow",
                                "last_edited_time": "2026-12-01T00:00:00.000Z",
                                "has_body": True,
                            }
                        },
                    },
                    f,
                )

            cand = {
                "db_id": db_id,
                "norm_id": db_norm,
                "title": "DB",
                "total_rows": 1,
                "with_html_rows": 0,
                "without_html_rows": 1,
                "real_uuid_ids": set(),
            }
            client = MagicMock(spec=NotionBackfillClient)
            client.query_database_rows.return_value = {
                "status": "ok",
                "rows": [
                    {
                        "id": row_id,
                        "norm_id": row_norm,
                        "title": "ParentRow",
                        "last_edited_time": "2026-12-01T00:00:00.000Z",
                        "properties": {},
                    }
                ],
            }
            client.fetch_child_nodes_recursive.return_value = [
                {
                    "id": child_id,
                    "norm_id": child_id.replace("-", ""),
                    "title": "SubPage",
                    "node_type": "page",
                    "blocks": [{"id": "cb1", "type": "paragraph"}],
                    "comments": [],
                    "children": [],
                    "has_attachments": False,
                }
            ]

            res = backfill_database_rows(cand, tmp, client, max_full_scan_rows=100)
            # 親ブロックは再取得されず、子ノードのみ補完されること
            client.fetch_block_children_recursive.assert_not_called()
            client.fetch_child_nodes_recursive.assert_called_once()
            self.assertEqual(res["children_backfill_count"], 1)
            self.assertEqual(res["fetched_child_nodes"], 1)
            self.assertEqual(res["to_fetch_count"], 0)

            # 再実行時は children_fetched=True のため API 呼び出し 0 回
            client.fetch_child_nodes_recursive.reset_mock()
            res2 = backfill_database_rows(cand, tmp, client, max_full_scan_rows=100)
            client.fetch_child_nodes_recursive.assert_not_called()
            self.assertEqual(res2["cached_unchanged"], 1)

            # オーバーレイで子ページ PageNode が復元されること
            synth = PageNode(id=f"{db_id}_row_0", title="ParentRow", node_type="database_row", blocks=[])
            db_node = PageNode(id=db_id, title="DB", node_type="database", children=[synth])
            ov = overlay_backfill_onto_tree(db_node, tmp)
            self.assertEqual(ov["children_restored"], 1)
            self.assertEqual(len(synth.children), 1)
            self.assertEqual(synth.children[0].id, child_id)
            self.assertEqual(synth.children[0].title, "SubPage")
            self.assertTrue(getattr(synth.children[0], "_api_backfilled", False))

    def test_backfill_database_rows_supports_parallel_workers(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_id = "aaaa1111-1111-1111-1111-111111111111"
            db_norm = db_id.replace("-", "")
            api_rows = [
                {
                    "id": f"{i+1:08x}-1111-1111-1111-111111111111",
                    "norm_id": f"{i+1:08x}111111111111111111111111",
                    "title": f"Row{i+1}",
                    "last_edited_time": "2026-12-01T00:00:00.000Z",
                    "properties": {},
                }
                for i in range(10)
            ]
            cand = {
                "db_id": db_id,
                "norm_id": db_norm,
                "title": "ParallelDB",
                "total_rows": 10,
                "with_html_rows": 0,
                "without_html_rows": 10,
                "real_uuid_ids": set(),
            }
            client = MagicMock(spec=NotionBackfillClient)
            client.min_interval = 0.0
            client.query_database_rows.return_value = {"status": "ok", "rows": api_rows}
            client.fetch_block_children_recursive.side_effect = lambda rid: (
                {"status": "ok", "has_body": True, "blocks": [{"id": f"b-{rid[:8]}", "type": "paragraph"}]}
                if int(rid[:8], 16) % 2 == 0
                else {"status": "ok", "has_body": False, "blocks": []}
            )
            client.fetch_child_nodes_recursive.return_value = []

            res = backfill_database_rows(cand, tmp, client, max_full_scan_rows=100, workers=4)
            self.assertEqual(res["status"], "OK")
            self.assertEqual(res["fetched_body_rows"], 5)
            self.assertEqual(res["fetched_empty_rows"], 5)
            self.assertEqual(res["error_rows"], 0)
            with open(os.path.join(tmp, "dbs", db_norm, "meta.json"), "r", encoding="utf-8") as f:
                meta = json.load(f)
            self.assertEqual(len(meta["rows"]), 10)
            self.assertTrue(all(v.get("children_fetched") for v in meta["rows"].values()))

    def test_on_demand_notion_api_attachment_fetch_in_importer(self):
        from unittest.mock import patch
        from src.importer import ConfluenceImporter

        with tempfile.TemporaryDirectory() as tmp:
            db_id = "aaaa1111-1111-1111-1111-111111111111"
            db_norm = db_id.replace("-", "")
            row_id = "22222222-2222-2222-2222-222222222222"
            row_norm = row_id.replace("-", "")
            blk_id = "55555555-5555-5555-5555-555555555555"

            db_dir = os.path.join(tmp, "dbs", db_norm)
            rows_dir = os.path.join(db_dir, "rows")
            os.makedirs(rows_dir, exist_ok=True)
            with open(os.path.join(rows_dir, f"{row_norm}.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "id": row_id,
                        "norm_id": row_norm,
                        "title": "AttRow",
                        "last_edited_time": "2026-12-01T00:00:00.000Z",
                        "cover": {"type": "file", "file": {"url": "https://expired.example/cov.jpg"}},
                        "blocks": [
                            {
                                "id": blk_id,
                                "type": "image",
                                "image": {"type": "file", "file": {"url": "https://expired.example/old.png"}},
                            },
                            {
                                "id": "66666666-6666-6666-6666-666666666666",
                                "type": "image",
                                "image": {"type": "external", "external": {"url": "https://public.example/ext.png"}},
                            },
                        ],
                        "comments": [],
                        "children": [],
                    },
                    f,
                )
            with open(os.path.join(db_dir, "meta.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "version": 1,
                        "db_id": db_id,
                        "norm_id": db_norm,
                        "title": "DB",
                        "rows": {
                            row_norm: {
                                "id": row_id,
                                "title": "AttRow",
                                "last_edited_time": "2026-12-01T00:00:00.000Z",
                                "has_body": True,
                                "children_fetched": True,
                            }
                        },
                    },
                    f,
                )

            synth = PageNode(id=f"{db_id}_row_0", title="AttRow", node_type="database_row", blocks=[])
            db_node = PageNode(id=db_id, title="DB", node_type="database", children=[synth])
            overlay_backfill_onto_tree(db_node, tmp)
            self.assertTrue(synth.blocks[0].get("_needs_notion_api_attachment"))
            self.assertFalse(synth.blocks[1].get("_needs_notion_api_attachment"))
            self.assertTrue(synth.cover.get("_needs_notion_api_attachment"))

            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SP",
                notion_token="ntn_dummy",
            )
            imp.client = MagicMock()
            imp.client.upload_attachment.return_value = {"results": [{"id": "att1", "title": "fresh.png"}]}

            def _fake_get(url, headers=None, timeout=None):
                m = MagicMock()
                m.status_code = 200
                if "api.notion.com/v1/blocks/" in url:
                    m.json.return_value = {
                        "type": "image",
                        "image": {"type": "file", "file": {"url": "https://fresh.s3.example/fresh.png"}},
                    }
                elif "fresh.s3.example/fresh.png" in url:
                    m.content = b"FRESH_PNG"
                else:
                    raise AssertionError(f"Unexpected URL: {url}")
                return m

            with patch("src.importer.requests.get", side_effect=_fake_get):
                imp._process_attachments(synth.blocks, "page-100")

            self.assertTrue(synth.blocks[0]["_attachment_uploaded"])
            self.assertEqual(synth.blocks[0]["_attachment_filename"], "fresh.png")
            imp.client.upload_attachment.assert_called_once()
            self.assertEqual(imp.client.upload_attachment.call_args.kwargs["file_bytes"], b"FRESH_PNG")

    def test_on_demand_download_retries_transient_s3_ssl_eof_and_falls_back_gracefully(self):
        from unittest.mock import patch
        import requests
        from src.importer import ConfluenceImporter

        imp = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="u",
            token="t",
            space_key="SP",
            notion_token="ntn_dummy",
        )
        dl_attempts = []

        def _fake_get_recover(url, headers=None, timeout=None):
            m = MagicMock()
            if "api.notion.com/v1/blocks/" in url:
                m.status_code = 200
                m.json.return_value = {
                    "type": "file",
                    "file": {"type": "file", "file": {"url": "https://fresh.s3.example/doc.pdf"}, "name": "doc.pdf"},
                }
                return m
            dl_attempts.append(headers)
            if len(dl_attempts) == 1:
                raise requests.exceptions.SSLError("UNEXPECTED_EOF_WHILE_READING")
            m.status_code = 200
            m.content = b"PDFDATA"
            return m

        with patch("src.importer.requests.get", side_effect=_fake_get_recover), \
             patch("src.importer._sleep_cancelable") as mock_sleep:
            raw, fn, err = imp._fetch_notion_api_file_bytes(
                block_id="55555555-5555-5555-5555-555555555555",
                block_type="file",
                fallback_filename="doc.pdf",
            )

        self.assertIsNone(err)
        self.assertEqual(raw, b"PDFDATA")
        self.assertEqual(fn, "doc.pdf")
        self.assertEqual(len(dl_attempts), 2)
        self.assertEqual(dl_attempts[1], {"Connection": "close"})
        mock_sleep.assert_called()

        # 3回連続失敗しても例外を投げずエラー理由文字列を返すこと
        def _fake_get_fail(url, headers=None, timeout=None):
            if "api.notion.com/v1/blocks/" in url:
                m = MagicMock()
                m.status_code = 200
                m.json.return_value = {
                    "type": "file",
                    "file": {"type": "file", "file": {"url": "https://fresh.s3.example/bad.pdf"}, "name": "bad.pdf"},
                }
                return m
            raise requests.exceptions.SSLError("UNEXPECTED_EOF_WHILE_READING")

        with patch("src.importer.requests.get", side_effect=_fake_get_fail), \
             patch("src.importer._sleep_cancelable"):
            raw2, fn2, err2 = imp._fetch_notion_api_file_bytes(
                block_id="55555555-5555-5555-5555-555555555555",
                block_type="file",
                fallback_filename="bad.pdf",
            )

        self.assertIsNone(raw2)
        self.assertEqual(fn2, "bad.pdf")
        self.assertIn("after 3 attempts", err2)

    def test_extract_subtrees_after_overlay_finds_backfilled_page_and_child_db(self):
        """overlay_backfill_onto_tree 後に extract_subtrees_container / find_subtree_with_parent が
        backfill 済みの実UUID行・復元子ページ・復元子DBを特定できること"""
        from src.extractor import extract_subtrees_container, find_subtree_with_parent

        with tempfile.TemporaryDirectory() as tmp:
            db_id = "aaaa1111-1111-1111-1111-111111111111"
            db_norm = db_id.replace("-", "")
            row_id = "22222222-2222-2222-2222-222222222222"
            row_norm = row_id.replace("-", "")
            sub_page_id = "33333333-3333-3333-3333-333333333333"
            sub_db_id = "44444444-4444-4444-4444-444444444444"

            rows_dir = os.path.join(tmp, "dbs", db_norm, "rows")
            os.makedirs(rows_dir, exist_ok=True)
            with open(os.path.join(rows_dir, f"{row_norm}.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "id": row_id,
                        "norm_id": row_norm,
                        "title": "BfRow",
                        "blocks": [{"id": "b1", "type": "paragraph"}],
                        "children": [
                            {"id": sub_page_id, "norm_id": sub_page_id.replace("-", ""), "title": "BfChildPage", "node_type": "page", "blocks": [], "children": []},
                            {"id": sub_db_id, "norm_id": sub_db_id.replace("-", ""), "title": "BfChildDB", "node_type": "database", "properties": {}, "blocks": [], "children": []},
                        ],
                    },
                    f,
                )
            with open(os.path.join(tmp, "dbs", db_norm, "meta.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "version": 1,
                        "db_id": db_id,
                        "norm_id": db_norm,
                        "title": "ParentDB",
                        "rows": {row_norm: {"id": row_id, "title": "BfRow", "has_body": True, "children_fetched": True}},
                    },
                    f,
                )

            synth = PageNode(id=f"{db_id}_row_0", title="BfRow", node_type="database_row", blocks=[])
            db_node = PageNode(id=db_id, title="ParentDB", node_type="database", children=[synth])
            root = PageNode(id="root-1", title="Root", node_type="page", children=[db_node])

            # overlay 前は未検出
            with self.assertRaises(ValueError):
                extract_subtrees_container(root, [sub_db_id])

            overlay_backfill_onto_tree(root, tmp)

            # overlay 後は実UUID行・復元子ページ・復元子DBすべて抽出可能
            t_row, _ = extract_subtrees_container(root, [row_id])
            self.assertEqual(t_row.id, row_id)
            t_page, p_page = find_subtree_with_parent(root, sub_page_id)
            self.assertEqual(t_page.title, "BfChildPage")
            self.assertEqual(p_page.id, row_id)
            t_db, p_db = find_subtree_with_parent(root, sub_db_id)
            self.assertEqual(t_db.node_type, "database")
            self.assertEqual(t_db.title, "BfChildDB")
            self.assertEqual(p_db.id, row_id)

    def test_on_demand_duplicate_filenames_disambiguate_instead_of_swapping(self):
        from unittest.mock import MagicMock, patch
        from src.importer import ConfluenceImporter

        imp = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="u",
            token="t",
            space_key="TEST",
            notion_token="ntn_dummy",
        )
        imp.client = MagicMock()
        imp.client.upload_attachment.side_effect = lambda **kw: {"results": [{"id": f"att_{kw['filename']}", "title": kw["filename"]}]}

        blocks = [
            {
                "id": "11111111-aaaa-bbbb-cccc-000000000001",
                "type": "image",
                "image": {"type": "file", "file": {"url": "https://old/a"}},
                "_needs_notion_api_attachment": True,
            },
            {
                "id": "22222222-aaaa-bbbb-cccc-000000000002",
                "type": "image",
                "image": {"type": "file", "file": {"url": "https://old/b"}},
                "_needs_notion_api_attachment": True,
            },
        ]

        def _fake_get(url, headers=None, timeout=None):
            m = MagicMock()
            m.status_code = 200
            if "11111111" in url:
                m.json.return_value = {"type": "image", "image": {"type": "file", "file": {"url": "https://s3/a"}, "name": "image.png"}}
            elif "22222222" in url:
                m.json.return_value = {"type": "image", "image": {"type": "file", "file": {"url": "https://s3/b"}, "name": "image.png"}}
            elif url.endswith("/a"):
                m.content = b"IMG_A"
            else:
                m.content = b"IMG_B"
            return m

        with patch("src.importer.requests.get", side_effect=_fake_get):
            imp._process_attachments(blocks, "page-200")

        self.assertEqual(imp.client.upload_attachment.call_count, 2)
        fn1 = blocks[0]["_attachment_filename"]
        fn2 = blocks[1]["_attachment_filename"]
        self.assertNotEqual(fn1, fn2)
        self.assertEqual(fn1, "image.png")
        self.assertEqual(fn2, "image_22222222.png")
        self.assertEqual(imp.client.upload_attachment.call_args_list[0].kwargs["file_bytes"], b"IMG_A")
        self.assertEqual(imp.client.upload_attachment.call_args_list[1].kwargs["file_bytes"], b"IMG_B")

    def test_overlay_excludes_real_zip_ids_and_tracks_empty_and_ambiguous_titles(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_id = "aaaa1111-1111-1111-1111-111111111111"
            db_norm = db_id.replace("-", "")
            zip_row_id = "11111111-1111-1111-1111-111111111111"
            zip_row_norm = zip_row_id.replace("-", "")
            miss_row_id = "22222222-2222-2222-2222-222222222222"
            miss_row_norm = miss_row_id.replace("-", "")

            rows_dir = os.path.join(tmp, "dbs", db_norm, "rows")
            os.makedirs(rows_dir, exist_ok=True)
            with open(os.path.join(rows_dir, f"{zip_row_norm}.json"), "w", encoding="utf-8") as f:
                json.dump({"id": zip_row_id, "norm_id": zip_row_norm, "title": "Same", "blocks": [{"id": "zb", "type": "paragraph"}], "children": []}, f)
            with open(os.path.join(rows_dir, f"{miss_row_norm}.json"), "w", encoding="utf-8") as f:
                json.dump({"id": miss_row_id, "norm_id": miss_row_norm, "title": "Same", "blocks": [{"id": "mb", "type": "paragraph"}], "children": []}, f)
            with open(os.path.join(tmp, "dbs", db_norm, "meta.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "version": 1,
                        "db_id": db_id,
                        "norm_id": db_norm,
                        "title": "DB",
                        "rows": {
                            zip_row_norm: {"id": zip_row_id, "title": "Same", "has_body": True, "children_fetched": True},
                            miss_row_norm: {"id": miss_row_id, "title": "Same", "has_body": True, "children_fetched": True},
                        },
                    },
                    f,
                )

            zip_node = PageNode(id=zip_row_id, title="Same", node_type="database_row", blocks=[{"id": "orig", "type": "paragraph"}])
            synth_same = PageNode(id=f"{db_id}_row_0", title="Same", node_type="database_row", blocks=[])
            synth_empty = PageNode(id=f"{db_id}_row_1", title="", node_type="database_row", blocks=[])
            db_node = PageNode(id=db_id, title="DB", node_type="database", children=[zip_node, synth_same, synth_empty])
            root = PageNode(id="root-1", title="Root", node_type="page", children=[db_node])

            stats = overlay_backfill_onto_tree(root, tmp)
            # zip_row_id が除外されるため、synth_same には miss_row_id が割り当てられ曖昧扱いにもならない
            self.assertEqual(synth_same.id, miss_row_id)
            self.assertEqual(synth_same.blocks[0]["id"], "mb")
            self.assertEqual(stats["rows_replaced_id"], 1)
            self.assertEqual(stats["rows_skipped_empty_title"], 1)
            self.assertEqual(stats["rows_ambiguous_title"], 0)

    def test_backfill_saves_meta_on_unexpected_exception(self):
        class _BoomClient:
            min_interval = 0.0

            def __init__(self):
                self.calls = 0

            def query_database_rows(self, db_id, show_progress=False):
                return {
                    "status": "ok",
                    "rows": [
                        {"id": "11111111-1111-1111-1111-111111111111", "norm_id": "11111111111111111111111111111111", "title": "R1", "last_edited_time": "t1", "properties": {}},
                        {"id": "22222222-2222-2222-2222-222222222222", "norm_id": "22222222222222222222222222222222", "title": "R2", "last_edited_time": "t2", "properties": {}},
                    ],
                }

            def fetch_block_children_recursive(self, block_id, max_depth=8, _depth=0):
                self.calls += 1
                if self.calls == 2:
                    raise RuntimeError("boom")
                return {"status": "ok", "has_body": False, "blocks": []}

        with tempfile.TemporaryDirectory() as tmp:
            db_cand = {
                "db_id": "aaaa1111-1111-1111-1111-111111111111",
                "norm_id": "aaaa1111111111111111111111111111",
                "title": "DB",
                "real_uuid_ids": set(),
            }
            with self.assertRaises(RuntimeError):
                backfill_database_rows(db_cand, tmp, _BoomClient(), workers=1)
            meta_path = os.path.join(tmp, "dbs", db_cand["norm_id"], "meta.json")
            self.assertTrue(os.path.exists(meta_path))
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            self.assertEqual(meta["status"], "PARTIAL_ERROR")
            self.assertIn("11111111111111111111111111111111", meta["rows"])


if __name__ == "__main__":
    unittest.main()
