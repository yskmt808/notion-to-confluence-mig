import os
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from src.extractor import PageNode
from src.importer import ConfluenceImporter


def _make_sample_tree():
    root = PageNode(
        id="00000000-0000-0000-0000-000000000001",
        title="Root Page",
        node_type="page",
        blocks=[],
        children=[],
    )
    sibling = PageNode(
        id="00000000-0000-0000-0000-000000000002",
        title="Sibling Page",
        node_type="page",
        blocks=[],
        children=[],
    )
    row = PageNode(
        id="aaaaaaaa111111112222222233333333_row_1",
        title="Missing Row 1",
        node_type="database_row",
        blocks=[],
        children=[],
    )
    db = PageNode(
        id="aaaaaaaa-1111-1111-2222-222233333333",
        title="Target DB",
        node_type="database",
        blocks=[],
        children=[row],
    )
    root.children = [sibling, db]
    return root, sibling, db, row


def _make_importer(tmpdir: str, page_workers: int = 2) -> ConfluenceImporter:
    imp = ConfluenceImporter(
        url="https://example.atlassian.net/wiki",
        username="user@example.com",
        token="fake-token",
        space_key="TEST",
        checkpoint=None,
        page_workers=page_workers,
        api_backfill_dir=tmpdir,
        backfill_in_step2=True,
        backfill_workers=2,
        backfill_rate_limit=3.0,
        backfill_max_full_scan_rows=100,
        notion_token="fake-notion-token",
        skip_attachments=True,
    )
    imp.client = MagicMock()
    imp.client.get_page_by_title.return_value = None
    imp.client.create_page.return_value = {"id": "999", "_links": {"webui": "/pages/999"}}
    return imp


