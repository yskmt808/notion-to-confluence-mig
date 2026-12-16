import json
import os
import tempfile
import threading
import unittest
from unittest.mock import MagicMock

from src.checkpoint import MigrationCheckpoint
from src.extractor import PageNode
from src.importer import ConfluenceImporter


class TestIndividualDbRowTwoStageParallel(unittest.TestCase):
    def test_checkpoint_shell_created_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cp_path = os.path.join(tmpdir, "cp.json")
            cp = MigrationCheckpoint(cp_path, save_interval_sec=0.0)
            cp.record_shell_created(
                node_id="row-1",
                confluence_id="conf-101",
                title="Row 1",
                url="https://example.atlassian.net/wiki/spaces/S/pages/conf-101",
                node_type="database_row",
            )
            self.assertTrue(cp.is_shell_created("row-1"))
            self.assertFalse(cp.is_pass1_done("row-1"))
            self.assertEqual(cp.get_migration_map(), {})

            with open(cp_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved["stats"]["shell_created"], 1)
            self.assertEqual(saved["stats"]["pass1_completed"], 0)

            # 再ロード後も shell_created が復元される
            cp2 = MigrationCheckpoint(cp_path)
            self.assertTrue(cp2.load())
            self.assertTrue(cp2.is_shell_created("row-1"))
            self.assertFalse(cp2.is_pass1_done("row-1"))

            # record_pass1 で pass1_done に遷移する
            cp2.record_pass1(
                node_id="row-1",
                confluence_id="conf-101",
                title="Row 1",
                url="https://example.atlassian.net/wiki/spaces/S/pages/conf-101",
                node_type="database_row",
            )
            self.assertFalse(cp2.is_shell_created("row-1"))
            self.assertTrue(cp2.is_pass1_done("row-1"))
            self.assertIn("row-1", cp2.get_migration_map())

    def _make_mock_client(self):
        client = MagicMock()
        client.base_url = "https://example.atlassian.net/wiki"
        client.space_id = "space-1"
        client.get_space_id.return_value = "space-1"
        client.get_page_by_title.return_value = None
        client.get_child_pages.return_value = []
        client.get_database_views.return_value = [{"id": "v1", "name": "All", "type": "table"}]
        client.create_database.return_value = {
            "id": "db-conf-1",
            "_links": {"webui": "/databases/db-conf-1"},
        }
        client.create_page_calls = []
        client.update_page_calls = []
        client.event_log = []
        lock = threading.Lock()
        seq = {"n": 1000}

        def _create_page(space_key, title, body, parent_id=None):
            with lock:
                seq["n"] += 1
                pid = str(seq["n"])
                client.create_page_calls.append((pid, title, body, parent_id))
                client.event_log.append(("create", pid, title))
            return {"id": pid, "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"}}

        def _get_page_by_id(page_id, expand=None):
            return {"id": str(page_id), "version": {"number": 1}}

        def _update_page(page_id, space_key, title, body, current_version, parent_id=None):
            with lock:
                client.update_page_calls.append((str(page_id), title, body, parent_id))
                client.event_log.append(("update", str(page_id), title))
            return {"id": str(page_id), "_links": {"webui": f"/spaces/{space_key}/pages/{page_id}"}}

        client.create_page.side_effect = _create_page
        client.get_page_by_id.side_effect = _get_page_by_id
        client.update_page.side_effect = _update_page
        return client

    def _make_individual_db(self):
        rows = [
            PageNode(
                id=f"row-{i}",
                title=f"Row {i}",
                node_type="database_row",
                properties={"Name": f"Row {i}"},
                blocks=[
                    {
                        "id": f"b-{i}",
                        "type": "paragraph",
                        "paragraph": {"rich_text": [{"type": "text", "plain_text": f"Body {i}"}]},
                    }
                ],
            )
            for i in range(1, 4)
        ]
        return PageNode(
            id="db-1",
            title="Tasks",
            node_type="database",
            properties={
                "title_column": "Name",
                "schema": {"Name": {"type": "title"}},
                "views": [],
            },
            children=rows,
        )

    def test_individual_db_rows_create_shells_first_then_hydrate_in_parallel(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cp = MigrationCheckpoint(os.path.join(tmpdir, "cp.json"), save_interval_sec=0.0)
            client = self._make_mock_client()
            importer = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="user@example.com",
                token="dummy-token",
                space_key="TEST",
                page_workers=3,
                checkpoint=cp,
                aggregate_row_subpages=False,
                db_mode_overrides={"db-1": "individual"},
            )
            importer.client = client
            db_node = self._make_individual_db()
            importer._import_node_recursive(db_node, parent_id="parent-0", overwrite=False)

            # DB行3件の create_page がすべて先に完了し、その後に update_page が走っていること
            row_events = [e for e in client.event_log if e[2].startswith("Row ")]
            create_indices = [idx for idx, e in enumerate(row_events) if e[0] == "create"]
            update_indices = [idx for idx, e in enumerate(row_events) if e[0] == "update"]
            self.assertEqual(len(create_indices), 3)
            self.assertGreaterEqual(len(update_indices), 3)
            self.assertLess(max(create_indices), min(update_indices))

            for i in range(1, 4):
                self.assertTrue(cp.is_pass1_done(f"row-{i}"))
                self.assertFalse(cp.is_shell_created(f"row-{i}"))

    def test_resume_from_shell_created_skips_create_page_and_hydrates_content(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cp_path = os.path.join(tmpdir, "cp.json")
            cp = MigrationCheckpoint(cp_path, save_interval_sec=0.0)
            cp.record_shell_created(
                node_id="row-1",
                confluence_id="shell-9001",
                title="Row 1",
                url="https://example.atlassian.net/wiki/spaces/TEST/pages/shell-9001",
                node_type="database_row",
            )

            client = self._make_mock_client()
            importer = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="user@example.com",
                token="dummy-token",
                space_key="TEST",
                page_workers=3,
                checkpoint=cp,
                aggregate_row_subpages=False,
                db_mode_overrides={"db-1": "individual"},
            )
            importer.client = client
            db_node = self._make_individual_db()
            importer._import_node_recursive(db_node, parent_id="parent-0", overwrite=False)

            created_row_titles = [t for _, t, _, _ in client.create_page_calls if t.startswith("Row ")]
            updated_row_ids_titles = [(pid, t) for pid, t, _, _ in client.update_page_calls if t.startswith("Row ")]
            # row-1 は create_page されず shell-9001 を再利用して update_page のみ実行
            self.assertNotIn("Row 1", created_row_titles)
            self.assertEqual(sorted(created_row_titles), ["Row 2", "Row 3"])
            self.assertIn(("shell-9001", "Row 1"), updated_row_ids_titles)
            self.assertTrue(cp.is_pass1_done("row-1"))
            self.assertTrue(cp.is_pass1_done("row-2"))
            self.assertTrue(cp.is_pass1_done("row-3"))

    def test_compute_subtree_weights_and_priority_scheduler_order(self):
        from src.importer import _Pass1PriorityScheduler, _compute_subtree_weights

        leaf1 = PageNode(id="l1", title="Leaf 1", node_type="page")
        leaf2 = PageNode(id="l2", title="Leaf 2", node_type="page")
        big_branch = PageNode(id="big", title="Big", node_type="page", children=[leaf1, leaf2])
        small_branch = PageNode(id="small", title="Small", node_type="page")
        root = PageNode(id="root", title="Root", node_type="page", children=[small_branch, big_branch])

        weights = _compute_subtree_weights(root)
        self.assertEqual(weights[id(leaf1)], 1)
        self.assertEqual(weights[id(small_branch)], 1)
        self.assertEqual(weights[id(big_branch)], 3)
        self.assertEqual(weights[id(root)], 5)

        # スケジューラが (1) depth降順 -> (2) weight降順 で実行することを確認
        fake_importer = MagicMock()
        fake_importer.dashboard = None
        fake_importer.cancel_manager = None

        # ワーカーを1つにして実行順序を確定させつつ、ゲートタスクが取り出された状態で残り3件をキューへ積む
        started_gate = threading.Event()
        gate = threading.Event()
        executed = []
        sched = _Pass1PriorityScheduler(fake_importer, max_workers=1)
        sched.submit(lambda: (started_gate.set(), gate.wait(2), executed.append("gate")), depth=0, weight=1, label="gate")
        self.assertTrue(started_gate.wait(timeout=2.0))
        sched.submit(lambda: executed.append("d1_w1"), depth=1, weight=1, label="d1_w1")
        sched.submit(lambda: executed.append("d1_w5"), depth=1, weight=5, label="d1_w5")
        sched.submit(lambda: executed.append("d2_w1"), depth=2, weight=1, label="d2_w1")
        gate.set()
        sched.wait_until_done()

        self.assertEqual(executed, ["gate", "d2_w1", "d1_w5", "d1_w1"])

    def test_import_tree_regular_pages_two_stage_and_priority_scheduler(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cp = MigrationCheckpoint(os.path.join(tmpdir, "cp.json"), save_interval_sec=0.0)
            client = self._make_mock_client()
            client.move_page_position.return_value = True
            importer = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="user@example.com",
                token="dummy-token",
                space_key="TEST",
                page_workers=3,
                checkpoint=cp,
                aggregate_row_subpages=False,
            )
            importer.client = client
            importer.verify_tree = MagicMock(return_value=[])

            grand_a = PageNode(id="ga", title="Grand A", node_type="page")
            grand_b = PageNode(id="gb", title="Grand B", node_type="page")
            child_small = PageNode(id="cs", title="Child Small", node_type="page")
            child_big = PageNode(id="cb", title="Child Big", node_type="page", children=[grand_a, grand_b])
            root = PageNode(id="root", title="Root", node_type="page", children=[child_small, child_big])

            importer.import_tree(root, parent_id="top-0", overwrite=False)

            # Root直下の子(Child Small, Child Big)のシェル作成が先に両方完了してから中身更新されること
            lvl1_events = [e for e in client.event_log if e[2] in ("Child Small", "Child Big")]
            c_idx = [i for i, e in enumerate(lvl1_events) if e[0] == "create"]
            u_idx = [i for i, e in enumerate(lvl1_events) if e[0] == "update"]
            self.assertEqual(len(c_idx), 2)
            self.assertGreaterEqual(len(u_idx), 2)
            self.assertLess(max(c_idx), min(u_idx))

            # 全5ページがPass 1完了し、兄弟並び替えも呼ばれていること
            for nid in ("root", "cs", "cb", "ga", "gb"):
                self.assertTrue(cp.is_pass1_done(nid))
            self.assertTrue(client.move_page_position.called)

    def test_converter_concurrent_migration_map_mutation_and_tls_isolation(self):
        """複数スレッドで同時に generate_page_content / _lookup_database_entry と migration_map 更新を行っても競合しないこと"""
        from src.converter import NotionToConfluenceConverter

        conv = NotionToConfluenceConverter()
        conv.emit_unresolved_markers = True
        errors = []
        stop = threading.Event()

        def _mutator():
            idx = 0
            while not stop.is_set():
                idx += 1
                conv.migration_map[f"dyn-{idx}"] = {
                    "confluence_id": str(idx),
                    "title": f"Dynamic DB {idx}",
                    "url": f"https://example.atlassian.net/wiki/spaces/T/database/{idx}",
                    "node_type": "database",
                }
                if idx > 200:
                    conv.migration_map.pop(f"dyn-{idx - 200}", None)

        def _worker(wid: int):
            try:
                for i in range(40):
                    nid = f"00000000-0000-0000-{wid:04d}-{i:012d}"
                    page = PageNode(
                        id=nid,
                        title=f"Worker {wid} Page {i}",
                        node_type="page",
                        blocks=[
                            {
                                "id": f"h-{wid}-{i}",
                                "type": "heading_1",
                                "heading_1": {"rich_text": [{"type": "text", "plain_text": f"Heading-{wid}-{i}"}]},
                            },
                            {
                                "id": f"dbref-{wid}-{i}",
                                "type": "child_database",
                                "is_linked_database": True,
                                "database_id": f"missing-db-{wid}-{i}",
                                "data_sources": [{"id": f"missing-db-{wid}-{i}", "name": f"Missing DB {wid}-{i}"}],
                            },
                        ],
                    )
                    html_out = conv.generate_page_content(page)
                    self.assertIn(f"Heading-{wid}-{i}", html_out)
                    self.assertEqual(conv.current_node_id, nid)
                    self.assertIn(f"Heading-{wid}-{i}", conv.current_page_headings)
            except Exception as e:
                errors.append(e)

        mut_t = threading.Thread(target=_mutator, daemon=True)
        mut_t.start()
        workers = [threading.Thread(target=_worker, args=(w,)) for w in range(6)]
        for t in workers:
            t.start()
        for t in workers:
            t.join(timeout=15)
        stop.set()
        mut_t.join(timeout=2)

        self.assertEqual(errors, [])

    def test_import_tree_individual_db_creates_db_before_hydrating_rows(self):
        """import_tree 経由の individual DB では、行枠作成後に即座に create_database し、行の中身更新はスケジューラへ委譲されること"""
        with tempfile.TemporaryDirectory() as tmpdir:
            cp = MigrationCheckpoint(os.path.join(tmpdir, "cp.json"), save_interval_sec=0.0)
            client = self._make_mock_client()

            def _create_db(**kwargs):
                client.event_log.append(("create_db", "db-conf-1", kwargs.get("title", "")))
                return {"id": "db-conf-1", "_links": {"webui": "/databases/db-conf-1"}}

            client.create_database.side_effect = _create_db
            importer = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="user@example.com",
                token="dummy-token",
                space_key="TEST",
                page_workers=3,
                checkpoint=cp,
                aggregate_row_subpages=False,
                db_mode_overrides={"db-1": "individual"},
            )
            importer.client = client
            importer.verify_tree = MagicMock(return_value=[])
            db_node = self._make_individual_db()
            importer.import_tree(db_node, parent_id="parent-0", overwrite=False)

            create_indices = [i for i, e in enumerate(client.event_log) if e[0] == "create"]
            db_idx = next(i for i, e in enumerate(client.event_log) if e[0] == "create_db")
            update_indices = [i for i, e in enumerate(client.event_log) if e[0] == "update"]

            self.assertEqual(len(create_indices), 3)
            self.assertLess(max(create_indices), db_idx)
            self.assertLess(db_idx, min(update_indices))

            for i in range(1, 4):
                self.assertTrue(cp.is_pass1_done(f"row-{i}"))

    def test_import_tree_aggregated_db_creates_db_before_uploading_row_attachments(self):
        """aggregated DB では集約詳細ページの枠作成後に即座に create_database し、添付アップロードはスケジューラへ委譲されること"""
        with tempfile.TemporaryDirectory() as tmpdir:
            cp = MigrationCheckpoint(os.path.join(tmpdir, "cp.json"), save_interval_sec=0.0)
            client = self._make_mock_client()
            client.get_page_attachments.return_value = []

            def _create_db(**kwargs):
                client.event_log.append(("create_db", "db-conf-1", kwargs.get("title", "")))
                return {"id": "db-conf-1", "_links": {"webui": "/databases/db-conf-1"}}

            def _upload_att(**kwargs):
                client.event_log.append(("upload_att", str(kwargs.get("page_id", "")), kwargs.get("filename", "")))
                return {"results": [{"title": kwargs.get("filename", "")}]}

            client.create_database.side_effect = _create_db
            client.upload_attachment.side_effect = _upload_att

            importer = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="user@example.com",
                token="dummy-token",
                space_key="TEST",
                page_workers=3,
                checkpoint=cp,
                aggregate_row_subpages=False,
                db_mode_overrides={"db-1": "aggregated"},
            )
            importer.client = client
            importer.verify_tree = MagicMock(return_value=[])

            rows = [
                PageNode(
                    id=f"row-{i}",
                    title=f"Row {i}",
                    node_type="database_row",
                    properties={"Name": f"Row {i}"},
                    blocks=[
                        {
                            "id": f"img-{i}",
                            "type": "image",
                            "_attachment_bytes": b"pngbytes",
                            "_attachment_filename": f"pic_{i}.png",
                            "image": {"type": "file", "file": {"url": f"pic_{i}.png"}},
                        }
                    ],
                )
                for i in range(1, 3)
            ]
            db_node = PageNode(
                id="db-1",
                title="Tasks",
                node_type="database",
                properties={"title_column": "Name", "schema": {"Name": {"type": "title"}}, "views": []},
                children=rows,
            )

            importer.import_tree(db_node, parent_id="parent-0", overwrite=False)

            create_indices = [i for i, e in enumerate(client.event_log) if e[0] == "create"]
            db_idx = next(i for i, e in enumerate(client.event_log) if e[0] == "create_db")
            att_indices = [i for i, e in enumerate(client.event_log) if e[0] == "upload_att"]

            self.assertEqual(len(create_indices), 1)  # 集約詳細ページ1件
            self.assertEqual(len(att_indices), 2)     # 添付2件
            self.assertLess(max(create_indices), db_idx)
            self.assertLess(db_idx, min(att_indices))

    def test_dashboard_starts_before_remote_ref_resolution_and_dedups_lookups(self):
        """dashboard.start() が _resolve_external_and_remote_references より先に呼ばれ、重複外部参照検索が重複排除・並列化されること"""
        with tempfile.TemporaryDirectory() as tmpdir:
            cp = MigrationCheckpoint(os.path.join(tmpdir, "cp.json"), save_interval_sec=0.0)
            client = self._make_mock_client()
            order_log = []
            lookup_calls = []

            def _get_page_by_title(space_key, title, **kwargs):
                if title in ("ExtPageA", "ExtPageB"):
                    order_log.append(("lookup", title))
                    lookup_calls.append(title)
                return None

            client.get_page_by_title.side_effect = _get_page_by_title

            dash = MagicMock()
            dash.start.side_effect = lambda total: order_log.append(("dash_start", total))

            importer = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="user@example.com",
                token="dummy-token",
                space_key="TEST",
                page_workers=3,
                checkpoint=cp,
                dashboard=dash,
                aggregate_row_subpages=False,
            )
            importer.client = client
            importer.verify_tree = MagicMock(return_value=[])

            def _make_ext_child(idx: int, target_title: str, target_id: str):
                return PageNode(
                    id=f"child-{idx}",
                    title=f"Child {idx}",
                    node_type="page",
                    blocks=[
                        {
                            "id": f"cp-ext-{idx}",
                            "type": "child_page",
                            "_is_unresolved_external_page": True,
                            "child_page": {"title": target_title},
                        }
                    ],
                )

            root = PageNode(
                id="root-1",
                title="Root",
                node_type="page",
                children=[
                    _make_ext_child(1, "ExtPageA", "ext-a"),
                    _make_ext_child(2, "ExtPageA", "ext-a"),
                    _make_ext_child(3, "ExtPageB", "ext-b"),
                ],
            )
            importer.import_tree(root, parent_id="top-0", overwrite=False)

            dash_idx = next(i for i, e in enumerate(order_log) if e[0] == "dash_start")
            first_lookup_idx = next(i for i, e in enumerate(order_log) if e[0] == "lookup")
            self.assertLess(dash_idx, first_lookup_idx)

            # ExtPageA は2ページに存在するが、リモート検索は重複排除されて1回（Pass1前+Pass2前で各1回）のみ呼ばれること
            self.assertEqual(lookup_calls.count("ExtPageA"), 2)
            self.assertEqual(lookup_calls.count("ExtPageB"), 2)
            main_tasks = [c.args[0] for c in dash.set_main_task.call_args_list if c.args]
            self.assertTrue(any("外部参照・リモート検索" in t for t in main_tasks))

    def test_batch_view_context_skips_redundant_get_views_and_flush_reports_progress(self):
        """batch_view_context 中は create_database_view が重複 get_database_views/sleep を省き、flush が進捗と set_worker_idle を呼ぶこと"""
        from unittest.mock import patch
        from src.importer import ConfluenceClient

        client = ConfluenceClient("https://example.atlassian.net/wiki", "u", "t")
        client.get_database_views = MagicMock(return_value=[])
        r_get = MagicMock(ok=True)
        r_get.json.return_value = {"version": {"number": 1}}
        r_put = MagicMock(ok=True, status_code=200)

        with patch("src.importer._request_db_v2_with_retry", side_effect=[r_get, r_put]), \
             patch("src.importer.time.sleep") as mock_sleep:
            with client.batch_view_context("db-99", [{"id": "v0", "name": "すべてのデータ", "type": "table"}]):
                res = client.create_database_view("db-99", "ボード", layout="board", return_pending_on_put_ok=True)
                self.assertEqual(res["name"], "ボード")
                self.assertTrue(res.get("_pending_async_index"))
                # 重複作成時はキャッシュヒットでスキップされる
                res_dup = client.create_database_view("db-99", "ボード", layout="board", return_pending_on_put_ok=True)
                self.assertEqual(res_dup["name"], "ボード")
        client.get_database_views.assert_not_called()
        mock_sleep.assert_not_called()

        # _flush_pending_database_views の進捗更新と set_worker_idle 呼び出しを確認
        dash = MagicMock()
        importer = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="u",
            token="t",
            space_key="TEST",
            page_workers=2,
            dashboard=dash,
        )
        importer._provision_database_views_for_node = MagicMock(
            side_effect=lambda **kw: (kw["confluence_page_id"], {"All": "v1"}, [{"id": "v1", "name": "All", "type": "table"}])
        )
        db1 = PageNode(id="db-1", title="DB 1", node_type="database")
        db2 = PageNode(id="db-2", title="DB 2", node_type="database")
        importer.migration_map = {
            "db-1": {"confluence_id": "c-1", "title": "DB 1", "url": "", "node_type": "database"},
            "db-2": {"confluence_id": "c-2", "title": "DB 2", "url": "", "node_type": "database"},
        }
        importer._pending_db_view_tasks = [
            {"node": db1, "confluence_id": "c-1", "overflow_extra_views": [], "single_props": [], "multi_props": []},
            {"node": db2, "confluence_id": "c-2", "overflow_extra_views": [], "single_props": [], "multi_props": []},
        ]
        resolved = importer._flush_pending_database_views()
        self.assertEqual(resolved, {"db-1", "db-2"})
        self.assertEqual(dash.set_worker_idle.call_count, 2)
        main_tasks = [c.args[0] for c in dash.set_main_task.call_args_list if c.args]
        self.assertTrue(any("(2/2 件)" in t for t in main_tasks))


if __name__ == "__main__":
    unittest.main()