class TestStep2BackfillPipeline(unittest.TestCase):
    def test_defer_overlay_and_dispatch_before_pass2_parallel(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root, sibling, db, row = _make_sample_tree()
            imp = _make_importer(tmpdir, page_workers=2)

            events = []
            events_lock = threading.Lock()
            sibling_imported = threading.Event()
            release_backfill = threading.Event()
            real_row_id = "11111111-2222-3333-4444-555555555555"

            def fake_import_node(node, parent_id=None, overwrite=True, allow_sub_parallel=True, depth=0):
                # Honor the real deferral logic at the top of _import_node_recursive
                if node.node_type == "database" and imp._backfill_active:
                    norm = node.id.replace("-", "").lower()
                    with imp._backfill_lock:
                        if norm in imp._backfill_pending_ids and norm not in imp._backfill_ready_ids:
                            imp._backfill_deferred_dbs[norm] = (node, parent_id, overwrite, allow_sub_parallel, depth)
                            with events_lock:
                                events.append(f"defer:{node.title}")
                            return None
                with events_lock:
                    events.append(f"import:{node.title}:{node.node_type}")
                if node.id == sibling.id:
                    sibling_imported.set()
                    # Ensure background backfill is still running when sibling finishes
                    self.assertFalse(release_backfill.is_set())
                    release_backfill.set()
                if node.id == root.id:
                    for ch in node.children:
                        fake_import_node(ch, parent_id="conf-root", overwrite=overwrite, allow_sub_parallel=allow_sub_parallel, depth=depth + 1)
                if node.id == db.id:
                    with events_lock:
                        events.append(f"db_row_id:{node.children[0].id}")
                return f"conf-{node.id}"

            def fake_backfill_db(cand, **kwargs):
                self.assertTrue(sibling_imported.wait(timeout=5.0), "sibling should import concurrently while backfill waits")
                self.assertTrue(release_backfill.wait(timeout=5.0))
                return {
                    "status": "ok",
                    "fetched_body_rows": 1,
                    "fetched_child_nodes": 0,
                    "fetched_empty_rows": 0,
                    "error_rows": 0,
                }

            def fake_overlay(db_node, backfill_dir):
                db_node.children[0].id = real_row_id
                db_node.children[0].blocks = [{"type": "paragraph", "text": "hydrated"}]
                return {"dbs_applied": 1, "rows_replaced_id": 1, "rows_hydrated_body": 1, "children_restored": 0}

            def fake_flush_views():
                with events_lock:
                    events.append("flush_views")
                return {}

            imp._pre_resolve_duplicate_titles = MagicMock()
            imp._resolve_external_and_remote_references = MagicMock()
            imp._analyze_database_view_requirements = MagicMock(return_value={})
            imp._prefetch_resume_remote_verification = MagicMock()
            imp._flush_pending_database_views = MagicMock(side_effect=fake_flush_views)
            imp.resolve_pending_database_row_views = MagicMock()
            imp._resolve_and_update_single_node = MagicMock()
            imp._flush_pending_db_csv_notices = MagicMock()
            imp._import_node_recursive = MagicMock(side_effect=fake_import_node)

            with patch("src.api_backfill.backfill_database_rows", side_effect=fake_backfill_db), \
                 patch("src.api_backfill.overlay_backfill_onto_tree", side_effect=fake_overlay), \
                 patch("src.api_backfill.NotionBackfillClient", MagicMock()):
                imp.import_tree(root, parent_id="space-root")

            self.assertFalse(imp._backfill_active)
            self.assertIn("defer:Target DB", events)
            self.assertIn("import:Sibling Page:page", events)
            self.assertIn("import:Target DB:database", events)
            self.assertIn(f"db_row_id:{real_row_id}", events)
            self.assertLess(events.index("import:Target DB:database"), events.index("flush_views"))
            self.assertEqual(events.count("import:Target DB:database"), 1)
            self.assertEqual(imp.converter.id_to_title_map.get(real_row_id), "Missing Row 1")

    def test_backfill_completes_before_pass1_reaches_db(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root, sibling, db, row = _make_sample_tree()
            imp = _make_importer(tmpdir, page_workers=2)

            backfill_done = threading.Event()
            imported_dbs = []
            real_row_id = "22222222-3333-4444-5555-666666666666"

            def fake_import_node(node, parent_id=None, overwrite=True, allow_sub_parallel=True, depth=0):
                if node.id == root.id:
                    self.assertTrue(backfill_done.wait(timeout=5.0))
                    # Wait briefly so ready state is updated
                    while imp._backfill_pending_ids:
                        threading.Event().wait(0.01)
                    for ch in node.children:
                        fake_import_node(ch, parent_id="conf-root", depth=depth + 1)
                if node.node_type == "database":
                    with imp._backfill_lock:
                        self.assertIn(node.id.replace("-", "").lower(), imp._backfill_ready_ids)
                    imported_dbs.append(node.children[0].id)
                return f"conf-{node.id}"

            def fake_backfill_db(cand, **kwargs):
                return {"status": "ok", "fetched_body_rows": 1, "fetched_child_nodes": 0, "fetched_empty_rows": 0, "error_rows": 0}

            def fake_overlay(db_node, backfill_dir):
                db_node.children[0].id = real_row_id
                backfill_done.set()
                return {"dbs_applied": 1, "rows_replaced_id": 1, "rows_hydrated_body": 0, "children_restored": 0}

            imp._pre_resolve_duplicate_titles = MagicMock()
            imp._resolve_external_and_remote_references = MagicMock()
            imp._analyze_database_view_requirements = MagicMock(return_value={})
            imp._prefetch_resume_remote_verification = MagicMock()
            imp._flush_pending_database_views = MagicMock(return_value={})
            imp.resolve_pending_database_row_views = MagicMock()
            imp._resolve_and_update_single_node = MagicMock()
            imp._flush_pending_db_csv_notices = MagicMock()
            imp._import_node_recursive = MagicMock(side_effect=fake_import_node)

            with patch("src.api_backfill.backfill_database_rows", side_effect=fake_backfill_db), \
                 patch("src.api_backfill.overlay_backfill_onto_tree", side_effect=fake_overlay), \
                 patch("src.api_backfill.NotionBackfillClient", MagicMock()):
                imp.import_tree(root, parent_id="space-root")

            self.assertEqual(imported_dbs, [real_row_id])
            self.assertFalse(imp._backfill_active)

    def test_backfill_error_gracefully_falls_back_single_worker(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root, sibling, db, row = _make_sample_tree()
            imp = _make_importer(tmpdir, page_workers=1)

            imported_dbs = []
            original_row_id = row.id

            def fake_import_node(node, parent_id=None, overwrite=True, allow_sub_parallel=True, depth=0):
                if node.node_type == "database" and imp._backfill_active:
                    norm = node.id.replace("-", "").lower()
                    with imp._backfill_lock:
                        if norm in imp._backfill_pending_ids and norm not in imp._backfill_ready_ids:
                            imp._backfill_deferred_dbs[norm] = (node, parent_id, overwrite, allow_sub_parallel, depth)
                            return None
                if node.id == root.id:
                    for ch in node.children:
                        fake_import_node(ch, parent_id="conf-root", depth=depth + 1)
                if node.node_type == "database":
                    imported_dbs.append(node.children[0].id)
                return f"conf-{node.id}"

            imp._pre_resolve_duplicate_titles = MagicMock()
            imp._resolve_external_and_remote_references = MagicMock()
            imp._analyze_database_view_requirements = MagicMock(return_value={})
            imp._prefetch_resume_remote_verification = MagicMock()
            imp._flush_pending_database_views = MagicMock(return_value={})
            imp.resolve_pending_database_row_views = MagicMock()
            imp._resolve_and_update_single_node = MagicMock()
            imp._flush_pending_db_csv_notices = MagicMock()
            imp._import_node_recursive = MagicMock(side_effect=fake_import_node)

            with patch("src.api_backfill.backfill_database_rows", side_effect=RuntimeError("API down")), \
                 patch("src.api_backfill.overlay_backfill_onto_tree", return_value={"dbs_applied": 0, "rows_replaced_id": 0, "rows_hydrated_body": 0, "children_restored": 0}), \
                 patch("src.api_backfill.NotionBackfillClient", MagicMock()):
                imp.import_tree(root, parent_id="space-root")

            self.assertEqual(imported_dbs, [original_row_id])
            self.assertFalse(imp._backfill_active)

    def test_project_extra_args_passthrough(self):
        import argparse
        import project as proj_mod

        ns = argparse.Namespace(
            extra_args=[],
            enrich_skip_row_query=False,
            enrich_workers=None,
            enrich_rate_limit=None,
            auto_static_table=False,
            static_table_max_rows=None,
            static_table_max_cols=None,
            backfill_in_step2=True,
            backfill_workers=6,
            backfill_rate_limit=2.5,
            backfill_max_full_scan_rows=500,
        )
        out = proj_mod._collect_migrate_extra_args(ns)
        self.assertIn("--backfill-in-step2", out)
        self.assertEqual(out[out.index("--backfill-workers") + 1], "6")
        self.assertEqual(out[out.index("--backfill-rate-limit") + 1], "2.5")
        self.assertEqual(out[out.index("--backfill-max-full-scan-rows") + 1], "500")

    def test_real_import_node_recursive_defers_pending_db(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root, sibling, db, row = _make_sample_tree()
            imp = _make_importer(tmpdir, page_workers=2)
            norm_id = db.id.replace("-", "").lower()
            imp._backfill_active = True
            imp._backfill_pending_ids = {norm_id}
            imp._backfill_ready_ids = set()

            res = imp._import_node_recursive(db, parent_id="conf-root", overwrite=True, allow_sub_parallel=False, depth=1)

            self.assertIsNone(res)
            self.assertIn(norm_id, imp._backfill_deferred_dbs)
            saved_node, saved_pid, saved_ow, saved_sp, saved_depth = imp._backfill_deferred_dbs[norm_id]
            self.assertIs(saved_node, db)
            self.assertEqual(saved_pid, "conf-root")
            self.assertTrue(saved_ow)
            self.assertFalse(saved_sp)
            self.assertEqual(saved_depth, 1)
            imp.client.create_page.assert_not_called()
            imp.client.create_database.assert_not_called()

    def test_dashboard_backfill_row_and_progress_routing(self):
        from src.dashboard import MigrationDashboard, RICH_AVAILABLE
        from rich.console import Console
        import io

        dash = MigrationDashboard(enabled=True, page_workers=2, space_key="TEST")
        dash.start_time = 1.0
        # 未使用時は Backfill 行を表示しない
        if RICH_AVAILABLE:
            buf = io.StringIO()
            c = Console(file=buf, force_terminal=False, width=120)
            c.print(dash._build_renderable())
            self.assertNotIn("Backfill:", buf.getvalue())

        dash.set_backfill_status(
            "Target DB (欠落候補=10行)",
            done_dbs=0,
            total_dbs=2,
            detail="⏳ [3/10] body=2 empty=1 child=0 err=0",
            active=True,
        )
        self.assertTrue(dash.backfill_active)
        self.assertEqual(dash.backfill_total_dbs, 2)
        self.assertEqual(dash.backfill_done_dbs, 0)
        if RICH_AVAILABLE:
            buf2 = io.StringIO()
            c2 = Console(file=buf2, force_terminal=False, width=120)
            c2.print(dash._build_renderable())
            rendered = buf2.getvalue()
            self.assertIn("Backfill:", rendered)
            self.assertIn("[0/2]", rendered)
            self.assertIn("Target DB", rendered)
            self.assertIn("[3/10]", rendered)

        with tempfile.TemporaryDirectory() as tmpdir:
            root, sibling, db, row = _make_sample_tree()
            imp = _make_importer(tmpdir, page_workers=1)
            imp.dashboard = dash
            imp.dashboard.enabled = True
            imp._pre_resolve_duplicate_titles = MagicMock()
            imp._resolve_external_and_remote_references = MagicMock()
            imp._analyze_database_view_requirements = MagicMock(return_value={})
            imp._prefetch_resume_remote_verification = MagicMock()
            imp._flush_pending_database_views = MagicMock(return_value={})
            imp.resolve_pending_database_row_views = MagicMock()
            imp._resolve_and_update_single_node = MagicMock()
            imp._flush_pending_db_csv_notices = MagicMock()
            imp._import_node_recursive = MagicMock(return_value="conf-id")

            def fake_bf(cand, **kwargs):
                cb = kwargs.get("progress_cb")
                self.assertIsNotNone(cb)
                cb("    ⏳ [1/1] body=1 empty=0 child=0 err=0")
                return {
                    "status": "ok",
                    "fetched_body_rows": 1,
                    "fetched_child_nodes": 0,
                    "fetched_empty_rows": 0,
                    "error_rows": 0,
                }

            with patch("src.api_backfill.backfill_database_rows", side_effect=fake_bf), \
                 patch("src.api_backfill.overlay_backfill_onto_tree", return_value={"dbs_applied": 0, "rows_replaced_id": 0, "rows_hydrated_body": 0, "children_restored": 0}), \
                 patch("src.api_backfill.NotionBackfillClient", MagicMock()), \
                 patch("builtins.print") as mock_print:
                imp.import_tree(root, parent_id="space-root")

            # dashboard 有効時は backfill 進捗で raw print を行わない
            bf_prints = [c for c in mock_print.call_args_list if "Backfill" in str(c) or "[1/1]" in str(c)]
            self.assertEqual(bf_prints, [])
            self.assertFalse(dash.backfill_active)
            self.assertEqual(dash.backfill_done_dbs, 1)
            self.assertEqual(dash.backfill_total_dbs, 1)
            self.assertEqual(dash.backfill_status, "完了")


if __name__ == "__main__":
    unittest.main()
