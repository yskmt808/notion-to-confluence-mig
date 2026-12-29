import csv
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import project as project_cli
from src.delta_planner import (
    apply_database_row_level_delta,
    build_tree_snapshot,
    compute_node_content_hash,
    compute_tree_delta,
    find_notion_api_updates_since,
    hydrate_missing_attachments_via_api,
    load_snapshot,
    recreate_database_for_delta,
    save_snapshot,
    validate_since_timestamp,
)
from src.extractor import PageNode
from src.notion_marker import (
    NotionMigrationMarker,
    collect_external_referenced_row_and_descendant_ids,
    estimate_notion_mark_targets,
    select_nodes_for_notion_mark,
)
from src.project_manager import (
    add_group,
    build_migrate_cli_args,
    format_project_status_table,
    get_env_paths,
    get_group,
    init_project,
    record_test_run_feedback,
    save_run_manifest,
    update_group_fields,
)
from src.project_rollback import rollback_group
from src.registry import load_registry_file, save_registry_file


def _mk_uuid(hex_digit: str) -> str:
    return (hex_digit * 32)[:32]


def _mk_page(nid: str, title: str, node_type: str = "page", blocks=None, properties=None, children=None, last_edited_time=None) -> PageNode:
    n = PageNode(id=nid, title=title, node_type=node_type)
    n.blocks = list(blocks or [])
    n.properties = dict(properties or {})
    n.children = list(children or [])
    n.last_edited_time = last_edited_time
    return n


class TestProjectManager(unittest.TestCase):
    def test_init_add_group_and_build_cli_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project(
                "fy2026_mig",
                base_dir=tmp,
                test_space_key="TESTSP",
                prod_space_key="PRODSP",
                test_parent_id="1001",
                prod_parent_id="2001",
            )
            self.assertTrue(os.path.exists(os.path.join(proj_dir, "project.json")))
            self.assertTrue(os.path.exists(os.path.join(proj_dir, "groups.csv")))

            add_group(
                proj_dir,
                group_id="grp_sales",
                group_name="営業部",
                planned_date="2026-07-10",
                source_type="zip_dir",
                subtree_ids="aaaa1111,bbbb2222",
                page_workers=8,
                max_db_create_cells=5000,
            )
            with self.assertRaises(ValueError):
                add_group(proj_dir, group_id="grp_sales")

            # triage_only=True
            triage_args = build_migrate_cli_args(proj_dir, "grp_sales", env="test", phase="pre", triage_only=True)
            self.assertIn("--zip-dir", triage_args)
            self.assertIn("--confluence-space", triage_args)
            self.assertIn("TESTSP", triage_args)
            self.assertIn("--title-prefix", triage_args)
            self.assertIn("[TEST] ", triage_args)
            self.assertNotIn("--repair-inpage-links", triage_args)
            self.assertIn("--db-triage", triage_args)
            self.assertIn("--dry-run", triage_args)
            self.assertIn("--page-workers", triage_args)
            self.assertEqual(triage_args[triage_args.index("--page-workers") + 1], "8")
            self.assertEqual(triage_args[triage_args.index("--max-db-create-cells") + 1], "5000")

            # prod + existing triage csv
            triage_path = os.path.join(proj_dir, "triage", "grp_sales_db_triage.csv")
            with open(triage_path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["db_title", "recommendation", "max_db_create_cells"])
                w.writeheader()
                w.writerow({"db_title": "案件一覧", "recommendation": "", "max_db_create_cells": ""})

            prod_args = build_migrate_cli_args(proj_dir, "grp_sales", env="prod", phase="final")
            self.assertIn("PRODSP", prod_args)
            self.assertNotIn("--title-prefix", prod_args)
            self.assertIn("--import-db-triage", prod_args)
            self.assertIn(triage_path, prod_args)
            self.assertIn("--repair-inpage-links", prod_args)

            table = format_project_status_table(proj_dir)
            self.assertIn("grp_sales", table)
            self.assertIn("営業部", table)

    def test_all_generated_migrate_flags_exist_in_migrate_py(self):
        import re
        with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "migrate.py"), "r", encoding="utf-8") as f:
            src = f.read()
        parser_block = src[src.index("def main("):src.index("args = parser.parse_args()")]
        parser_flags = set(re.findall(r'"(--[a-z0-9-]+)"', parser_block))

        with tempfile.TemporaryDirectory() as tmp:
            pdir = init_project("chk", base_dir=tmp, test_space_key="TS", prod_space_key="PS", test_parent_id="1", prod_parent_id="2")
            add_group(pdir, "g_dir", source_type="zip_dir", subtree_ids="aaaa", exclude_child_subtrees=True, enrich_via_api=True, page_workers=4, max_db_create_cells=5000)
            add_group(pdir, "g_zip", source_type="zip", pre_source_path="sources/pre/g.zip", subtree_ids="bbbb")
            open(os.path.join(pdir, "triage", "g_dir_db_triage.csv"), "w").close()

            used_flags = {
                "--debug-report-dir",
                "--skip-notion-ids-file",
                "--hydrate-missing-attachments-via-api",
                "--job-index",
                "--job-total",
                "--job-root-name",
            }
            for gid in ("g_dir", "g_zip"):
                for kwargs in (dict(env="test", phase="pre", triage_only=True), dict(env="prod", phase="final", dry_run=True)):
                    for token in build_migrate_cli_args(pdir, gid, **kwargs):
                        if token.startswith("--"):
                            used_flags.add(token)
            self.assertEqual(sorted(used_flags - parser_flags), [])

    def test_per_group_confluence_space_and_parent_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project(
                "fy2026_mig",
                base_dir=tmp,
                test_space_key="DEF_TEST",
                prod_space_key="DEF_PROD",
                test_parent_id="1000",
                prod_parent_id="2000",
            )
            add_group(
                proj_dir,
                group_id="grp_hr",
                group_name="人事部",
                confluence_space_key="HR_PROD",
                confluence_parent_id="2222",
                test_confluence_space_key="HR_TEST",
                test_confluence_parent_id="1111",
            )
            # テスト環境: グループ固有テスト設定が優先される
            test_args = build_migrate_cli_args(proj_dir, "grp_hr", env="test", phase="pre")
            self.assertEqual(test_args[test_args.index("--confluence-space") + 1], "HR_TEST")
            self.assertEqual(test_args[test_args.index("--confluence-parent-id") + 1], "1111")

            # 本番環境: グループ固有本番設定が優先される
            prod_args = build_migrate_cli_args(proj_dir, "grp_hr", env="prod", phase="pre")
            self.assertEqual(prod_args[prod_args.index("--confluence-space") + 1], "HR_PROD")
            self.assertEqual(prod_args[prod_args.index("--confluence-parent-id") + 1], "2222")

            # テスト用未指定のグループは、本番スペースにフォールバックせず project.json の test デフォルトを使う
            add_group(
                proj_dir,
                group_id="grp_fin",
                group_name="経理部",
                confluence_space_key="FIN_PROD",
                confluence_parent_id="3333",
            )
            fin_test_args = build_migrate_cli_args(proj_dir, "grp_fin", env="test", phase="pre")
            self.assertEqual(fin_test_args[fin_test_args.index("--confluence-space") + 1], "DEF_TEST")
            self.assertEqual(fin_test_args[fin_test_args.index("--confluence-parent-id") + 1], "1000")

            fin_prod_args = build_migrate_cli_args(proj_dir, "grp_fin", env="prod", phase="pre")
            self.assertEqual(fin_prod_args[fin_prod_args.index("--confluence-space") + 1], "FIN_PROD")
            self.assertEqual(fin_prod_args[fin_prod_args.index("--confluence-parent-id") + 1], "3333")

            table = format_project_status_table(proj_dir)
            self.assertIn("HR_PROD/2222", table)
            self.assertIn("HR_TEST/1111", table)

    def test_record_test_run_feedback_and_413_triage_writeback(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p1", base_dir=tmp, test_space_key="T")
            add_group(proj_dir, group_id="g1", group_name="開発部")
            triage_path = os.path.join(proj_dir, "triage", "g1_db_triage.csv")
            with open(triage_path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["db_title", "recommendation"])
                w.writeheader()
                w.writerow({"db_title": "大規模課題DB", "recommendation": "要確認"})

            warnings = [
                "Database [大規模課題DB (DB)] exceeded 1MB (HTTP 413 on /views); recreated with 80/200 rows.",
                "Other warning",
            ]
            res = record_test_run_feedback(
                proj_dir,
                group_id="g1",
                elapsed_sec=123.45,
                nodes_count=50,
                errors_count=0,
                warnings_list=warnings,
                apply_triage_suggestions=True,
            )
            self.assertEqual(res["group"]["phase_status"], "ready")
            self.assertEqual(res["group"]["last_test_elapsed_sec"], "123.5")
            self.assertEqual(res["group"]["last_test_nodes"], "50")
            self.assertEqual(res["group"]["last_test_warnings"], "2")
            self.assertIn("大規模課題DB (DB)(80/200rows)", res["group"]["last_test_413_dbs"])
            self.assertEqual(res["triage_updated"], 1)

            with open(triage_path, "r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertIn("413縮小実績(80/200行)", rows[0]["recommendation"])

            # 重複回避サフィックス (2) や (DB) (2) が付いた警告タイトルでも db_triage.csv に一致すること
            res2 = record_test_run_feedback(
                proj_dir,
                group_id="g1",
                elapsed_sec=10.0,
                nodes_count=5,
                errors_count=0,
                warnings_list=[
                    "Database [大規模課題DB (DB) (2)] exceeded 1MB (HTTP 413 on /views); recreated with 40/200 rows.",
                ],
                apply_triage_suggestions=True,
            )
            self.assertEqual(res2["triage_updated"], 1)
            with open(triage_path, "r", encoding="utf-8-sig", newline="") as f:
                rows2 = list(csv.DictReader(f))
            self.assertIn("413縮小実績(40/200行)", rows2[0]["recommendation"])

            # 同名DBが複数ある場合、警告内の Notion ID に一致する行のみ追記されること
            dup_id_1 = _mk_uuid("1")
            dup_id_2 = _mk_uuid("2")
            with open(triage_path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["db_id", "db_title", "recommendation"])
                w.writeheader()
                w.writerow({"db_id": dup_id_1, "db_title": "同名DB", "recommendation": "ok1"})
                w.writerow({"db_id": dup_id_2, "db_title": "同名DB", "recommendation": "ok2"})
            dup_id_2_hyphen = f"{dup_id_2[:8]}-{dup_id_2[8:12]}-{dup_id_2[12:16]}-{dup_id_2[16:20]}-{dup_id_2[20:]}"
            res3 = record_test_run_feedback(
                proj_dir,
                group_id="g1",
                elapsed_sec=10.0,
                nodes_count=5,
                errors_count=0,
                warnings_list=[
                    f"[Step 2] Database [同名DB (2)] (Notion ID: {dup_id_2_hyphen}) exceeded 1MB (HTTP 413 on /views); deleted old DB (1) and recreated with 15/90 rows (New ID: 2, URL: u, status: resolved).",
                ],
                apply_triage_suggestions=True,
            )
            self.assertEqual(res3["triage_updated"], 1)
            with open(triage_path, "r", encoding="utf-8-sig", newline="") as f:
                rows3 = {r["db_id"]: r["recommendation"] for r in csv.DictReader(f)}
            self.assertEqual(rows3[dup_id_1], "ok1")
            self.assertIn("413縮小実績(15/90行)", rows3[dup_id_2])


class TestDeltaPlanner(unittest.TestCase):
    def test_content_hash_ignores_last_edited_time(self):
        n1 = _mk_page(_mk_uuid("a"), "ページA", blocks=[{"type": "paragraph", "text": "hello"}], last_edited_time="2026-06-01T00:00:00Z")
        n2 = _mk_page(_mk_uuid("a"), "ページA", blocks=[{"type": "paragraph", "text": "hello"}], last_edited_time="2026-06-15T12:00:00Z")
        self.assertEqual(compute_node_content_hash(n1), compute_node_content_hash(n2))

        n3 = _mk_page(_mk_uuid("a"), "ページA", blocks=[{"type": "paragraph", "text": "changed"}])
        self.assertNotEqual(compute_node_content_hash(n1), compute_node_content_hash(n3))

    def test_snapshot_and_tree_delta_with_db_rows(self):
        r1 = _mk_page(_mk_uuid("1"), "Row1", node_type="database_row", properties={"Status": "Open"})
        r2 = _mk_page(_mk_uuid("2"), "Row2", node_type="database_row", properties={"Status": "Done"})
        db_pre = _mk_page(_mk_uuid("d"), "Tasks", node_type="database", properties={"schema": {"Title": "title", "Status": "select"}}, children=[r1, r2])
        p_stay = _mk_page(_mk_uuid("a"), "Stay", blocks=[{"type": "paragraph", "text": "same"}])
        p_del = _mk_page(_mk_uuid("b"), "ToDelete", blocks=[{"type": "paragraph", "text": "bye"}])
        root_pre = _mk_page(_mk_uuid("0"), "Root", children=[p_stay, p_del, db_pre])

        snap = build_tree_snapshot(root_pre, migration_map={_mk_uuid("b"): {"confluence_id": "999", "url": "https://conf/999"}}, group_id="g1")
        with tempfile.TemporaryDirectory() as tmp:
            sp = os.path.join(tmp, "snap.json")
            save_snapshot(sp, snap)
            loaded = load_snapshot(sp)
            self.assertIsNotNone(loaded)

        # Final tree: p_stay unchanged, p_del deleted, p_new added, db row1 modified, row2 deleted, row3 added
        r1_mod = _mk_page(_mk_uuid("1"), "Row1", node_type="database_row", properties={"Status": "Closed"})
        r3_add = _mk_page(_mk_uuid("3"), "Row3", node_type="database_row", properties={"Status": "New"})
        db_final = _mk_page(_mk_uuid("d"), "Tasks", node_type="database", properties={"schema": {"Title": "title", "Status": "select"}}, children=[r1_mod, r3_add])
        p_stay_same = _mk_page(_mk_uuid("a"), "Stay", blocks=[{"type": "paragraph", "text": "same"}], last_edited_time="2026-07-01T00:00:00Z")
        p_new = _mk_page(_mk_uuid("c"), "NewPage", blocks=[{"type": "paragraph", "text": "hi"}])
        root_final = _mk_page(_mk_uuid("0"), "Root", children=[p_stay_same, p_new, db_final])

        plan = compute_tree_delta(root_final, loaded)
        self.assertIn(_mk_uuid("c"), plan.added_ids)
        self.assertIn(_mk_uuid("3"), plan.added_ids)
        self.assertIn(_mk_uuid("a"), plan.unchanged_ids)
        self.assertIn(_mk_uuid("d"), plan.modified_ids)
        self.assertIn(_mk_uuid("1"), plan.modified_ids)
        deleted_ids = {d["notion_id"] for d in plan.deleted_nodes}
        self.assertIn(_mk_uuid("b"), deleted_ids)
        self.assertIn(_mk_uuid("2"), deleted_ids)

        rd = plan.db_row_deltas[_mk_uuid("d")]
        self.assertFalse(rd.schema_changed)
        self.assertEqual(rd.added_row_ids, [_mk_uuid("3")])
        self.assertEqual(rd.modified_row_ids, [_mk_uuid("1")])
        self.assertEqual(rd.deleted_row_ids, [_mk_uuid("2")])

    @patch("src.delta_planner.requests.put")
    @patch("src.delta_planner.requests.get")
    def test_apply_database_row_level_delta_success_and_schema_fallback(self, mock_get, mock_put):
        r1 = _mk_page(_mk_uuid("1"), "Row1", node_type="database_row", properties={"Status": "Closed"})
        r3 = _mk_page(_mk_uuid("3"), "Row3", node_type="database_row", properties={"Status": "New"})
        db_node = _mk_page(_mk_uuid("d"), "Tasks", node_type="database", children=[r1, r3])

        client = MagicMock()
        client._database_put_unsupported = False
        client._db_put_base_url = "https://example.atlassian.net/wiki"
        client._db_put_auth = ("u", "t")
        client.get_database_entries.return_value = [
            {"values": {"col1": {"value": "Row1"}}},
            {"values": {"col1": {"value": "Row2"}}},
        ]

        converter = MagicMock()
        converter.generate_database_csv.return_value = (
            "<data>\nTitle,Status\nRow1,Closed\nRow3,New\n</data>"
        )

        mock_get.return_value = SimpleNamespace(ok=True, status_code=200, json=lambda: {"version": {"number": 3}})
        mock_put.return_value = SimpleNamespace(ok=True, status_code=200)

        from src.delta_planner import DatabaseRowDelta

        rd = DatabaseRowDelta(
            db_id=_mk_uuid("d"),
            db_title="Tasks",
            schema_changed=False,
            added_row_ids=[_mk_uuid("3")],
            modified_row_ids=[_mk_uuid("1")],
            deleted_row_ids=[_mk_uuid("2")],
        )
        ok, info = apply_database_row_level_delta(
            client=client,
            converter=converter,
            db_node=db_node,
            db_conf_id="db-123",
            row_delta=rd,
            prev_snapshot_rows={_mk_uuid("1"): {"title": "Row1"}, _mk_uuid("2"): {"title": "Row2"}},
        )
        self.assertTrue(ok)
        self.assertEqual(info, {"added": 1, "updated": 1, "deleted": 1})
        put_payload = mock_put.call_args.kwargs["json"]
        self.assertEqual(put_payload["version"]["number"], 4)
        csv_body = put_payload["body"]["value"]
        self.assertIn("add,,Row3,New", csv_body)
        self.assertIn("update,0,Row1,Closed", csv_body)
        self.assertIn("delete,1", csv_body)

        # Schema change should fall back without calling HTTP
        rd_schema = DatabaseRowDelta(db_id=_mk_uuid("d"), db_title="Tasks", schema_changed=True)
        ok2, info2 = apply_database_row_level_delta(client, converter, db_node, "db-123", rd_schema)
        self.assertFalse(ok2)
        self.assertEqual(info2["reason"], "schema_changed")

    @patch("src.delta_planner.requests.post")
    def test_find_notion_api_updates_since_early_stop_and_new_db(self, mock_post):
        known_page = _mk_uuid("1")
        known_db = _mk_uuid("2")
        known_row = _mk_uuid("3")
        new_page = _mk_uuid("4")
        new_db = _mk_uuid("5")
        new_db_row = _mk_uuid("6")
        old_page = _mk_uuid("7")

        prev_snap = {
            "version": 1,
            "captured_at": "2026-12-01T00:00:00Z",
            "nodes": {
                known_page: {"notion_id": known_page, "node_type": "page", "title": "KnownPage"},
                known_db: {
                    "notion_id": known_db,
                    "node_type": "database",
                    "title": "KnownDB",
                    "rows": {known_row: {"notion_id": known_row, "title": "KnownRow"}},
                },
                known_row: {"notion_id": known_row, "node_type": "database_row", "title": "KnownRow"},
            },
        }

        def _post_side_effect(url, **kwargs):
            if url.endswith("/v1/search"):
                return SimpleNamespace(
                    ok=True,
                    status_code=200,
                    json=lambda: {
                        "has_more": True,
                        "next_cursor": "cur_2",
                        "results": [
                            {
                                "object": "database",
                                "id": new_db,
                                "parent": {"type": "page_id", "page_id": known_page},
                                "title": [{"plain_text": "NewDB"}],
                                "url": "https://notion.so/newdb",
                                "last_edited_time": "2026-12-02T10:00:00.000Z",
                            },
                            {
                                "object": "page",
                                "id": new_db_row,
                                "parent": {"type": "database_id", "database_id": new_db},
                                "properties": {"Name": {"type": "title", "title": [{"plain_text": "RowInNewDB"}]}},
                                "last_edited_time": "2026-12-02T09:50:00.000Z",
                            },
                            {
                                "object": "page",
                                "id": new_page,
                                "parent": {"type": "page_id", "page_id": known_page},
                                "properties": {"Name": {"type": "title", "title": [{"plain_text": "NewPage"}]}},
                                "last_edited_time": "2026-12-02T09:00:00.000Z",
                            },
                            {
                                "object": "page",
                                "id": known_page,
                                "parent": {"type": "workspace", "workspace": True},
                                "properties": {"Name": {"type": "title", "title": [{"plain_text": "KnownPage"}]}},
                                "last_edited_time": "2026-12-02T08:00:00.000Z",
                            },
                            {
                                # Older than since -> triggers early stop!
                                "object": "page",
                                "id": old_page,
                                "parent": {"type": "workspace", "workspace": True},
                                "last_edited_time": "2026-11-30T23:59:00.000Z",
                            },
                        ],
                    },
                )
            # /v1/databases/{id}/query
            return SimpleNamespace(
                ok=True,
                status_code=200,
                json=lambda: {
                    "has_more": False,
                    "results": [
                        {"object": "page", "id": known_row, "last_edited_time": "2026-12-02T07:00:00.000Z"},
                    ],
                },
            )

        mock_post.side_effect = _post_side_effect
        res = find_notion_api_updates_since("tok", "2026-12-01T00:00:00Z", prev_snap, check_all_databases=True, rate_limit_delay=0.0)
        self.assertEqual(res.search_api_calls, 1)  # Early stop prevented 2nd page despite has_more=True
        self.assertEqual(res.db_query_api_calls, 1)
        self.assertEqual(res.modified_page_ids, [known_page])
        self.assertEqual([p["notion_id"] for p in res.added_pages], [new_page])
        self.assertEqual([d["notion_id"] for d in res.new_databases], [new_db])
        self.assertEqual(res.modified_db_row_ids_by_db.get(known_db), [known_row])

    def test_validate_since_timestamp_foolproofs(self):
        import datetime

        now = datetime.datetime(2026, 7, 10, 10, 0, 0, tzinfo=datetime.timezone.utc)
        snap = {"captured_at": "2026-07-09T12:00:00+00:00", "nodes": {}}

        # 1. 空文字は拒否
        with self.assertRaises(ValueError):
            validate_since_timestamp("", prev_snapshot=snap, now_utc=now)
        # 2. タイムゾーン無しは拒否
        with self.assertRaises(ValueError):
            validate_since_timestamp("2026-07-09T10:00:00", prev_snapshot=snap, now_utc=now)
        # 3. 日付のみは拒否
        with self.assertRaises(ValueError):
            validate_since_timestamp("2026-07-09", prev_snapshot=snap, now_utc=now)
        # 4. 現在時刻より未来は拒否
        with self.assertRaises(ValueError):
            validate_since_timestamp("2026-07-11T00:00:00Z", prev_snapshot=snap, now_utc=now)
        # 5. スナップショット記録時刻より後は拒否
        with self.assertRaises(ValueError):
            validate_since_timestamp("2026-07-09T13:00:00Z", prev_snapshot=snap, now_utc=now)
        # 6. 30日超前は拒否（allow_old_since=Trueで許可）
        with self.assertRaises(ValueError):
            validate_since_timestamp("2026-05-01T00:00:00Z", prev_snapshot=snap, now_utc=now)
        dt_old = validate_since_timestamp("2026-05-01T00:00:00Z", prev_snapshot=snap, now_utc=now, allow_old_since=True)
        self.assertEqual(dt_old.month, 5)
        # 7. 正常 (JST +09:00 -> UTC変換)
        dt_ok = validate_since_timestamp("2026-07-09T18:00:00+09:00", prev_snapshot=snap, now_utc=now)
        self.assertEqual(dt_ok, datetime.datetime(2026, 7, 9, 9, 0, 0, tzinfo=datetime.timezone.utc))

    def test_project_run_via_api_requires_valid_since(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_via", base_dir=tmp, prod_space_key="PROD")
            add_group(proj_dir, group_id="g1", group_name="G1")
            paths = get_env_paths(proj_dir, "prod", "g1")
            save_snapshot(paths["snapshot"], {"version": 1, "captured_at": "2026-07-09T12:00:00+00:00", "nodes": {}})

            with patch.dict(os.environ, {"NOTION_TOKEN": "tok"}):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    # --since 未指定でエラー停止すること
                    rc = project_cli.main(["--base-dir", tmp, "run", "p_via", "g1", "--env", "prod", "--phase", "final", "--via-api"])
                self.assertEqual(rc, 1)
                self.assertIn("未指定", buf.getvalue())


class TestNotionMarker(unittest.TestCase):
    def test_row_and_descendant_external_reference_selection(self):
        id_normal = _mk_uuid("1")
        id_db_a = _mk_uuid("2")
        id_row_unlinked = _mk_uuid("3")
        id_row_child_unlinked = _mk_uuid("4")
        id_row_linked = _mk_uuid("5")
        id_row_grandchild_linked = _mk_uuid("6")
        id_row_same_db_only = _mk_uuid("7")
        id_db_b = _mk_uuid("8")
        id_row_b = _mk_uuid("9")

        # DB A rows and descendants
        grandchild_linked = _mk_page(id_row_grandchild_linked, "孫ページ(外部参照あり)")
        child_under_linked = _mk_page(id_row_child_unlinked, "子ページ(未参照)", children=[grandchild_linked])
        row_linked = _mk_page(id_row_linked, "レコードA(外部参照あり)", node_type="database_row", children=[child_under_linked])
        # Same DB row referencing id_row_same_db_only -> should NOT qualify as external reference
        row_unlinked = _mk_page(
            id_row_unlinked,
            "レコードB(未参照)",
            node_type="database_row",
            blocks=[{"type": "paragraph", "text": f"see https://notion.so/{id_row_same_db_only}"}],
        )
        row_same_db_only = _mk_page(id_row_same_db_only, "レコードC(同一DB参照のみ)", node_type="database_row")
        db_a = _mk_page(id_db_a, "DB_A", node_type="database", children=[row_linked, row_unlinked, row_same_db_only])

        # DB B row referencing DB A's grandchild -> external (different DB)!
        row_b = _mk_page(
            id_row_b,
            "DB_Bレコード",
            node_type="database_row",
            properties={"Ref": f"https://notion.so/{id_row_grandchild_linked}"},
        )
        db_b = _mk_page(id_db_b, "DB_B", node_type="database", children=[row_b])

        # Normal page referencing row_linked
        normal_page = _mk_page(
            id_normal,
            "通常ページ",
            blocks=[{"type": "paragraph", "text": f"link to {id_row_linked}"}],
            children=[db_a, db_b],
        )

        ext_refs = collect_external_referenced_row_and_descendant_ids(normal_page)
        self.assertIn(id_row_linked, ext_refs)
        self.assertIn(id_row_grandchild_linked, ext_refs)
        self.assertNotIn(id_row_unlinked, ext_refs)
        self.assertNotIn(id_row_child_unlinked, ext_refs)
        self.assertNotIn(id_row_same_db_only, ext_refs)

        all_ids = [
            id_normal, id_db_a, id_row_unlinked, id_row_child_unlinked,
            id_row_linked, id_row_grandchild_linked, id_row_same_db_only, id_db_b, id_row_b,
        ]
        mmap = {nid: {"confluence_id": f"c_{i}", "url": f"https://conf/pages/c_{i}"} for i, nid in enumerate(all_ids)}
        selected = select_nodes_for_notion_mark(normal_page, mmap)
        selected_ids = {s["notion_id"] for s in selected}

        # Normal page, DB A, DB B always included; row_linked and grandchild_linked included; unreferenced rows/children excluded
        self.assertEqual(
            selected_ids,
            {id_normal, id_db_a, id_db_b, id_row_linked, id_row_grandchild_linked},
        )

    def test_database_wrapper_page_url_is_preferred_for_notion_mark(self):
        id_db = _mk_uuid("2")
        db_node = _mk_page(id_db, "WrappedDB", node_type="database")
        mmap = {
            id_db: {"confluence_id": "db-1", "url": "https://conf/database/db-1", "wrapper_page_id": "wrap-99"},
            f"{id_db}__wrapper": {"confluence_id": "wrap-99", "url": "https://conf/pages/wrap-99"},
        }
        selected = select_nodes_for_notion_mark(db_node, mmap)
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["node_type"], "database")
        self.assertEqual(selected[0]["confluence_url"], "https://conf/pages/wrap-99")

        est = estimate_notion_mark_targets(db_node, mmap, rate_limit_delay=0.35, api_latency_sec=0.5)
        self.assertEqual(est["total"], 1)
        self.assertEqual(est["databases"], 1)
        self.assertGreater(est["estimated_seconds"], 0.0)

    @patch("src.notion_marker.requests.patch")
    @patch("src.notion_marker.requests.get")
    def test_mark_database_description_and_rollback_restore(self, mock_get, mock_patch):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = os.path.join(tmp, "notion_marked.json")
            orig_desc = [{"type": "text", "text": {"content": "既存のDB説明"}}]
            mock_get.return_value = SimpleNamespace(ok=True, status_code=200, json=lambda: {"description": orig_desc})
            mock_patch.return_value = SimpleNamespace(ok=True, status_code=200, json=lambda: {})

            marker = NotionMigrationMarker("secret_tok", ledger_path, rate_limit_delay=0.0)
            targets = [{
                "notion_id": _mk_uuid("d"),
                "node_type": "database",
                "title": "課題DB",
                "confluence_url": "https://conf/pages/wrap-99",
            }]
            stats = marker.mark_nodes(targets, group_id="grp1", dry_run=False)
            self.assertEqual(stats, {"total": 1, "marked": 1, "skipped": 0, "failed": 0})
            sent_desc = mock_patch.call_args.kwargs["json"]["description"]
            self.assertEqual(sent_desc[-1]["text"]["content"], "既存のDB説明")
            self.assertEqual(sent_desc[1]["text"]["link"]["url"], "https://conf/pages/wrap-99")

            # Idempotent second call
            stats2 = marker.mark_nodes(targets, group_id="grp1", dry_run=False)
            self.assertEqual(stats2["skipped"], 1)

            # Rollback restores original description
            mock_patch.reset_mock()
            u_apply = marker.unmark_group("grp1", dry_run=False)
            self.assertEqual(u_apply["deleted"], 1)
            self.assertEqual(mock_patch.call_args.kwargs["json"]["description"], orig_desc)

    @patch("src.notion_marker.requests.delete")
    @patch("src.notion_marker.requests.patch")
    def test_mark_nodes_and_unmark_group(self, mock_patch, mock_delete):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = os.path.join(tmp, "notion_marked.json")
            # First call returns 400 on position -> falls back to standard append
            mock_patch.side_effect = [
                SimpleNamespace(ok=False, status_code=400, text="Invalid field: position"),
                SimpleNamespace(ok=True, status_code=200, json=lambda: {"results": [{"id": "blk-001"}]}),
            ]
            marker = NotionMigrationMarker("secret_tok", ledger_path, rate_limit_delay=0.0)
            targets = [{
                "notion_id": _mk_uuid("a"),
                "title": "通常ページ",
                "confluence_url": "https://conf/pages/101",
            }]
            stats = marker.mark_nodes(targets, group_id="grp1", dry_run=False)
            self.assertEqual(stats, {"total": 1, "marked": 1, "skipped": 0, "failed": 0})
            self.assertEqual(mock_patch.call_count, 2)

            # Second run should be idempotent (skipped)
            stats2 = marker.mark_nodes(targets, group_id="grp1", dry_run=False)
            self.assertEqual(stats2["skipped"], 1)
            self.assertEqual(stats2["marked"], 0)

            # Unmark dry-run
            u_dry = marker.unmark_group("grp1", dry_run=True)
            self.assertEqual(u_dry["planned"], 1)
            self.assertEqual(u_dry["deleted"], 0)
            mock_delete.assert_not_called()

            # Unmark apply
            mock_delete.return_value = SimpleNamespace(ok=True, status_code=200)
            u_apply = marker.unmark_group("grp1", dry_run=False)
            self.assertEqual(u_apply["deleted"], 1)
            mock_delete.assert_called_once()
            self.assertIn("/v1/blocks/blk-001", mock_delete.call_args.args[0])


class TestProjectRollbackAndCLI(unittest.TestCase):
    @patch("src.notion_marker.requests.delete")
    def test_rollback_dry_run_and_apply(self, mock_delete):
        mock_delete.return_value = SimpleNamespace(ok=True, status_code=200)
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_rb", base_dir=tmp, prod_space_key="PROD")
            add_group(proj_dir, group_id="g1", group_name="総務部")
            update_group_fields(proj_dir, "g1", {"phase_status": "finalized"})
            paths = get_env_paths(proj_dir, "prod", "g1")

            # Seed registry with g1 + another group g2
            n_parent = _mk_uuid("1")
            n_child = _mk_uuid("2")
            n_other = _mk_uuid("9")
            save_registry_file(paths["registry"], {
                "version": 1,
                "nodes": {
                    n_parent: {"confluence_id": "100", "title": "Parent", "node_type": "page"},
                    n_child: {"confluence_id": "200", "title": "ChildDB", "node_type": "database"},
                    n_other: {"confluence_id": "900", "title": "OtherGroup", "node_type": "page"},
                },
            })
            # Seed checkpoint & snapshot
            with open(paths["checkpoint"], "w", encoding="utf-8") as f:
                json.dump({"done": True}, f)
            save_snapshot(paths["snapshot"], {"version": 1, "nodes": {}})

            # Seed notion_marked.json
            with open(paths["notion_marked"], "w", encoding="utf-8") as f:
                json.dump({
                    n_parent: {
                        "notion_id": n_parent,
                        "group_id": "g1",
                        "title": "Parent",
                        "callout_block_id": "blk-parent",
                    }
                }, f)

            # Seed run_manifest (parent created before child)
            save_run_manifest(
                proj_dir,
                env="prod",
                group_id="g1",
                phase="final",
                created_nodes=[
                    {"notion_id": n_parent, "confluence_id": "100", "title": "Parent", "node_type": "page"},
                    {"notion_id": n_child, "confluence_id": "200", "title": "ChildDB", "node_type": "database"},
                ],
            )

            # 0. phase="final" は Notion マークと status のみ取り消し、Confluence / registry / checkpoint / snapshot は維持すること
            res_final_rb = rollback_group(
                proj_dir,
                env="prod",
                group_id="g1",
                phase="final",
                apply=True,
                confluence_client=MagicMock(),
                notion_token="tok",
            )
            self.assertEqual(res_final_rb["confluence_planned"], 0)
            self.assertEqual(res_final_rb["confluence_deleted"], 0)
            self.assertEqual(res_final_rb["registry_removed_count"], 0)
            self.assertEqual(res_final_rb["notion_unmark"]["deleted"], 1)
            self.assertTrue(os.path.exists(paths["checkpoint"]))
            self.assertTrue(os.path.exists(paths["snapshot"]))
            self.assertEqual(get_group(proj_dir, "g1")["phase_status"], "pre_transferred")

            # 再マーク用に notion_marked.json を戻して phase="all" を検証
            with open(paths["notion_marked"], "w", encoding="utf-8") as f:
                json.dump({
                    n_parent: {
                        "notion_id": n_parent,
                        "group_id": "g1",
                        "title": "Parent",
                        "callout_block_id": "blk-parent",
                    }
                }, f)

            # 1. DRY-RUN (phase="all")
            res_dry = rollback_group(proj_dir, env="prod", group_id="g1", phase="all", apply=False)
            self.assertTrue(res_dry["dry_run"])
            self.assertEqual(res_dry["confluence_planned"], 2)
            self.assertEqual(res_dry["confluence_deleted"], 0)
            self.assertEqual(res_dry["notion_unmark"]["planned"], 1)
            self.assertEqual(res_dry["registry_removed_count"], 2)
            self.assertTrue(os.path.exists(paths["checkpoint"]))
            self.assertTrue(os.path.exists(paths["snapshot"]))

            # 2. APPLY
            deleted_order = []
            conf_client = MagicMock()
            conf_client.delete_database.side_effect = lambda cid: deleted_order.append(("db", cid)) or True
            conf_client.delete_page.side_effect = lambda cid: deleted_order.append(("page", cid)) or True

            res_apply = rollback_group(
                proj_dir,
                env="prod",
                group_id="g1",
                phase="all",
                apply=True,
                confluence_client=conf_client,
                notion_token="tok",
            )
            self.assertFalse(res_apply["dry_run"])
            self.assertEqual(res_apply["confluence_deleted"], 2)
            # Child DB deleted before parent page
            self.assertEqual(deleted_order, [("db", "200"), ("page", "100")])
            self.assertEqual(res_apply["notion_unmark"]["deleted"], 1)
            self.assertIsNotNone(res_apply["registry_backup_path"])
            self.assertTrue(os.path.exists(res_apply["registry_backup_path"]))
            self.assertFalse(os.path.exists(paths["checkpoint"]))
            self.assertFalse(os.path.exists(paths["snapshot"]))

            # Other group entry preserved in registry
            reg_after = load_registry_file(paths["registry"])
            self.assertIn(n_other, reg_after["nodes"])
            self.assertNotIn(n_parent, reg_after["nodes"])
            self.assertNotIn(n_child, reg_after["nodes"])
            self.assertEqual(get_group(proj_dir, "g1")["phase_status"], "planned")

    def test_delete_page_and_db_retry_429_and_rollback_prints_progress(self):
        import contextlib
        import io
        from src.importer import ConfluenceClient

        client = ConfluenceClient("https://example.atlassian.net/wiki", "u", "t")
        client._sleep_with_rate_limit = MagicMock()
        r_429 = SimpleNamespace(status_code=429, headers={"Retry-After": "0"}, text="rate limited")
        r_ok = SimpleNamespace(status_code=204, headers={}, text="")
        client._http_request = MagicMock(side_effect=[r_429, r_ok, r_429, r_ok])

        self.assertTrue(client.delete_page("p-1"))
        self.assertTrue(client.delete_database("d-1"))
        self.assertEqual(client._http_request.call_count, 4)
        self.assertEqual(client._sleep_with_rate_limit.call_count, 2)

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_rb_prog", base_dir=tmp, prod_space_key="PROD")
            add_group(proj_dir, group_id="g1", group_name="総務部")
            paths = get_env_paths(proj_dir, "prod", "g1")
            n1 = _mk_uuid("1")
            save_registry_file(paths["registry"], {
                "version": 1,
                "nodes": {n1: {"confluence_id": "100", "title": "Page1", "node_type": "page"}},
            })
            manifest_dir = os.path.join(paths["runs_dir"], "20261223_010000_g1_pre")
            os.makedirs(manifest_dir, exist_ok=True)
            with open(os.path.join(manifest_dir, "run_manifest.json"), "w", encoding="utf-8") as mf:
                json.dump({
                    "group_id": "g1",
                    "env": "prod",
                    "phase": "pre",
                    "created_nodes": [{"notion_id": n1, "confluence_id": "100", "title": "Page1", "node_type": "page"}],
                }, mf)

            mock_client = MagicMock()
            mock_client.delete_page.return_value = True
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                res = rollback_group(
                    proj_dir,
                    env="prod",
                    group_id="g1",
                    phase="all",
                    apply=True,
                    confluence_client=mock_client,
                    delete_interval_sec=0.0,
                )
            out = buf.getvalue()
            self.assertEqual(res["confluence_deleted"], 1)
            self.assertIn("Confluence ノード削除を開始します", out)
            self.assertIn("削除進捗: 1/1 (100.0%)", out)
            self.assertIn("Confluence ノード削除完了", out)

    def test_project_cli_smoke(self):
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc1 = project_cli.main(["--base-dir", tmp, "init", "demo", "--test-space", "TS", "--prod-space", "PS"])
                rc2 = project_cli.main(["--base-dir", tmp, "add-group", "demo", "grp_a", "--name", "A部", "--planned-date", "2026-08-01"])
                rc3 = project_cli.main(["--base-dir", tmp, "status", "demo"])
                rc4 = project_cli.main(["--base-dir", tmp, "rollback", "demo", "grp_a", "--env", "prod"])
            self.assertEqual((rc1, rc2, rc3, rc4), (0, 0, 0, 0))
            out = buf.getvalue()
            self.assertIn("grp_a", out)
            self.assertIn("DRY-RUN", out)

    def test_importer_skip_notion_ids_skips_unchanged_and_updates_modified_child(self):
        from src.importer import ConfluenceImporter

        n_unchanged_parent = _mk_page(_mk_uuid("a"), "UnchangedParent")
        n_modified_child = _mk_page(_mk_uuid("b"), "ModifiedChild", blocks=[{"type": "paragraph", "text": "updated"}])
        n_unchanged_parent.children = [n_modified_child]

        with tempfile.TemporaryDirectory() as tmp:
            reg_path = os.path.join(tmp, "registry.json")
            save_registry_file(reg_path, {
                "version": 1,
                "nodes": {
                    _mk_uuid("a"): {"confluence_id": "1001", "title": "UnchangedParent", "node_type": "page", "url": "https://conf/1001"},
                    _mk_uuid("b"): {"confluence_id": "1002", "title": "ModifiedChild", "node_type": "page", "url": "https://conf/1002"},
                },
            })
            checkpoint = MagicMock()
            checkpoint.get_migration_map.return_value = {}
            checkpoint.is_migrated.return_value = False
            checkpoint.is_pass1_done.return_value = False
            checkpoint.is_pass2_done.return_value = False
            checkpoint.mark_pass2_done = MagicMock()
            cancel_mgr = MagicMock()
            cancel_mgr.check_cancelled = MagicMock()
            telemetry = MagicMock()
            telemetry.errors = []
            telemetry.warnings = []

            importer = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SP",
                checkpoint=checkpoint,
                cancel_manager=cancel_mgr,
                telemetry=telemetry,
                registry_path=reg_path,
                skip_notion_ids={_mk_uuid("a")},
            )
            importer.client = MagicMock()
            importer.client.get_space_id.return_value = "sp-1"
            importer.client.get_page_by_title.return_value = {"id": "1002", "title": "ModifiedChild", "version": {"number": 1}, "_links": {"webui": "/pages/1002"}}
            importer.client.get_page_by_id.return_value = {"id": "1002", "title": "ModifiedChild", "version": {"number": 1}, "_links": {"webui": "/pages/1002"}}
            importer.client.update_page.return_value = {"id": "1002", "title": "ModifiedChild", "version": {"number": 2}, "_links": {"webui": "/pages/1002"}}

            importer._import_node_recursive(n_unchanged_parent, parent_id="999", overwrite=True, allow_sub_parallel=False)

            # UnchangedParent (1001) はスキップされ、ModifiedChild (1002) のみ更新される
            updated_ids = [
                c.kwargs.get("page_id") or (c.args[0] if c.args else None)
                for c in importer.client.update_page.call_args_list
            ]
            self.assertNotIn("1001", updated_ids)
            self.assertIn("1002", updated_ids)
            importer.client.create_page.assert_not_called()

    def test_importer_delta_updates_existing_registry_page_when_title_lookup_misses(self):
        from src.importer import ConfluenceImporter

        n_renamed = _mk_page(_mk_uuid("b"), "RenamedTitle", blocks=[{"type": "paragraph", "text": "updated body"}])

        with tempfile.TemporaryDirectory() as tmp:
            reg_path = os.path.join(tmp, "registry.json")
            save_registry_file(reg_path, {
                "version": 1,
                "nodes": {
                    _mk_uuid("b"): {
                        "confluence_id": "1002",
                        "title": "OldTitle",
                        "node_type": "page",
                        "space_key": "SP",
                        "url": "https://conf/1002",
                    },
                },
            })
            checkpoint = MagicMock()
            checkpoint.get_migration_map.return_value = {}
            checkpoint.is_migrated.return_value = False
            checkpoint.is_pass1_done.return_value = False
            checkpoint.is_pass2_done.return_value = False
            checkpoint.is_shell_created.return_value = False
            checkpoint.mark_pass2_done = MagicMock()
            cancel_mgr = MagicMock()
            cancel_mgr.check_cancelled = MagicMock()
            telemetry = MagicMock()
            telemetry.errors = []
            telemetry.warnings = []

            importer = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SP",
                checkpoint=checkpoint,
                cancel_manager=cancel_mgr,
                telemetry=telemetry,
                registry_path=reg_path,
            )
            importer.client = MagicMock()
            importer.client.get_space_id.return_value = "sp-1"
            importer.client.get_page_by_title.return_value = None
            importer.client.get_database_by_title.return_value = None
            importer.client.get_page_by_id.return_value = {
                "id": "1002",
                "title": "OldTitle",
                "status": "current",
                "version": {"number": 1},
                "_links": {"webui": "/spaces/SP/pages/1002"},
            }
            importer.client.update_page.return_value = {
                "id": "1002",
                "title": "RenamedTitle",
                "version": {"number": 2},
                "_links": {"webui": "/spaces/SP/pages/1002"},
            }

            importer._import_node_recursive(n_renamed, parent_id="999", overwrite=True, allow_sub_parallel=False)

            importer.client.create_page.assert_not_called()
            updated_calls = importer.client.update_page.call_args_list
            self.assertTrue(any((c.kwargs.get("page_id") == "1002" and c.kwargs.get("title") == "RenamedTitle") for c in updated_calls))

    def test_importer_delta_reuses_registry_page_without_spurious_suffix_when_title_unchanged(self):
        from src.importer import ConfluenceImporter

        n_same = _mk_page(_mk_uuid("b"), "SameTitle", blocks=[{"type": "paragraph", "text": "updated body"}])

        with tempfile.TemporaryDirectory() as tmp:
            reg_path = os.path.join(tmp, "registry.json")
            save_registry_file(reg_path, {
                "version": 1,
                "nodes": {
                    _mk_uuid("b"): {
                        "confluence_id": "1002",
                        "title": "SameTitle",
                        "node_type": "page",
                        "space_key": "SP",
                        "url": "https://conf/1002",
                    },
                    _mk_uuid("c"): {
                        "confluence_id": "1003",
                        "title": "SameTitle",
                        "node_type": "page",
                        "space_key": "SP",
                        "url": "https://conf/1003",
                    },
                },
            })
            checkpoint = MagicMock()
            checkpoint.get_migration_map.return_value = {}
            checkpoint.is_migrated.return_value = False
            checkpoint.is_pass1_done.return_value = False
            checkpoint.is_pass2_done.return_value = False
            checkpoint.is_shell_created.return_value = False
            checkpoint.mark_pass2_done = MagicMock()
            cancel_mgr = MagicMock()
            cancel_mgr.check_cancelled = MagicMock()
            telemetry = MagicMock()
            telemetry.errors = []
            telemetry.warnings = []

            importer = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SP",
                checkpoint=checkpoint,
                cancel_manager=cancel_mgr,
                telemetry=telemetry,
                registry_path=reg_path,
            )
            importer.client = MagicMock()
            importer.client.get_space_id.return_value = "sp-1"
            importer.client.get_page_by_title.return_value = {"id": "1003", "title": "SameTitle", "version": {"number": 1}}
            importer.client.get_database_by_title.return_value = None
            importer.client.get_page_by_id.return_value = {
                "id": "1002",
                "title": "SameTitle",
                "status": "current",
                "version": {"number": 1},
                "_links": {"webui": "/spaces/SP/pages/1002"},
            }
            importer.client.update_page.return_value = {
                "id": "1002",
                "title": "SameTitle",
                "version": {"number": 2},
                "_links": {"webui": "/spaces/SP/pages/1002"},
            }

            importer._import_node_recursive(n_same, parent_id="999", overwrite=True, allow_sub_parallel=False)

            importer.client.create_page.assert_not_called()
            updated_calls = importer.client.update_page.call_args_list
            self.assertTrue(any((c.kwargs.get("page_id") == "1002" and c.kwargs.get("title") == "SameTitle") for c in updated_calls))

    def test_importer_delta_deletes_existing_registry_db_before_recreate_when_title_lookup_misses(self):
        from src.importer import ConfluenceImporter

        row = _mk_page(_mk_uuid("1"), "Row1", node_type="database_row")
        db_node = _mk_page(_mk_uuid("d"), "Tasks", node_type="database", children=[row])
        db_node.properties = {"schema": {"Name": {"type": "title"}}}

        with tempfile.TemporaryDirectory() as tmp:
            reg_path = os.path.join(tmp, "registry.json")
            save_registry_file(reg_path, {
                "version": 1,
                "nodes": {
                    _mk_uuid("d"): {
                        "confluence_id": "db-old-1",
                        "title": "Tasks",
                        "node_type": "database",
                        "space_key": "SP",
                        "url": "https://conf/database/db-old-1",
                    },
                },
            })
            checkpoint = MagicMock()
            checkpoint.get_migration_map.return_value = {}
            checkpoint.is_migrated.return_value = False
            checkpoint.is_pass1_done.return_value = False
            checkpoint.is_pass2_done.return_value = False
            checkpoint.is_shell_created.return_value = False
            checkpoint.mark_pass2_done = MagicMock()
            cancel_mgr = MagicMock()
            cancel_mgr.check_cancelled = MagicMock()
            telemetry = MagicMock()
            telemetry.errors = []
            telemetry.warnings = []

            importer = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SP",
                checkpoint=checkpoint,
                cancel_manager=cancel_mgr,
                telemetry=telemetry,
                registry_path=reg_path,
            )
            call_order = []
            importer.client = MagicMock()
            importer.client.get_space_id.return_value = "sp-1"
            importer.client.get_page_by_title.return_value = None
            importer.client.get_database_by_title.return_value = None
            importer.client.get_database_by_id.return_value = {
                "id": "db-old-1",
                "title": "Tasks",
                "status": "current",
            }
            importer.client.delete_database.side_effect = lambda did: call_order.append(("delete", did)) or True
            importer.client.create_database.side_effect = lambda **kw: (
                call_order.append(("create", kw.get("title")))
                or {"id": "db-new-2", "title": kw.get("title"), "_links": {"webui": "/spaces/SP/database/db-new-2"}}
            )
            importer.client.create_database_view.return_value = {"id": "v1", "name": "すべてのデータ", "type": "table"}
            importer.client.get_database_entries.return_value = []

            importer._import_node_recursive(db_node, parent_id="999", overwrite=True, allow_sub_parallel=False)

            importer.client.delete_database.assert_called_once_with("db-old-1")
            importer.client.create_database.assert_called_once()
            self.assertEqual(call_order, [("delete", "db-old-1"), ("create", "Tasks")])
            importer.client.create_page.assert_not_called()

    def test_importer_delta_refreshes_recreated_db_links_on_skipped_pages(self):
        from src.importer import ConfluenceImporter

        n_skip = _mk_page(_mk_uuid("a"), "UnchangedRefPage")
        row = _mk_page(_mk_uuid("1"), "Row1", node_type="database_row")
        db_node = _mk_page(_mk_uuid("d"), "Tasks", node_type="database", children=[row])
        db_node.properties = {"schema": {"Name": {"type": "title"}}}
        n_skip.children = [db_node]

        with tempfile.TemporaryDirectory() as tmp:
            reg_path = os.path.join(tmp, "registry.json")
            save_registry_file(reg_path, {
                "version": 1,
                "nodes": {
                    _mk_uuid("a"): {
                        "confluence_id": "1001",
                        "title": "UnchangedRefPage",
                        "node_type": "page",
                        "space_key": "SP",
                        "url": "https://example.atlassian.net/wiki/spaces/SP/pages/1001",
                    },
                    _mk_uuid("d"): {
                        "confluence_id": "db-old-1",
                        "title": "Tasks",
                        "node_type": "database",
                        "space_key": "SP",
                        "url": "https://example.atlassian.net/wiki/spaces/SP/database/db-old-1",
                    },
                },
            })
            checkpoint = MagicMock()
            checkpoint.get_migration_map.return_value = {}
            checkpoint.is_migrated.return_value = False
            checkpoint.is_pass1_done.return_value = False
            checkpoint.is_pass2_done.return_value = False
            checkpoint.is_shell_created.return_value = False
            checkpoint.mark_pass2_done = MagicMock()
            cancel_mgr = MagicMock()
            cancel_mgr.check_cancelled = MagicMock()
            telemetry = MagicMock()
            telemetry.errors = []
            telemetry.warnings = []

            importer = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SP",
                checkpoint=checkpoint,
                cancel_manager=cancel_mgr,
                telemetry=telemetry,
                registry_path=reg_path,
                skip_notion_ids={_mk_uuid("a")},
            )
            importer.client = MagicMock()
            importer.client.base_url = "https://example.atlassian.net/wiki"
            importer.client.web_url = "https://example.atlassian.net/wiki"
            importer.client.get_space_id.return_value = "sp-1"
            importer.client.get_page_by_title.return_value = None
            importer.client.get_database_by_title.return_value = None
            importer.client.get_database_by_id.return_value = {
                "id": "db-old-1",
                "title": "Tasks",
                "status": "current",
            }
            importer.client.delete_database.return_value = True
            importer.client.create_database.return_value = {
                "id": "db-new-2",
                "title": "Tasks",
                "_links": {"webui": "/spaces/SP/database/db-new-2"},
            }
            importer.client.create_database_view.return_value = {"id": "v1", "name": "すべてのデータ", "type": "table"}
            importer.client.get_database_entries.return_value = []
            importer.client.search_pages_containing_text.return_value = ["1001"]
            importer.client.get_page_by_id.return_value = {
                "id": "1001",
                "title": "UnchangedRefPage",
                "space": {"key": "SP"},
                "version": {"number": 3},
                "body": {
                    "storage": {
                        "value": '<p><a href="https://example.atlassian.net/wiki/spaces/SP/database/db-old-1">Tasks</a></p>'
                    }
                },
            }
            importer.client.update_page.return_value = {"id": "1001", "version": {"number": 4}}

            importer.import_tree(n_skip, parent_id="999", overwrite=True)

            updated_1001 = [
                c for c in importer.client.update_page.call_args_list
                if c.kwargs.get("page_id") == "1001"
            ]
            self.assertEqual(len(updated_1001), 1)
            self.assertIn("/database/db-new-2", updated_1001[0].kwargs["body"])
            self.assertNotIn("db-old-1", updated_1001[0].kwargs["body"])

    @patch("project.subprocess.run")
    def test_project_run_final_passes_skip_notion_ids_file(self, mock_run):
        import zipfile

        mock_run.return_value = SimpleNamespace(returncode=0)
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_delta", base_dir=tmp, prod_space_key="PROD", prod_parent_id="999")
            add_group(proj_dir, group_id="g1", group_name="G1", source_type="zip", final_source_path="sources/final/g1.zip", enrich_via_api=False)
            paths = get_env_paths(proj_dir, "prod", "g1")

            # Create a tiny valid export zip
            n_keep_id = _mk_uuid("a")
            n_mod_id = _mk_uuid("b")
            final_zip = os.path.join(proj_dir, "sources", "final", "g1.zip")
            os.makedirs(os.path.dirname(final_zip), exist_ok=True)
            with zipfile.ZipFile(final_zip, "w") as zf:
                zf.writestr(
                    f"Keep {n_keep_id}.html",
                    f"<html><head><title>Keep</title></head><body><article><h1 class='page-title'>Keep</h1><div class='page-body'><p>same</p></div></article></body></html>",
                )
                zf.writestr(
                    f"Mod {n_mod_id}.html",
                    f"<html><head><title>Mod</title></head><body><article><h1 class='page-title'>Mod</h1><div class='page-body'><p>new text</p></div></article></body></html>",
                )

            # Extract once to get exact hash for Keep, and a stale hash for Mod
            from src.html_extractor import HtmlZipExtractor
            from src.delta_planner import compute_node_content_hash
            t = HtmlZipExtractor(final_zip).extract_tree()
            keep_hash = ""
            for c in ([t] if not getattr(t, "_is_virtual_container", False) else t.children):
                if (c.id or "").replace("-", "") == n_keep_id:
                    keep_hash = compute_node_content_hash(c)
            save_snapshot(paths["snapshot"], {
                "version": 1,
                "nodes": {
                    n_keep_id: {"notion_id": n_keep_id, "node_type": "page", "title": "Keep", "content_hash": keep_hash},
                    n_mod_id: {"notion_id": n_mod_id, "node_type": "page", "title": "Mod", "content_hash": "old_hash"},
                },
            })

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = project_cli.main([
                    "--base-dir", tmp, "run", "p_delta", "g1", "--env", "prod", "--phase", "final", "--no-notion-mark", "--apply"
                ])
            self.assertEqual(rc, 0)
            called_cmd = mock_run.call_args.args[0]
            self.assertIn("--skip-notion-ids-file", called_cmd)
            skip_path = called_cmd[called_cmd.index("--skip-notion-ids-file") + 1]
            with open(skip_path, "r", encoding="utf-8") as sf:
                skip_data = json.load(sf)
            self.assertIn(n_keep_id, skip_data["unchanged_ids"])
            self.assertNotIn(n_mod_id, skip_data["unchanged_ids"])

            # phase=pre の2回目実行でもスナップショットがあれば差分スキップが有効になり、--full で無効化できること
            pre_zip = os.path.join(proj_dir, "sources", "pre", "g1_pre.zip")
            with zipfile.ZipFile(pre_zip, "w") as zf:
                zf.writestr(
                    f"Keep {n_keep_id}.html",
                    f"<html><head><title>Keep</title></head><body><article><h1 class='page-title'>Keep</h1><div class='page-body'><p>same</p></div></article></body></html>",
                )
            update_group_fields(proj_dir, "g1", {"pre_source_path": "sources/pre/g1_pre.zip"})

            mock_run.reset_mock()
            with redirect_stdout(io.StringIO()):
                rc_pre_delta = project_cli.main([
                    "--base-dir", tmp, "run", "p_delta", "g1", "--env", "prod", "--phase", "pre", "--apply"
                ])
            self.assertEqual(rc_pre_delta, 0)
            self.assertIn("--skip-notion-ids-file", mock_run.call_args.args[0])
            # pre 完了時にマーク予定件数・推定時間が groups.csv に記録されること
            save_registry_file(paths["registry"], {
                "version": 1,
                "nodes": {n_keep_id: {"confluence_id": "100", "title": "Keep", "node_type": "page", "url": "https://conf/100"}},
            })
            buf_est = io.StringIO()
            with redirect_stdout(buf_est):
                rc_pre_est = project_cli.main([
                    "--base-dir", tmp, "run", "p_delta", "g1", "--env", "prod", "--phase", "pre", "--apply"
                ])
            self.assertEqual(rc_pre_est, 0)
            self.assertIn("Notion 移行済みマーク付与予定: 合計 1件", buf_est.getvalue())
            self.assertEqual(get_group(proj_dir, "g1")["estimated_mark_targets"], "1")

            mock_run.reset_mock()
            with redirect_stdout(io.StringIO()):
                rc_pre_full = project_cli.main([
                    "--base-dir", tmp, "run", "p_delta", "g1", "--env", "prod", "--phase", "pre", "--full", "--apply"
                ])
            self.assertEqual(rc_pre_full, 0)
            self.assertNotIn("--skip-notion-ids-file", mock_run.call_args.args[0])

    def test_collect_warnings_and_errors_ignores_none_placeholders(self):
        with tempfile.TemporaryDirectory() as tmp:
            md_path = os.path.join(tmp, "migration_issues_20261214_160000.md")
            with open(md_path, "w", encoding="utf-8") as f:
                f.write(
                    "# レポート\n"
                    "## 1. Step 2 失敗一覧 (0 件)\n"
                    "- なし\n"
                    "## 2. 移行中の警告一覧 (1 件)\n"
                    "- Database [Tasks] exceeded 1MB\n"
                    "  - 補足詳細\n"
                    "## 3. 整合性検証 (Step 3) 失敗一覧 (0 ページ)\n"
                    "- なし\n"
                    "## 4. 整合性検証 (Step 3) 警告一覧 (0 ページ)\n"
                    "- なし\n"
                )
            err_cnt, warn_list = project_cli._collect_warnings_and_errors_from_report_dir(tmp)
            self.assertEqual(err_cnt, 0)
            self.assertEqual(warn_list, ["Database [Tasks] exceeded 1MB"])

    @patch("src.importer.time.sleep")
    @patch("src.importer.requests.put")
    @patch("src.importer.requests.get")
    def test_create_database_view_retries_on_timeout_and_records_warning_on_failure(self, mock_get, mock_put, mock_sleep):
        import requests as req_lib
        from src.importer import ConfluenceClient, ConfluenceImporter

        client = ConfluenceClient("https://example.atlassian.net/wiki", "u", "t")
        client._db_put_base_url = "https://example.atlassian.net/wiki"
        client._db_put_auth = ("u", "t")
        client.get_database_views = MagicMock(side_effect=[[], [{"id": "v1", "name": "ViewA"}]])
        mock_get.return_value = SimpleNamespace(ok=True, status_code=200, json=lambda: {"version": {"number": 1}})
        # 1回目 ReadTimeout -> 2回目成功
        mock_put.side_effect = [
            req_lib.exceptions.ReadTimeout("timed out"),
            SimpleNamespace(ok=True, status_code=200, text=""),
        ]

        res = client.create_database_view("db-1", "ViewA")
        self.assertEqual(res, {"id": "v1", "name": "ViewA"})
        self.assertEqual(mock_put.call_count, 2)

        # リトライ上限超過時に _provision_database_views_for_node が telemetry.record_warning を呼ぶこと
        checkpoint = MagicMock()
        cancel_mgr = MagicMock()
        telemetry = MagicMock()
        importer = ConfluenceImporter("https://example.atlassian.net/wiki", "u", "t", "SP", checkpoint, cancel_mgr, telemetry)
        importer.client = MagicMock()
        importer.client._database_put_unsupported = False
        importer.client.get_database_views.side_effect = req_lib.exceptions.ReadTimeout("persistent timeout")
        db_node = _mk_page(_mk_uuid("d"), "TimeoutDB", node_type="database")
        importer._provision_database_views_for_node(db_node, "db-1", [], [], [])
        telemetry.record_warning.assert_called_once()
        self.assertIn("TimeoutDB", telemetry.record_warning.call_args.args[0])

    @patch("src.importer.requests.delete")
    def test_delete_database_falls_back_to_classic_auth_on_403(self, mock_delete):
        from src.importer import ConfluenceClient

        client = ConfluenceClient("https://api.atlassian.com/ex/confluence/cid/wiki", "scoped_u", "scoped_t")
        client._db_put_base_url = "https://example.atlassian.net/wiki"
        client._db_put_auth = ("classic_u", "classic_t")
        mock_delete.side_effect = [
            SimpleNamespace(status_code=403, text="Forbidden"),
            SimpleNamespace(status_code=204, text=""),
        ]
        ok = client.delete_database("db-999")
        self.assertTrue(ok)
        self.assertEqual(mock_delete.call_count, 2)
        self.assertEqual(mock_delete.call_args_list[1].kwargs["auth"], ("classic_u", "classic_t"))

    def test_heading_4_converts_to_h4_without_unsupported_warning(self):
        from src.converter import NotionToConfluenceConverter

        conv = NotionToConfluenceConverter()
        blocks = [
            {
                "id": _mk_uuid("h"),
                "type": "heading_4",
                "heading_4": {
                    "rich_text": [{"type": "text", "text": {"content": "小見出し4"}, "plain_text": "小見出し4"}],
                    "color": "default",
                },
            }
        ]
        html_out = conv.blocks_to_storage_format(blocks)
        self.assertIn("<h4>", html_out)
        self.assertIn("小見出し4", html_out)
        self.assertNotIn("未対応ブロック", html_out)

    @patch("project.find_notion_api_updates_since")
    @patch("project.NotionExtractor")
    @patch("src.importer.ConfluenceImporter")
    def test_via_api_final_writes_structured_progress_log(self, mock_imp_cls, mock_ext_cls, mock_find_delta):
        from src.delta_planner import ApiDeltaResult

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_log", base_dir=tmp, prod_space_key="PROD", prod_parent_id="999")
            add_group(proj_dir, group_id="g1", group_name="G1", pre_exported_at="2026-12-01T00:00:00Z")
            paths = get_env_paths(proj_dir, "prod", "g1")
            save_snapshot(paths["snapshot"], {"version": 1, "captured_at": "2026-12-01T01:00:00Z", "nodes": {}})

            mod_id = _mk_uuid("a")
            mock_find_delta.return_value = ApiDeltaResult(
                since_iso="2026-12-01T00:00:00.000Z",
                modified_page_ids=[mod_id],
            )
            mock_ext_cls.return_value.extract_single_page.return_value = _mk_page(mod_id, "UpdatedPage")
            mock_imp_inst = mock_imp_cls.return_value
            mock_imp_inst.migration_map = {}
            mock_imp_inst.pass1_errors = []
            mock_imp_inst.pass2_errors = []

            def _fake_import_tree(vroot, parent_id=None, overwrite=False):
                for sr in vroot.children:
                    mock_imp_inst.migration_map[sr.id] = {
                        "confluence_id": "conf-123",
                        "title": sr.title,
                        "node_type": sr.node_type,
                        "url": "https://example.atlassian.net/wiki/spaces/PROD/pages/conf-123",
                    }
                return mock_imp_inst.migration_map

            mock_imp_inst.import_tree.side_effect = _fake_import_tree
            mock_imp_inst.client = MagicMock()

            env_vars = {
                "NOTION_TOKEN": "tok",
                "CONFLUENCE_URL": "https://example.atlassian.net/wiki",
                "CONFLUENCE_USERNAME": "u",
                "CONFLUENCE_API_TOKEN": "t",
            }
            buf = io.StringIO()
            with patch.dict(os.environ, env_vars):
                with redirect_stdout(buf):
                    rc = project_cli.main([
                        "--base-dir", tmp, "run", "p_log", "g1", "--env", "prod", "--phase", "final", "--via-api", "--no-notion-mark", "--apply"
                    ])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("[Step 1/4]", out)
            self.assertIn("[Step 2/4] import_tree() 統一並列転送開始:", out)
            self.assertIn("[Step 2/4] 更新完了: [UpdatedPage]", out)
            log_files = [fn for fn in os.listdir(paths["runs_dir"]) if fn.endswith("_final_via_api.log")]
            self.assertEqual(len(log_files), 1)
            with open(os.path.join(paths["runs_dir"], log_files[0]), "r", encoding="utf-8") as lf:
                log_txt = lf.read()
            self.assertIn("更新完了: [UpdatedPage]", log_txt)

    def test_extract_database_rows_for_delta_makes_zero_block_calls(self):
        from src.extractor import NotionExtractor

        ext = NotionExtractor("tok")
        ext.notion = MagicMock()
        ext.notion.databases.retrieve.return_value = {
            "id": _mk_uuid("d"),
            "title": [{"plain_text": "DeltaDB"}],
            "properties": {"Name": {"type": "title"}},
        }
        ext.notion.request.return_value = {
            "results": [
                {
                    "id": _mk_uuid(str(i)),
                    "properties": {"Name": {"type": "title", "title": [{"plain_text": f"Row{i}"}]}},
                }
                for i in range(1, 5)
            ],
            "has_more": False,
        }
        db_node = ext.extract_database_rows_for_delta(_mk_uuid("d"))
        self.assertEqual(len(db_node.children), 4)
        ext.notion.blocks.children.list.assert_not_called()

    @patch("src.delta_planner.requests.put")
    @patch("src.delta_planner.requests.get")
    def test_apply_database_row_level_delta_detects_silent_unreflected_add(self, mock_get, mock_put):
        from src.delta_planner import DatabaseRowDelta

        r1 = _mk_page(_mk_uuid("1"), "Row1", node_type="database_row")
        r2 = _mk_page(_mk_uuid("2"), "Row2", node_type="database_row")
        db_node = _mk_page(_mk_uuid("d"), "Tasks", node_type="database", children=[r1, r2])

        client = MagicMock()
        client._database_put_unsupported = False
        client._db_put_base_url = "https://example.atlassian.net/wiki"
        client._db_put_auth = ("u", "t")
        client.get_database_fields.return_value = [{"name": "Title", "type": "text"}]
        # PUT 前も後も 1 行のまま（Confluence 側で行追加が反映されなかったケース）
        client.get_database_entries.return_value = [{"values": {"c1": {"type": "text", "plain": "Row1"}}}]
        converter = MagicMock()
        converter.generate_database_csv.return_value = "<data>\nTitle\nRow1\nRow2\n</data>"
        mock_get.return_value = SimpleNamespace(ok=True, status_code=200, json=lambda: {"version": {"number": 1}})
        mock_put.return_value = SimpleNamespace(ok=True, status_code=200)

        rd = DatabaseRowDelta(db_id=_mk_uuid("d"), db_title="Tasks", added_row_ids=[_mk_uuid("2")])
        ok, info = apply_database_row_level_delta(client, converter, db_node, "db-1", rd)
        self.assertFalse(ok)
        self.assertIn("put_rows_not_reflected", info["reason"])
        # _詳細 フィールドが無いため add_hidden_link_col=False で呼ばれていること
        self.assertFalse(converter.generate_database_csv.call_args.kwargs["add_hidden_link_col"])

    def test_without_attachments_zip_matches_full_zip_snapshot(self):
        root_dir = os.path.dirname(os.path.dirname(__file__))
        full_zip = os.path.join(root_dir, "error_pattern_ExportBlock.zip")
        noatt_zip = os.path.join(root_dir, "error_pattern_ExportBlock_without_attachments.zip")
        if not (os.path.exists(full_zip) and os.path.exists(noatt_zip)):
            self.skipTest("Sample export ZIPs not present")
        from src.html_extractor import HtmlZipExtractor

        snap_full = build_tree_snapshot(HtmlZipExtractor(full_zip).extract_tree(), group_id="full")
        plan = compute_tree_delta(HtmlZipExtractor(noatt_zip).extract_tree(), snap_full)
        self.assertEqual(plan.summary_dict(), {
            "added": 0,
            "modified": 0,
            "unchanged": 13,
            "deleted": 0,
            "databases_with_row_changes": 0,
        })

    @patch("src.delta_planner.requests.get")
    def test_hydrate_missing_attachments_via_api_skips_unchanged(self, mock_get):
        blk_skip = {
            "id": _mk_uuid("b"),
            "type": "image",
            "image": {"type": "external", "external": {"url": "img.png"}, "caption": []},
            "_attachment_missing_in_zip": True,
            "_attachment_filename": "img.png",
        }
        blk_need = {
            "id": _mk_uuid("c"),
            "type": "image",
            "image": {"type": "external", "external": {"url": "new.png"}, "caption": []},
            "_attachment_missing_in_zip": True,
            "_attachment_filename": "new.png",
        }
        p_skip = _mk_page(_mk_uuid("1"), "Skip", blocks=[blk_skip])
        p_need = _mk_page(_mk_uuid("2"), "Need", blocks=[blk_need])
        root = _mk_page(_mk_uuid("0"), "Root", children=[p_skip, p_need])

        mock_get.side_effect = [
            SimpleNamespace(ok=True, status_code=200, json=lambda: {"type": "image", "image": {"type": "file", "file": {"url": "https://s3.example/new.png"}}}),
            SimpleNamespace(ok=True, status_code=200, content=b"PNGDATA"),
        ]
        stats = hydrate_missing_attachments_via_api(root, "tok", skip_notion_ids={_mk_uuid("0"), _mk_uuid("1")})
        self.assertEqual(stats, {"checked_blocks": 1, "hydrated": 1, "failed": 0})
        self.assertEqual(blk_need["_attachment_bytes"], b"PNGDATA")
        self.assertFalse(blk_need["_attachment_missing_in_zip"])
        self.assertTrue(blk_skip["_attachment_missing_in_zip"])

    @patch("src.delta_planner.requests.get")
    def test_hydrate_missing_attachments_clears_recorded_warnings_and_passes_verifier(self, mock_get):
        from src.extractor import get_node_missing_zip_attachments
        from src.verifier import MigrationVerifier

        blk = {
            "id": _mk_uuid("d"),
            "type": "image",
            "image": {"type": "external", "external": {"url": "Page/photo.png"}, "caption": []},
            "_attachment_missing_in_zip": True,
            "_attachment_filename": "photo.png",
            "_missing_attachment_src": "Page/photo.png",
            "_missing_attachment_warning": "ZIP未収録の添付ファイル・メディア 'photo.png' (image) を検出しました",
        }
        node = _mk_page(_mk_uuid("3"), "HydratedPage", blocks=[blk])
        node.missing_zip_attachments = [
            {"block_id": _mk_uuid("d"), "type": "image", "filename": "photo.png", "src": "Page/photo.png", "message": "warn"}
        ]
        mock_get.side_effect = [
            SimpleNamespace(ok=True, status_code=200, json=lambda: {"type": "image", "image": {"type": "file", "file": {"url": "https://s3.example/photo.png"}}}),
            SimpleNamespace(ok=True, status_code=200, content=b"PNGDATA"),
        ]
        stats = hydrate_missing_attachments_via_api(node, "tok")
        self.assertEqual(stats, {"checked_blocks": 1, "hydrated": 1, "failed": 0})
        self.assertEqual(node.missing_zip_attachments, [])
        self.assertEqual(get_node_missing_zip_attachments(node), [])
        blk["_attachment_uploaded"] = True

        client = MagicMock()
        client.get_page_by_id.return_value = {
            "id": "conf-1",
            "title": "HydratedPage",
            "ancestors": [{"id": "root-1"}],
            "body": {
                "storage": {"value": '<p><ac:image><ri:attachment ri:filename="photo.png" /></ac:image></p>'},
                "view": {"value": ""},
            },
        }
        client.get_page_attachments.return_value = [{"title": "photo.png"}]
        verifier = MigrationVerifier(confluence_client=client)
        res = verifier.verify_page_node(node, "conf-1", "root-1")
        self.assertEqual(res["status"], "PASS", res)
        self.assertEqual(res["warnings"], [])
        self.assertEqual(res["issues"], [])

    def test_api_enricher_skips_unchanged_nodes_and_returns_fast_when_all_skipped(self):
        from src.api_enricher import NotionApiEnricher

        db_skip = _mk_page(_mk_uuid("a"), "SkipDB", node_type="database")
        db_mod = _mk_page(_mk_uuid("b"), "ModifiedDB", node_type="database")
        root = _mk_page(_mk_uuid("0"), "Root", children=[db_skip, db_mod])

        enricher = NotionApiEnricher(token="tok", skip_row_query=True)
        enricher._fetch_workspace_users = MagicMock()
        enricher._enrich_database = MagicMock()
        enricher._enrich_node_external_synced_blocks = MagicMock()
        enricher._enrich_node_users = MagicMock()
        enricher._enrich_linked_database_views = MagicMock(return_value=[])

        # 1) Root と db_skip をスキップすると db_mod のみエンリッチされる
        enricher.enrich_tree(root, skip_notion_ids={_mk_uuid("0"), _mk_uuid("a")})
        enricher._fetch_workspace_users.assert_called_once()
        enriched_dbs = [c.args[0].id for c in enricher._enrich_database.call_args_list]
        self.assertEqual(enriched_dbs, [_mk_uuid("b")])
        enriched_user_nodes = [c.args[0].id for c in enricher._enrich_node_users.call_args_list]
        self.assertEqual(enriched_user_nodes, [_mk_uuid("b")])

        # 2) 全ノードスキップ時は API 呼び出し 0 回で即終了する
        enricher._fetch_workspace_users.reset_mock()
        enricher._enrich_database.reset_mock()
        enricher._enrich_node_users.reset_mock()
        summary = enricher.enrich_tree(root, skip_notion_ids={_mk_uuid("0"), _mk_uuid("a"), _mk_uuid("b")})
        enricher._fetch_workspace_users.assert_not_called()
        enricher._enrich_database.assert_not_called()
        enricher._enrich_node_users.assert_not_called()
        self.assertEqual(summary["databases_enriched"], 0)

    def test_recreate_database_for_delta_updates_parent_embed_ref(self):
        r1 = _mk_page(_mk_uuid("1"), "Row1", node_type="database_row")
        db_node = _mk_page(_mk_uuid("d"), "Tasks", node_type="database", children=[r1])
        client = MagicMock()
        client.web_url = "https://example.atlassian.net/wiki"
        client.get_database_by_id.return_value = {"id": "old-db-1", "parentId": "wrap-1", "title": "Tasks"}
        client.get_database_fields.return_value = [{"name": "Title", "type": "text"}]
        client.get_space_id.return_value = "sp-1"
        client.delete_database.return_value = True
        client.create_database.return_value = {"id": "new-db-2", "_links": {"webui": "/spaces/SP/database/new-db-2"}}
        client.get_page_by_id.return_value = {
            "id": "wrap-1",
            "title": "Tasks",
            "version": {"number": 3},
            "body": {"storage": {"value": "<p>embed old-db-1 here</p>"}},
        }
        converter = MagicMock()
        converter.generate_database_csv.return_value = "<data>\nTitle\nRow1\n</data>"

        ok, info = recreate_database_for_delta(client, converter, db_node, "old-db-1", "SP")
        self.assertTrue(ok)
        self.assertEqual(info["new_db_id"], "new-db-2")
        client.delete_database.assert_called_once_with("old-db-1")
        client.update_page.assert_called_once()
        self.assertIn("new-db-2", client.update_page.call_args.kwargs["body"])

    def test_html_extractor_parses_notion_border_bottom_underline(self):
        import zipfile
        from src.html_extractor import HtmlZipExtractor
        from src.converter import NotionToConfluenceConverter

        nid = _mk_uuid("u")
        with tempfile.TemporaryDirectory() as tmp:
            zp = os.path.join(tmp, "ul.zip")
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr(
                    f"UL {nid}.html",
                    '<html><head><title>UL</title></head><body><article>'
                    '<h1 class="page-title">UL</h1><div class="page-body">'
                    '<p><span style="border-bottom:0.05em solid">下線テスト</span></p>'
                    '</div></article></body></html>',
                )
            tree = HtmlZipExtractor(zp).extract_tree()
            xhtml = NotionToConfluenceConverter().blocks_to_storage_format(tree.blocks)
            self.assertIn("<u>下線テスト</u>", xhtml)

    def test_recreate_database_for_delta_respects_triage_mode(self):
        r1 = _mk_page(_mk_uuid("1"), "Row1", node_type="database_row")
        db_node = _mk_page(_mk_uuid("d"), "Tasks", node_type="database", children=[r1])
        client = MagicMock()
        client.web_url = "https://example.atlassian.net/wiki"
        client.get_database_by_id.return_value = {"id": "old-db-1", "parentId": "wrap-1", "title": "Tasks"}
        client.get_space_id.return_value = "sp-1"
        client.delete_database.return_value = True
        client.create_database.return_value = {"id": "new-db-2", "_links": {"webui": "/spaces/SP/database/new-db-2"}}
        client.get_page_by_id.return_value = {"id": "wrap-1", "title": "Tasks", "version": {"number": 1}, "body": {"storage": {"value": ""}}}
        converter = MagicMock()
        converter.generate_database_csv.return_value = "<data>\nTitle\nRow1\n</data>"

        ok, _ = recreate_database_for_delta(
            client, converter, db_node, "old-db-1", "SP", triage_mode="aggregated"
        )
        self.assertTrue(ok)
        self.assertTrue(converter.generate_database_csv.call_args.kwargs["use_text_title"])
        self.assertTrue(converter.generate_database_csv.call_args.kwargs["add_hidden_link_col"])

    def test_run_final_via_api_consolidates_and_skips_from_db_triage(self):
        import argparse
        import csv
        import logging
        import project as proj_cli
        from src.delta_planner import ApiDeltaResult
        from src.registry import load_registry_file, save_registry_file

        tgt_id = _mk_uuid("a")
        src_id = _mk_uuid("b")
        skip_id = _mk_uuid("c")

        with tempfile.TemporaryDirectory() as tmp:
            triage_csv = os.path.join(tmp, "db_triage.csv")
            with open(triage_csv, "w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["db_id", "db_title", "migration_mode", "consolidate_target"])
                w.writeheader()
                w.writerow({"db_id": tgt_id, "db_title": "TargetDB", "migration_mode": "aggregated", "consolidate_target": ""})
                w.writerow({"db_id": src_id, "db_title": "SourceDB", "migration_mode": "consolidate", "consolidate_target": tgt_id})
                w.writerow({"db_id": skip_id, "db_title": "SkipDB", "migration_mode": "skip", "consolidate_target": ""})

            reg_path = os.path.join(tmp, "registry.json")
            save_registry_file(
                reg_path,
                {
                    "version": 1,
                    "nodes": {
                        tgt_id: {"confluence_id": "conf-tgt-1", "title": "TargetDB", "node_type": "database", "url": "https://x/database/conf-tgt-1"},
                        src_id: {
                            "confluence_id": "conf-tgt-1",
                            "title": "SourceDB",
                            "node_type": "database",
                            "url": "https://x/database/conf-tgt-1",
                            "is_consolidated_alias": True,
                            "consolidated_from_id": src_id,
                        },
                        skip_id: {"confluence_id": "conf-skip-1", "title": "SkipDB", "node_type": "database", "url": "https://x/database/conf-skip-1"},
                    },
                },
            )
            paths = {
                "registry": reg_path,
                "checkpoint": os.path.join(tmp, "cp.json"),
                "db_triage": triage_csv,
                "runs_dir": os.path.join(tmp, "runs"),
            }
            api_delta = ApiDeltaResult(
                since_iso="2026-12-01T00:00:00.000Z",
                modified_db_row_ids_by_db={src_id: ["r-src-1"], skip_id: ["r-skip-1"]},
            )

            tgt_row = _mk_page(_mk_uuid("1"), "RowTarget", node_type="database_row")
            src_row = _mk_page(_mk_uuid("2"), "RowSource", node_type="database_row")
            tgt_db = _mk_page(tgt_id, "TargetDB", node_type="database", children=[tgt_row])
            src_db = _mk_page(src_id, "SourceDB", node_type="database", children=[src_row])

            mock_ext = MagicMock()
            mock_ext.extract_database_rows_for_delta.side_effect = (
                lambda uid: tgt_db if uid.replace("-", "") == tgt_id else src_db
            )
            mock_ext.extract_single_page.return_value = src_row
            mock_imp = MagicMock()
            mock_imp.migration_map = {}
            mock_imp.external_migration_map = {}
            mock_imp.converter = MagicMock()
            mock_imp._prepare_row_subpage_aggregation.return_value = ([], [])

            def _fake_csv_fallback(**kwargs):
                merged_titles = [c.title for c in kwargs["db_node"].children]
                self.assertEqual(kwargs["db_conf_id"], "conf-tgt-1")
                self.assertIn("RowTarget", merged_titles)
                self.assertIn("RowSource", merged_titles)
                self.assertEqual(kwargs.get("triage_mode"), "aggregated")
                self.assertEqual(set(kwargs["row_delta"].modified_row_ids), {"r-src-1"})
                return {
                    "csv_path": os.path.join(tmp, "delta.csv"),
                    "csv_rows": 1,
                    "csv_uploaded": True,
                    "notice_updated": True,
                }

            args = argparse.Namespace(
                group_id="g1",
                env="prod",
                apply=True,
                no_notion_mark=True,
                since="2026-12-01T00:00:00.000Z",
            )
            with patch.dict(os.environ, {
                "CONFLUENCE_URL": "https://x/wiki",
                "CONFLUENCE_USERNAME": "u",
                "CONFLUENCE_API_TOKEN": "t",
            }), \
                 patch("project.find_notion_api_updates_since", return_value=api_delta), \
                 patch("project.NotionExtractor", return_value=mock_ext), \
                 patch("src.importer.ConfluenceImporter", return_value=mock_imp), \
                 patch("project.update_group_fields"), \
                 patch("project.recreate_database_for_delta") as mock_rec, \
                 patch("project.apply_zip_db_delta_without_recreate", side_effect=_fake_csv_fallback) as mock_fb:
                res = proj_cli._run_final_via_api_inner(
                    args=args,
                    proj_dir=tmp,
                    cfg={},
                    group={"id": "g1"},
                    paths=paths,
                    notion_token="ntn",
                    since_iso="2026-12-01T00:00:00.000Z",
                    root_ids={tgt_id, src_id, skip_id},
                    prev_snapshot={"nodes": {}},
                    log_path=os.path.join(tmp, "run.log"),
                    run_log=logging.getLogger("test_consolidate"),
                )

            self.assertEqual(res, 0)
            mock_rec.assert_not_called()
            self.assertEqual(mock_fb.call_count, 1)
            reg_after = load_registry_file(reg_path)["nodes"]
            self.assertEqual(reg_after[tgt_id]["confluence_id"], "conf-tgt-1")
            self.assertEqual(reg_after[src_id]["confluence_id"], "conf-tgt-1")
            self.assertEqual(reg_after[skip_id]["confluence_id"], "conf-skip-1")

    def test_recreate_database_for_delta_relations_views_options_and_all_ref_pages(self):
        from src.converter import NotionToConfluenceConverter

        other_row_id = _mk_uuid("9")
        r1 = _mk_page(
            _mk_uuid("1"),
            "Row1",
            node_type="database_row",
            properties={
                "Status": {"type": "select", "value": "進行中"},
                "Ref": {"type": "relation", "relations": [{"id": other_row_id}]},
            },
        )
        db_node = _mk_page(
            _mk_uuid("d"),
            "Tasks",
            node_type="database",
            properties={
                "schema": {
                    "Name": {"type": "title"},
                    "Status": {"type": "select"},
                    "Ref": {"type": "relation"},
                }
            },
            children=[r1],
        )
        conv = NotionToConfluenceConverter()
        conv.external_migration_map = {other_row_id: {"title": "別DB参照レコード", "node_type": "database_row"}}

        client = MagicMock()
        client.web_url = "https://example.atlassian.net/wiki"
        client.last_views_error_status = None
        client.get_database_by_id.return_value = {"id": "old-db-1", "parentId": "wrap-1", "title": "Tasks"}
        client.get_database_fields.return_value = [{"name": "Name", "type": "text"}]
        client.get_database_views.side_effect = [
            [
                {"id": "ov-def", "name": "すべてのデータ", "type": "table"},
                {"id": "ov-board", "name": "カンバン", "type": "board"},
            ],
            [
                {"id": "nv-def", "name": "すべてのデータ", "type": "table"},
                {"id": "nv-board", "name": "カンバン", "type": "board"},
            ],
        ]
        client.get_space_id.return_value = "sp-1"
        client.delete_database.return_value = True
        client.create_database.return_value = {"id": "new-db-2", "_links": {"webui": "/spaces/SP/database/new-db-2"}}
        client.search_pages_containing_text.return_value = ["other-page-7"]
        client.get_page_by_id.side_effect = lambda pid, expand=None: {
            "wrap-1": {
                "id": "wrap-1",
                "title": "Wrap",
                "version": {"number": 2},
                "body": {"storage": {"value": "<p>https://x/database/old-db-1?savedViewId=ov-def</p>"}},
            },
            "other-page-7": {
                "id": "other-page-7",
                "title": "Other",
                "version": {"number": 5},
                "body": {"storage": {"value": "<p>https://x/database/old-db-1?savedViewId=ov-board</p>"}},
            },
        }[pid]

        ok, info = recreate_database_for_delta(client, conv, db_node, "old-db-1", "SP")
        self.assertTrue(ok)
        # 1. リレーション列に別DBレコードのタイトルが解決されていること
        created_csv = client.create_database.call_args.kwargs["csv_body"]
        self.assertIn("別DB参照レコード", created_csv)
        self.assertNotIn(other_row_id[:8], created_csv)
        # 2. カスタムビュー（カンバン）がCSVに含まれていること
        self.assertIn("カンバン", created_csv)
        # 3. 単一選択フィールドオプションが反映されていること
        client.update_database_field_options.assert_called_once_with(
            "new-db-2",
            single_select_fields=["Status"],
            multi_select_fields=[],
        )
        # 4. 親ページと別ページの両方で DB ID と savedViewId が新IDへ張り替えられていること
        self.assertEqual(info["updated_ref_pages"], ["wrap-1", "other-page-7"])
        bodies_by_pid = {c.kwargs["page_id"]: c.kwargs["body"] for c in client.update_page.call_args_list}
        self.assertIn("new-db-2?savedViewId=nv-def", bodies_by_pid["wrap-1"])
        self.assertIn("new-db-2?savedViewId=nv-board", bodies_by_pid["other-page-7"])
        self.assertEqual(info["views"], {"すべてのデータ": "nv-def", "カンバン": "nv-board"})

    def test_recreate_database_for_delta_shrinks_on_413(self):
        rows = [_mk_page(_mk_uuid(str(i)), f"Row{i}", node_type="database_row") for i in range(1, 5)]
        db_node = _mk_page(_mk_uuid("d"), "BigDB", node_type="database", children=rows)
        client = MagicMock()
        client.web_url = "https://example.atlassian.net/wiki"
        client.get_database_by_id.return_value = {"id": "old-db-1", "parentId": "wrap-1", "title": "BigDB"}
        client.get_database_fields.return_value = [{"name": "Title", "type": "text"}]
        client.get_space_id.return_value = "sp-1"
        client.delete_database.return_value = True
        client.create_database.side_effect = [
            {"id": "new-db-413", "_links": {"webui": "/spaces/SP/database/new-db-413"}},
            {"id": "new-db-ok", "_links": {"webui": "/spaces/SP/database/new-db-ok"}},
        ]
        client.search_pages_containing_text.return_value = []
        client.get_page_by_id.return_value = {"id": "wrap-1", "title": "W", "version": {"number": 1}, "body": {"storage": {"value": ""}}}

        views_calls = {"n": 0}
        def _views_side_effect(db_id, **kwargs):
            views_calls["n"] += 1
            if views_calls["n"] == 1:
                client.last_views_error_status = None
                return []
            if views_calls["n"] == 2:
                client.last_views_error_status = 413
                return []
            client.last_views_error_status = None
            return [{"id": "nv-1", "name": "すべてのデータ", "type": "table"}]

        client.get_database_views.side_effect = _views_side_effect
        converter = MagicMock()
        converter.generate_database_csv.return_value = "<fields>\nTitle,text,\n</fields>\n<data>\nTitle\nRow1\nRow2\nRow3\nRow4\n</data>"
        converter.get_select_field_configurations.return_value = ([], [])

        ok, info = recreate_database_for_delta(client, converter, db_node, "old-db-1", "SP")
        self.assertTrue(ok)
        self.assertTrue(info["shrunk_on_413"])
        self.assertEqual(info["new_db_id"], "new-db-ok")
        self.assertEqual(info["rows"], 2)
        self.assertEqual(info["overflow_rows"], 2)
        if info.get("overflow_csv_path") and os.path.exists(info["overflow_csv_path"]):
            os.remove(info["overflow_csv_path"])

    def test_recreate_database_for_delta_cross_space_within_project_spaces(self):
        r1 = _mk_page(_mk_uuid("1"), "Row1", node_type="database_row")
        db_node = _mk_page(_mk_uuid("d"), "Tasks", node_type="database", children=[r1])
        client = MagicMock()
        client.web_url = "https://example.atlassian.net/wiki"
        client.last_views_error_status = None
        client.get_database_by_id.return_value = {"id": "old-db-1", "parentId": "wrap-1", "title": "Tasks"}
        client.get_database_fields.return_value = [{"name": "Title", "type": "text"}]
        client.get_database_views.return_value = []
        client.get_space_id.return_value = "sp-1"
        client.delete_database.return_value = True
        client.create_database.return_value = {"id": "new-db-2", "_links": {"webui": "/spaces/SP1/database/new-db-2"}}
        client.search_pages_containing_text.return_value = ["cross-page-9"]
        client.get_page_by_id.side_effect = lambda pid, expand=None: {
            "wrap-1": {"id": "wrap-1", "title": "W", "space": {"key": "SP1"}, "version": {"number": 1}, "body": {"storage": {"value": ""}}},
            "cross-page-9": {
                "id": "cross-page-9",
                "title": "CrossPage",
                "space": {"key": "SP2"},
                "version": {"number": 4},
                "body": {"storage": {"value": "<p>embed old-db-1</p>"}},
            },
        }[pid]
        converter = MagicMock()
        converter.generate_database_csv.return_value = "<data>\nTitle\nRow1\n</data>"
        converter.get_select_field_configurations.return_value = ([], [])

        ok, info = recreate_database_for_delta(
            client,
            converter,
            db_node,
            "old-db-1",
            "SP1",
            project_space_keys=["SP1", "SP2"],
        )
        self.assertTrue(ok)
        client.search_pages_containing_text.assert_called_once_with("SP1", "old-db-1", space_keys=["SP1", "SP2"])
        self.assertEqual(info["updated_ref_pages"], ["wrap-1", "cross-page-9"][1:])
        client.update_page.assert_called_once_with(
            page_id="cross-page-9",
            space_key="SP2",
            title="CrossPage",
            body="<p>embed new-db-2</p>",
            current_version=4,
        )

    def test_sync_db_row_bodies_for_delta_aggregated_and_individual(self):
        from src.converter import NotionToConfluenceConverter, make_aggregated_row_anchor_id
        from src.delta_planner import sync_db_row_bodies_for_delta

        conv = NotionToConfluenceConverter(metadata_template="")
        db_id = _mk_uuid("d")
        row_existing_id = _mk_uuid("1")
        row_new_id = _mk_uuid("2")
        db_node = _mk_page(db_id, "Tasks", node_type="database")

        # 既存集約詳細ページHTMLを生成
        r_old = _mk_page(
            row_existing_id,
            "Task 1",
            node_type="database_row",
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "OLD BODY", "text": {"content": "OLD BODY"}}]}}],
        )
        initial_agg_html = conv.generate_aggregated_database_details_html(
            db_node, "https://x/spaces/SP/database/conf-db", [(r_old, None)]
        )

        # 更新後の Task 1 + 新規追加 Task 2
        r_updated = _mk_page(
            row_existing_id,
            "Task 1",
            node_type="database_row",
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "NEW BODY", "text": {"content": "NEW BODY"}}]}}],
        )
        r_added = _mk_page(
            row_new_id,
            "Task 2",
            node_type="database_row",
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "ADDED BODY", "text": {"content": "ADDED BODY"}}]}}],
        )
        ext = MagicMock()
        ext.extract_single_page.side_effect = lambda uid: r_updated if uid.replace("-", "") == row_existing_id else r_added

        imp = MagicMock()
        imp.client = MagicMock()
        imp.client.web_url = "https://x"
        imp.client.get_page_by_id.return_value = {
            "id": "agg-1",
            "title": "Tasks - 詳細ページ一覧",
            "space": {"key": "SP"},
            "version": {"number": 2},
            "body": {"storage": {"value": initial_agg_html}},
        }
        reg_nodes = {
            db_id: {"confluence_id": "conf-db", "aggregated_detail_page_id": "agg-1", "wrapper_page_id": "wrap-1"}
        }
        st = sync_db_row_bodies_for_delta(
            extractor=ext,
            importer=imp,
            converter=conv,
            db_id=db_id,
            db_node=db_node,
            changed_row_ids=[row_existing_id, row_new_id],
            reg_nodes=reg_nodes,
            space_key="SP",
            db_conf_id="conf-db",
            db_url="https://x/spaces/SP/database/conf-db",
            triage_mode="aggregated",
        )
        self.assertEqual(
            st,
            {
                "individual_synced": 0,
                "agg_replaced": 1,
                "agg_appended": 1,
                "agg_created": False,
                "subpages_created": 0,
                "subpages_updated": 0,
                "nested_registered": 0,
            },
        )
        updated_body = imp.client.update_page.call_args.kwargs["body"]
        self.assertNotIn("OLD BODY", updated_body)
        self.assertIn("NEW BODY", updated_body)
        self.assertIn("ADDED BODY", updated_body)
        self.assertIn(make_aggregated_row_anchor_id(row_new_id, "Task 2"), updated_body)

        # individual モード: 変更行のみ _import_node_recursive で更新/作成され reg_nodes に登録されること
        imp._import_node_recursive.return_value = "row-conf-55"
        imp.checkpoint = None
        reg_ind = {db_id: {"confluence_id": "conf-db", "wrapper_page_id": "wrap-1"}}
        st_ind = sync_db_row_bodies_for_delta(
            extractor=ext,
            importer=imp,
            converter=conv,
            db_id=db_id,
            db_node=db_node,
            changed_row_ids=[row_new_id],
            reg_nodes=reg_ind,
            space_key="SP",
            db_conf_id="conf-db",
            db_url="https://x/spaces/SP/database/conf-db",
            triage_mode="individual",
        )
        self.assertEqual(st_ind["individual_synced"], 1)
        self.assertEqual(reg_ind[row_new_id]["confluence_id"], "row-conf-55")

    def test_project_rollback_all_reverts_cross_group_resolved_references(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_rb_ref", base_dir=tmp, prod_space_key="SP1")
            add_group(proj_dir, group_id="g1", group_name="Group1")
            paths = get_env_paths(proj_dir, "prod", "g1")

            n_db = _mk_uuid("2")
            n_other = _mk_uuid("9")
            save_registry_file(
                paths["registry"],
                {
                    "version": 1,
                    "nodes": {
                        n_db: {"confluence_id": "200", "title": "ChildDB", "node_type": "database", "url": "https://x/spaces/SP1/database/200"},
                        n_other: {"confluence_id": "900", "title": "OtherPage", "node_type": "page", "url": "https://x/spaces/SP2/pages/900"},
                    },
                    "resolved_references": [
                        {
                            "id": "u-abc123",
                            "marker_id": "u-abc123",
                            "ref_type": "db_view",
                            "source_confluence_id": "900",
                            "source_notion_id": n_other,
                            "source_title": "OtherPage",
                            "target_notion_id": n_db,
                            "target_raw_title": "ChildDB",
                            "resolved_confluence_id": "200",
                            "resolved_url": "https://x/spaces/SP1/database/200",
                        }
                    ],
                    "unresolved_references": [],
                },
            )
            save_run_manifest(
                proj_dir,
                env="prod",
                group_id="g1",
                phase="pre",
                created_nodes=[
                    {"notion_id": n_db, "confluence_id": "200", "title": "ChildDB", "node_type": "database", "url": "https://x/spaces/SP1/database/200"},
                ],
            )
            conf_client = MagicMock()
            conf_client.delete_database.return_value = True
            conf_client.get_page_by_id.return_value = {
                "id": "900",
                "title": "OtherPage",
                "space": {"key": "SP2"},
                "version": {"number": 3},
                "body": {
                    "storage": {
                        "value": '<p><ac:structured-macro ac:name="native-embed:database"><ac:parameter ac:name="url">https://x/spaces/SP1/database/200</ac:parameter></ac:structured-macro></p>'
                    }
                },
            }

            res = rollback_group(proj_dir, env="prod", group_id="g1", phase="all", apply=True, confluence_client=conf_client)
            self.assertEqual(res["reverted_references"], 1)
            conf_client.update_page.assert_called_once()
            self.assertEqual(conf_client.update_page.call_args.kwargs["space_key"], "SP2")
            self.assertIn("unresolved-start:u-abc123", conf_client.update_page.call_args.kwargs["body"])
            reg_after = load_registry_file(paths["registry"])
            self.assertEqual(len(reg_after["resolved_references"]), 0)
            self.assertEqual(len(reg_after["unresolved_references"]), 1)

    def test_deleted_uuid_user_renders_as_deleted_user_label(self):
        import zipfile
        from src.converter import NotionToConfluenceConverter
        from src.html_extractor import HtmlZipExtractor
        from src.user_mapper import UserMappingManager

        deleted_uid = "11112222-3333-4444-5555-666677778888"
        db_id = _mk_uuid("d")
        row_id = _mk_uuid("1")
        with tempfile.TemporaryDirectory() as tmp:
            zp = os.path.join(tmp, "del_user.zip")
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr(f"Tasks {db_id}.html", '<html><head><title>Tasks</title></head><body><article><h1 class="page-title">Tasks</h1></article></body></html>')
                zf.writestr(f"Tasks {db_id}.csv", f"Name,Owner\nTask A,{deleted_uid}\n")
                zf.writestr(
                    f"Tasks {db_id}/Task A {row_id}.html",
                    '<html><head><title>Task A</title></head><body><article>'
                    '<h1 class="page-title">Task A</h1>'
                    '<table class="properties"><tbody>'
                    f'<tr class="property-row-people"><th>Owner</th><td><span class="user">@{deleted_uid}</span></td></tr>'
                    '</tbody></table>'
                    '<div class="page-body"><p>body</p></div>'
                    '</article></body></html>',
                )
            tree = HtmlZipExtractor(zp).extract_tree()
            db_node = tree.children[0] if tree.node_type != "database" else tree
            conv = NotionToConfluenceConverter(metadata_template="")
            csv_out = conv.generate_database_csv(db_node, {}, use_text_title=True)
            self.assertIn("削除済みユーザー", csv_out)
            self.assertNotIn(deleted_uid, csv_out)

            # user_mapper 未解決時も @削除済みユーザー になること
            um = UserMappingManager()
            conv_um = NotionToConfluenceConverter(user_mapper=um, metadata_template="")
            self.assertEqual(um.format_mention(user_id=deleted_uid, name=deleted_uid), "@削除済みユーザー")
            prop_html = conv_um.format_property_for_confluence({"type": "people", "users": [{"id": deleted_uid, "name": "Unknown User"}]})
            self.assertIn("@削除済みユーザー", prop_html)
            self.assertNotIn(deleted_uid, prop_html)

    def test_unique_id_property_and_external_page_and_row_child_agg_placement(self):
        from src.converter import NotionToConfluenceConverter
        from src.delta_planner import sync_db_row_bodies_for_delta
        from src.extractor import NotionExtractor, mark_unresolved_external_references

        # 1. unique_id (prefixあり/なし)
        ext = NotionExtractor("tok")
        parsed = ext._parse_row_properties({
            "TicketID": {"type": "unique_id", "unique_id": {"prefix": "TASK", "number": 42}},
            "SeqNo": {"type": "unique_id", "unique_id": {"prefix": None, "number": 99}},
        })
        self.assertEqual(parsed["TicketID"], {"type": "unique_id", "value": "TASK-42"})
        self.assertEqual(parsed["SeqNo"], {"type": "unique_id", "value": "99"})

        # 2. 未移行外部ページが extra_known_node_ids 外なら _is_unresolved_external_page になり <ac:link> にならないこと
        ext_page_id = _mk_uuid("e")
        known_page_id = _mk_uuid("f")
        p_node = _mk_page(
            _mk_uuid("1"),
            "DeltaPage",
            blocks=[
                {
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [
                            {
                                "type": "text",
                                "plain_text": "外部リンク",
                                "text": {"content": "外部リンク", "link": {"url": f"https://www.notion.so/{ext_page_id}"}},
                            }
                        ]
                    },
                }
            ],
        )
        mark_unresolved_external_references(p_node, extra_known_node_ids={known_page_id})
        conv = NotionToConfluenceConverter(metadata_template="")
        conv.emit_unresolved_markers = True
        xhtml = conv.blocks_to_storage_format(p_node.blocks)
        self.assertIn("移行対象外ページ", xhtml)
        self.assertNotIn("<ac:link", xhtml)

        # 3. 集約詳細ページの配置先が DB 配下 (parent_id=db_conf_id) になり、追加行の子ページも詳細ページへ取り込まれること
        db_id = _mk_uuid("d")
        row_id = _mk_uuid("2")
        sub_id = _mk_uuid("3")
        db_node = _mk_page(db_id, "Tasks", node_type="database")
        row_page = _mk_page(
            row_id,
            "NewRow",
            node_type="database_row",
            blocks=[{"id": sub_id, "type": "child_page", "child_page": {"title": "SubNote"}}],
        )
        sub_page = _mk_page(
            sub_id,
            "SubNote",
            node_type="page",
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "CHILD CONTENT", "text": {"content": "CHILD CONTENT"}}]}}],
        )
        mock_ext = MagicMock()
        mock_ext.extract_single_page.return_value = row_page
        mock_ext.extract_tree.return_value = sub_page

        mock_imp = MagicMock()
        mock_imp.client = MagicMock()
        mock_imp.client.web_url = "https://x"
        mock_imp.client.create_page.return_value = {"id": "agg-new-1", "_links": {"webui": "/spaces/SP/pages/agg-new-1"}}
        mock_imp._prepare_row_subpage_aggregation.side_effect = lambda r: (
            setattr(r, "_aggregated_subpages", r.children) or (r.children, [])
        )

        reg_nodes = {db_id: {"confluence_id": "conf-db-100", "wrapper_page_id": "wrap-1"}}
        st = sync_db_row_bodies_for_delta(
            extractor=mock_ext,
            importer=mock_imp,
            converter=conv,
            db_id=db_id,
            db_node=db_node,
            changed_row_ids=[row_id],
            reg_nodes=reg_nodes,
            space_key="SP",
            db_conf_id="conf-db-100",
            db_url="https://x/spaces/SP/database/conf-db-100",
            triage_mode="aggregated",
        )
        self.assertTrue(st["agg_created"])
        self.assertEqual(mock_imp.client.create_page.call_args.kwargs["parent_id"], "conf-db-100")
        self.assertIn("CHILD CONTENT", mock_imp.client.create_page.call_args.kwargs["body"])

    def test_project_rollback_all_treats_404_archived_as_already_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_rb_404", base_dir=tmp, prod_space_key="SP1")
            add_group(proj_dir, group_id="g1", group_name="Group1")
            paths = get_env_paths(proj_dir, "prod", "g1")
            n_p = _mk_uuid("1")
            save_registry_file(paths["registry"], {"version": 1, "nodes": {n_p: {"confluence_id": "101", "title": "P", "node_type": "page"}}})
            save_run_manifest(
                proj_dir,
                env="prod",
                group_id="g1",
                phase="pre",
                created_nodes=[{"notion_id": n_p, "confluence_id": "101", "title": "P", "node_type": "page"}],
            )
            conf_client = MagicMock()
            conf_client.last_delete_status = None
            def _del_404(_cid):
                conf_client.last_delete_status = 404
                return False
            conf_client.delete_page.side_effect = _del_404

            res = rollback_group(proj_dir, env="prod", group_id="g1", phase="all", apply=True, confluence_client=conf_client)
            self.assertEqual(res["confluence_deleted"], 1)
            self.assertEqual(res["confluence_failed"], [])

    def test_registry_persists_agg_metadata_and_delta_auto_resolves_legacy_agg_page(self):
        from src.converter import NotionToConfluenceConverter
        from src.delta_planner import sync_db_row_bodies_for_delta
        from src.registry import load_registry_file, save_registry_file

        db_id = _mk_uuid("d")
        row_id = _mk_uuid("1")
        with tempfile.TemporaryDirectory() as tmp:
            rp = os.path.join(tmp, "reg.json")
            save_registry_file(
                rp,
                {
                    "version": 1,
                    "nodes": {
                        db_id: {
                            "confluence_id": "db-10",
                            "title": "Tasks",
                            "node_type": "database",
                            "url": "https://x/spaces/SP/database/db-10",
                            "wrapper_page_id": "wrap-10",
                            "aggregated_detail_page_id": "agg-10",
                            "aggregated_detail_page_title": "Tasks - 詳細ページ一覧",
                            "aggregated_detail_page_url": "https://x/spaces/SP/pages/agg-10",
                        }
                    },
                },
            )
            loaded = load_registry_file(rp)
            self.assertEqual(loaded["nodes"][db_id]["aggregated_detail_page_id"], "agg-10")
            self.assertEqual(loaded["nodes"][db_id]["wrapper_page_id"], "wrap-10")

        # レガシー registry (aggregated_detail_page_id 欠落) かつ triage_mode=None でもタイトル検索で補完し DB 配下へ更新すること
        conv = NotionToConfluenceConverter(metadata_template="")
        db_node = _mk_page(db_id, "Tasks", node_type="database")
        row_page = _mk_page(
            row_id,
            "AddedRow",
            node_type="database_row",
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "NEW ROW BODY", "text": {"content": "NEW ROW BODY"}}]}}],
        )
        ext = MagicMock()
        ext.extract_single_page.return_value = row_page
        imp = MagicMock()
        imp.client = MagicMock()
        imp.client.web_url = "https://x"
        imp.client.get_page_by_title.return_value = {
            "id": "agg-legacy-1",
            "title": "Tasks - 詳細ページ一覧",
            "_links": {"webui": "/spaces/SP/pages/agg-legacy-1"},
        }
        imp.client.get_page_by_id.return_value = {
            "id": "agg-legacy-1",
            "title": "Tasks - 詳細ページ一覧",
            "space": {"key": "SP"},
            "version": {"number": 1},
            "body": {"storage": {"value": "<p>header</p><ul></ul><hr />"}},
        }
        imp._prepare_row_subpage_aggregation.return_value = ([], [])
        reg_nodes = {db_id: {"confluence_id": "db-55", "title": "Tasks", "node_type": "database"}}
        st = sync_db_row_bodies_for_delta(
            extractor=ext,
            importer=imp,
            converter=conv,
            db_id=db_id,
            db_node=db_node,
            changed_row_ids=[row_id],
            reg_nodes=reg_nodes,
            space_key="SP",
            db_conf_id="db-55",
            db_url="https://x/spaces/SP/database/db-55",
            triage_mode=None,
        )
        self.assertEqual(st["agg_appended"], 1)
        self.assertEqual(reg_nodes[db_id]["aggregated_detail_page_id"], "agg-legacy-1")
        self.assertEqual(imp.client.update_page.call_args.kwargs["parent_id"], "db-55")
        self.assertIn("NEW ROW BODY", imp.client.update_page.call_args.kwargs["body"])

    def test_recreate_database_for_delta_evacuates_and_reparents_all_direct_children(self):
        r1 = _mk_page(_mk_uuid("1"), "Row1", node_type="database_row")
        db_node = _mk_page(_mk_uuid("d"), "Tasks", node_type="database", children=[r1])
        client = MagicMock()
        client.web_url = "https://example.atlassian.net/wiki"
        client.last_views_error_status = None
        client.get_database_by_id.return_value = {"id": "old-db-1", "parentId": "wrap-1", "title": "Tasks"}
        client.get_database_fields.return_value = [{"name": "Title", "type": "text"}]
        client.get_database_views.return_value = []
        client.get_space_id.return_value = "sp-1"
        client.get_direct_child_pages.return_value = ["agg-1", "other-child-2"]
        client.delete_database.return_value = True
        client.create_database.return_value = {"id": "new-db-2", "_links": {"webui": "/spaces/SP/database/new-db-2"}}
        client.search_pages_containing_text.return_value = []
        client.get_page_by_id.side_effect = lambda pid, expand=None: {
            "wrap-1": {"id": "wrap-1", "title": "W", "space": {"key": "SP"}, "version": {"number": 1}, "body": {"storage": {"value": ""}}},
            "agg-1": {"id": "agg-1", "title": "Agg", "space": {"key": "SP"}, "version": {"number": 2}, "body": {"storage": {"value": "<p>agg</p>"}}},
            "other-child-2": {"id": "other-child-2", "title": "Other", "space": {"key": "SP"}, "version": {"number": 3}, "body": {"storage": {"value": "<p>other</p>"}}},
        }[pid]
        converter = MagicMock()
        converter.generate_database_csv.return_value = "<data>\nTitle\nRow1\n</data>"
        converter.get_select_field_configurations.return_value = ([], [])

        ok, _ = recreate_database_for_delta(client, converter, db_node, "old-db-1", "SP")
        self.assertTrue(ok)
        moves = [(c.kwargs["page_id"], c.kwargs.get("parent_id")) for c in client.update_page.call_args_list]
        self.assertIn(("agg-1", "wrap-1"), moves)
        self.assertIn(("other-child-2", "wrap-1"), moves)
        self.assertIn(("agg-1", "new-db-2"), moves)
        self.assertIn(("other-child-2", "new-db-2"), moves)

    def test_project_cli_triage_and_run_forward_enrich_override_args(self):
        import zipfile
        import project as proj_cli

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_enrich", base_dir=tmp, test_space_key="TESTSP", prod_space_key="PRODSP")
            zip_file = os.path.join(tmp, "exp.zip")
            with zipfile.ZipFile(zip_file, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            add_group(proj_dir, "g1", source_type="zip", pre_source_path=zip_file)

            ran_cmds = []

            def _fake_subproc(cmd, *args, **kwargs):
                ran_cmds.append(list(cmd))
                return type("Proc", (), {"returncode": 0})()

            with patch.object(proj_cli.subprocess, "run", side_effect=_fake_subproc):
                rc1 = proj_cli.main([
                    "--base-dir", tmp,
                    "triage", "p_enrich", "g1",
                    "--enrich-skip-row-query",
                    "--enrich-workers", "6",
                    "--enrich-rate-limit", "4.5",
                    "--no-step1-cache",
                ])
                self.assertEqual(rc1, 0)
                triage_cmd = ran_cmds[-1]
                self.assertIn("--db-triage", triage_cmd)
                self.assertIn("--enrich-skip-row-query", triage_cmd)
                self.assertIn("--enrich-workers", triage_cmd)
                self.assertEqual(triage_cmd[triage_cmd.index("--enrich-workers") + 1], "6")
                self.assertIn("--enrich-rate-limit", triage_cmd)
                self.assertEqual(triage_cmd[triage_cmd.index("--enrich-rate-limit") + 1], "4.5")
                self.assertIn("--no-step1-cache", triage_cmd)

                rc2 = proj_cli.main([
                    "--base-dir", tmp,
                    "run", "p_enrich", "g1", "--env", "test",
                    "--enrich-skip-row-query",
                    "--enrich-workers", "8",
                ])
                self.assertEqual(rc2, 0)
                run_cmd = ran_cmds[-1]
                self.assertIn("--dry-run", run_cmd)
                self.assertIn("--enrich-skip-row-query", run_cmd)
                self.assertIn("--enrich-workers", run_cmd)
                self.assertEqual(run_cmd[run_cmd.index("--enrich-workers") + 1], "8")

    def test_project_cli_redo_subtree_dry_run_and_apply(self):
        import glob
        import json
        import zipfile
        import project as proj_cli
        from src.extractor import PageNode
        from src.delta_planner import load_snapshot
        from src.project_manager import get_env_paths, list_group_manifests
        from src.registry import load_registry_file, save_registry_file

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project(
                "p_redo",
                base_dir=tmp,
                test_space_key="TESTSP",
                prod_space_key="PRODSP",
                prod_parent_id="9000",
            )
            zip_file = os.path.join(tmp, "exp.zip")
            with zipfile.ZipFile(zip_file, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            add_group(proj_dir, "g1", source_type="zip", pre_source_path=zip_file)

            top_id = _mk_uuid("1")
            sub_id = _mk_uuid("a")
            db_id = _mk_uuid("b")
            row_id = _mk_uuid("c")
            other_id = _mk_uuid("2")

            row_node = PageNode(id=row_id, title="Row 1", node_type="database_row")
            db_node = PageNode(id=db_id, title="Sub DB", node_type="database", children=[row_node])
            sub_node = PageNode(id=sub_id, title="Subtree A", node_type="page", children=[db_node])
            other_node = PageNode(id=other_id, title="Other Page", node_type="page")
            top_node = PageNode(id=top_id, title="Top Page", node_type="page", children=[sub_node, other_node])

            paths = get_env_paths(proj_dir, "prod", "g1")
            os.makedirs(os.path.dirname(paths["checkpoint"]), exist_ok=True)
            save_registry_file(
                paths["registry"],
                {
                    "nodes": {
                        top_id: {"notion_id": top_id, "title": "Top Page", "confluence_id": "1001", "space_key": "PRODSP", "node_type": "page"},
                        other_id: {"notion_id": other_id, "title": "Other Page", "confluence_id": "1002", "space_key": "PRODSP", "node_type": "page"},
                        sub_id: {"notion_id": sub_id, "title": "Subtree A", "confluence_id": "2001", "space_key": "PRODSP", "node_type": "page"},
                        db_id: {"notion_id": db_id, "title": "Sub DB", "confluence_id": "3001", "space_key": "PRODSP", "node_type": "database"},
                    },
                    "unresolved_references": [],
                    "resolved_references": [],
                },
            )
            batch_cp = os.path.join(os.path.dirname(paths["checkpoint"]), "g1_checkpoint_pre_batch001.json")
            with open(batch_cp, "w", encoding="utf-8") as cf:
                json.dump(
                    {
                        "space_key": "PRODSP",
                        "nodes": {
                            top_id: {"notion_id": top_id, "confluence_id": "1001", "title": "Top Page", "node_type": "page", "pass1_done": True},
                            sub_id: {"notion_id": sub_id, "confluence_id": "2001", "title": "Subtree A", "node_type": "page", "pass1_done": True},
                        },
                    },
                    cf,
                )

            ran_cmds = []

            def _fake_subproc_dry(cmd, *args, **kwargs):
                ran_cmds.append(list(cmd))
                return type("Proc", (), {"returncode": 0})()

            # 1) DRY-RUN: Confluence 削除も registry/snapshot 変更もせず migrate.py --dry-run を呼ぶ
            with patch.object(proj_cli, "_extract_group_tree", return_value=top_node), \
                 patch.object(proj_cli.subprocess, "run", side_effect=_fake_subproc_dry):
                rc_dry = proj_cli.main([
                    "--base-dir", tmp,
                    "redo-subtree", "p_redo", "g1",
                    "--env", "prod",
                    "--subtree-id", "Subtree A",
                    "--enrich-skip-row-query",
                ])
                self.assertEqual(rc_dry, 0)

            dry_cmd = ran_cmds[-1]
            self.assertIn("--dry-run", dry_cmd)
            self.assertIn("--subtree-id", dry_cmd)
            self.assertEqual(dry_cmd[dry_cmd.index("--subtree-id") + 1], sub_id)
            self.assertIn("--confluence-parent-id", dry_cmd)
            self.assertEqual(dry_cmd[dry_cmd.index("--confluence-parent-id") + 1], "1001")
            self.assertIn("--backward-resolve-scope", dry_cmd)
            self.assertEqual(dry_cmd[dry_cmd.index("--backward-resolve-scope") + 1], "current_run")
            self.assertIn("--enrich-skip-row-query", dry_cmd)
            cp_arg = dry_cmd[dry_cmd.index("--checkpoint") + 1]
            self.assertIn("g1_retry_", cp_arg)
            self.assertFalse(os.path.exists(paths["snapshot"]))
            reg_after_dry = load_registry_file(paths["registry"])
            self.assertIn(sub_id, reg_after_dry["nodes"])

            # 2) APPLY: nonscope client で削除 -> registry バックアップ/除去 -> batch CP掃除 -> migrate.py 実行 -> snapshot 同期 & manifest 保存
            mock_del_client = MagicMock()
            mock_del_client.delete_page.return_value = True
            mock_del_client.delete_database.return_value = True

            def _fake_subproc_apply(cmd, *args, **kwargs):
                ran_cmds.append(list(cmd))
                # migrate.py 実行によって新 Confluence ID が registry に書き込まれる挙動を模擬
                cur_reg = load_registry_file(paths["registry"], default_space_key="PRODSP")
                self.assertNotIn(sub_id, cur_reg["nodes"])
                self.assertNotIn(db_id, cur_reg["nodes"])
                self.assertIn(top_id, cur_reg["nodes"])
                cur_reg["nodes"][sub_id] = {
                    "notion_id": sub_id, "title": "Subtree A", "confluence_id": "2999", "space_key": "PRODSP", "node_type": "page"
                }
                cur_reg["nodes"][db_id] = {
                    "notion_id": db_id, "title": "Sub DB", "confluence_id": "3999", "space_key": "PRODSP", "node_type": "database"
                }
                save_registry_file(paths["registry"], cur_reg)
                return type("Proc", (), {"returncode": 0})()

            with patch.object(proj_cli, "_extract_group_tree", return_value=top_node), \
                 patch.dict("os.environ", {
                     "CONFLUENCE_URL": "https://example.atlassian.net/wiki",
                     "CONFLUENCE_USERNAME": "nonscope@example.com",
                     "CONFLUENCE_API_TOKEN": "nonscope-tok",
                     "CONFLUENCE_SCOPED_API_TOKEN": "scoped-tok-must-not-be-used-for-delete",
                 }), \
                 patch("src.importer.ConfluenceClient", return_value=mock_del_client) as mock_client_cls, \
                 patch.object(proj_cli, "_load_migration_result_mapping", return_value=({}, 1.2)), \
                 patch.object(proj_cli.subprocess, "run", side_effect=_fake_subproc_apply):
                rc_apply = proj_cli.main([
                    "--base-dir", tmp,
                    "redo-subtree", "p_redo", "g1",
                    "--env", "prod",
                    "--subtree-id", "Subtree A",
                    "--apply",
                ])
                self.assertEqual(rc_apply, 0)

            mock_client_cls.assert_called_once_with(
                "https://example.atlassian.net/wiki",
                "nonscope@example.com",
                "nonscope-tok",
                web_url="https://example.atlassian.net/wiki",
            )
            mock_del_client.delete_database.assert_called_once_with("3001")
            mock_del_client.delete_page.assert_called_once_with("2001")

            # registry.json のバックアップが作成されていること
            baks = glob.glob(f"{paths['registry']}.bak_*")
            self.assertEqual(len(baks), 1)
            # batch checkpoint からも旧 sub_id が除去されていること
            with open(batch_cp, "r", encoding="utf-8") as cf:
                cp_after = json.load(cf)
            self.assertNotIn(sub_id, cp_after["nodes"])
            self.assertIn(top_id, cp_after["nodes"])

            # migrate.py に --dry-run が付かず、親ID=1001 で呼ばれること
            apply_cmd = ran_cmds[-1]
            self.assertNotIn("--dry-run", apply_cmd)
            self.assertEqual(apply_cmd[apply_cmd.index("--confluence-parent-id") + 1], "1001")

            # pre_snapshot.json にグループ全体の既存ノード + 再移行ノード(新ID)が同期されていること
            snap = load_snapshot(paths["snapshot"])
            self.assertIsNotNone(snap)
            self.assertEqual(snap["nodes"][top_id]["confluence_id"], "1001")
            self.assertEqual(snap["nodes"][other_id]["confluence_id"], "1002")
            self.assertEqual(snap["nodes"][sub_id]["confluence_id"], "2999")
            self.assertEqual(snap["nodes"][db_id]["confluence_id"], "3999")

            # run_manifest が保存されていること
            manifests = list_group_manifests(proj_dir, "prod", "g1", phase="pre")
            self.assertEqual(len(manifests), 1)
            created_cids = {c["confluence_id"] for c in manifests[0]["created_nodes"]}
            self.assertEqual(created_cids, {"2999", "3999"})

    def test_project_cli_redo_subtree_top_root_skip_rollback_and_no_snapshot_sync(self):
        import glob
        import zipfile
        import project as proj_cli
        from src.extractor import PageNode
        from src.project_manager import get_env_paths

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project(
                "p_redo2",
                base_dir=tmp,
                test_space_key="TESTSP",
                prod_space_key="PRODSP",
                prod_parent_id="9000",
            )
            zip_file = os.path.join(tmp, "exp.zip")
            with zipfile.ZipFile(zip_file, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            add_group(proj_dir, "g1", source_type="zip", pre_source_path=zip_file)

            top_id = _mk_uuid("1")
            top_node = PageNode(id=top_id, title="Top Page", node_type="page")
            paths = get_env_paths(proj_dir, "prod", "g1")
            ran_cmds = []

            def _fake_subproc(cmd, *args, **kwargs):
                ran_cmds.append(list(cmd))
                return type("Proc", (), {"returncode": 0})()

            with patch.object(proj_cli, "_extract_group_tree", return_value=top_node), \
                 patch.object(proj_cli, "_load_migration_result_mapping", return_value=({}, 0.5)), \
                 patch.object(proj_cli.subprocess, "run", side_effect=_fake_subproc):
                rc = proj_cli.main([
                    "--base-dir", tmp,
                    "redo-subtree", "p_redo2", "g1",
                    "--env", "prod",
                    "--subtree-id", top_id,
                    "--skip-rollback",
                    "--no-snapshot-sync",
                    "--apply",
                ])
                self.assertEqual(rc, 0)

            cmd = ran_cmds[-1]
            # グループトップルートの場合はグループの confluence_parent_id (9000) が維持される
            self.assertIn("--confluence-parent-id", cmd)
            self.assertEqual(cmd[cmd.index("--confluence-parent-id") + 1], "9000")
            self.assertEqual(glob.glob(f"{paths['registry']}.bak_*"), [])
            self.assertFalse(os.path.exists(paths["snapshot"]))

    def test_db_csv_notice_replaces_and_removes_old_panels_and_attachments(self):
        from src.importer import ConfluenceImporter

        with tempfile.TemporaryDirectory() as tmp:
            cp = MagicMock()
            cancel_mgr = MagicMock()
            telemetry = MagicMock()
            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SP",
                checkpoint=cp,
                cancel_manager=cancel_mgr,
                telemetry=telemetry,
                registry_path=os.path.join(tmp, "reg.json"),
            )
            imp.client = MagicMock()

            old_notice = (
                '<ac:structured-macro ac:name="info"><ac:rich-text-body>'
                '<p><strong>データベース「BigDB」は API 作成上限（500件 / 7500セル）を超えるため（全600件）、先頭 500 件で作成しました。</strong></p>'
                '<p>Web UI から残り 100 件: <ac:link><ri:attachment ri:filename="BigDB_webui_import_remaining_100rows.csv" />'
                '<ac:plain-text-link-body><![CDATA[BigDB_webui_import_remaining_100rows.csv]]></ac:plain-text-link-body></ac:link></p>'
                '</ac:rich-text-body></ac:structured-macro>'
            )
            other_info = '<ac:structured-macro ac:name="info"><ac:rich-text-body><p>一般のお知らせ</p></ac:rich-text-body></ac:structured-macro>'
            page_state = {"body": old_notice + other_info + "<p>本文</p>", "version": 2}

            def _get_page(pid, expand=""):
                return {
                    "id": pid,
                    "title": "ParentPage",
                    "space": {"key": "SP"},
                    "version": {"number": page_state["version"]},
                    "body": {"storage": {"value": page_state["body"]}},
                }

            def _upd_page(**kwargs):
                page_state["body"] = kwargs["body"]
                page_state["version"] += 1
                return {"id": kwargs["page_id"], "version": {"number": page_state["version"]}}

            imp.client.get_page_by_id.side_effect = _get_page
            imp.client.update_page.side_effect = _upd_page

            # 1) 古い100件案内が新しい120件案内に置き換わり、無関係なinfoマクロは保持される
            imp._pending_db_csv_notices["p-parent"] = [{
                "db_title": "BigDB",
                "db_titles": ["BigDB"],
                "filename": "BigDB_webui_import_remaining_120rows.csv",
                "rows": 620,
                "created_rows": 500,
                "remaining_rows": 120,
                "max_cells": 7500,
            }]
            imp._flush_pending_db_csv_notices()
            self.assertNotIn("BigDB_webui_import_remaining_100rows.csv", page_state["body"])
            self.assertIn("BigDB_webui_import_remaining_120rows.csv", page_state["body"])
            self.assertIn("一般のお知らせ", page_state["body"])

            # 2) 上限未満になった再作成時は案内パネル自体が削除される
            imp._pending_db_csv_notice_removals["p-parent"] = [{"db_title": "BigDB", "db_titles": ["BigDB"]}]
            imp._flush_pending_db_csv_notices()
            self.assertNotIn("BigDB_webui_import_remaining_120rows.csv", page_state["body"])
            self.assertIn("一般のお知らせ", page_state["body"])

            # 3) 古い残余行CSV添付ファイル削除（keep_filename と無関係添付は保持）
            imp.client.get_page_attachments.return_value = [
                {"id": "att-old", "title": "BigDB_webui_import_remaining_100rows.csv"},
                {"id": "att-delta", "title": "BigDB_delta_remaining_80rows.csv"},
                {"id": "att-keep", "title": "BigDB_webui_import_remaining_120rows.csv"},
                {"id": "att-other", "title": "manual.csv"},
            ]
            imp.client.delete_attachment.return_value = True
            deleted = imp._cleanup_old_db_overflow_csv_attachments(
                "p-parent", ["BigDB"], keep_filename="BigDB_webui_import_remaining_120rows.csv"
            )
            self.assertEqual(deleted, 2)
            del_ids = [c.args[0] for c in imp.client.delete_attachment.call_args_list]
            self.assertEqual(del_ids, ["att-old", "att-delta"])

    def test_recreated_db_links_refreshed_via_tree_scan_and_boundary_safe(self):
        from src.importer import ConfluenceImporter
        from src.registry import normalize_notion_id

        db_id = _mk_uuid("d")
        page_id = _mk_uuid("a")
        db_node = _mk_page(db_id, "Tasks", node_type="database")
        ref_page = _mk_page(page_id, "RefPage", node_type="page")
        ref_page.blocks = [{
            "type": "paragraph",
            "paragraph": {
                "rich_text": [{"type": "text", "text": {"content": "DB", "link": {"url": f"https://www.notion.so/{db_id.replace('-', '')}"}}}]
            },
        }]
        root = _mk_page(_mk_uuid("0"), "Root", node_type="page", children=[ref_page, db_node])

        with tempfile.TemporaryDirectory() as tmp:
            reg_path = os.path.join(tmp, "reg.json")
            save_registry_file(reg_path, {
                "version": 1,
                "nodes": {
                    page_id: {
                        "confluence_id": "2001",
                        "title": "RefPage",
                        "node_type": "page",
                        "space_key": "SP",
                        "url": "https://example.atlassian.net/wiki/spaces/SP/pages/2001",
                    },
                },
            })
            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SP",
                checkpoint=MagicMock(),
                cancel_manager=MagicMock(),
                telemetry=MagicMock(),
                registry_path=reg_path,
                skip_notion_ids={page_id},
            )
            imp.client = MagicMock()
            imp.client.search_pages_containing_text.return_value = []  # CQL が URL 内 ID を取りこぼす状況
            imp._recreated_db_id_map["1234"] = ("9999", "https://example.atlassian.net/wiki/spaces/SP/database/9999")
            imp._recreated_db_notion_ids.add(normalize_notion_id(db_id))

            imp.client.get_page_by_id.return_value = {
                "id": "2001",
                "title": "RefPage",
                "space": {"key": "SP"},
                "version": {"number": 5},
                "body": {
                    "storage": {
                        "value": (
                            '<p><a href="https://example.atlassian.net/wiki/spaces/SP/database/1234">Tasks</a></p>'
                            '<p><a href="https://example.atlassian.net/wiki/spaces/SP/database/123456">OtherDB</a></p>'
                        )
                    }
                },
            }
            imp.client.update_page.return_value = {"id": "2001", "version": {"number": 6}}

            updated = imp._refresh_recreated_db_references_on_skipped_pages(updated_in_pass2_cids=set(), root_node=root)
            self.assertEqual(updated, 1)
            new_body = imp.client.update_page.call_args.kwargs["body"]
            self.assertIn("/database/9999", new_body)
            self.assertIn("/database/123456", new_body)
            self.assertNotIn("/database/1234\"", new_body)

    def test_refresh_recreated_db_references_batches_page_fetch_avoids_chaining_and_reports_progress(self):
        """複数旧IDがあっても候補ページごとの get_page_by_id/update_page は各1回のみで、連鎖置換せず進捗を通知すること"""
        from src.importer import ConfluenceImporter

        with tempfile.TemporaryDirectory() as tmp:
            reg_path = os.path.join(tmp, "reg.json")
            save_registry_file(reg_path, {"version": 1, "nodes": {}})
            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SP",
                checkpoint=MagicMock(),
                cancel_manager=MagicMock(),
                telemetry=MagicMock(),
                registry_path=reg_path,
            )
            imp.client = MagicMock()
            imp.client.search_pages_containing_text.side_effect = lambda _sp, txt, space_keys=None: ["2001"]
            imp._recreated_db_id_map = {
                "1234": ("5678", "https://example.atlassian.net/wiki/spaces/SP/pages/5678"),
                "5678": ("9999", "https://example.atlassian.net/wiki/spaces/SP/database/9999"),
            }
            imp.client.get_page_by_id.return_value = {
                "id": "2001",
                "title": "RefPage",
                "space": {"key": "SP"},
                "version": {"number": 3},
                "body": {
                    "storage": {
                        "value": (
                            '<p><a href="https://example.atlassian.net/wiki/spaces/SP/database/1234">A</a> '
                            '<a href="https://example.atlassian.net/wiki/spaces/SP/pages/5678">B</a> '
                            '<a href="https://example.atlassian.net/wiki/spaces/SP/database/12345">Keep</a></p>'
                        )
                    }
                },
            }
            imp.client.update_page.return_value = {"id": "2001", "version": {"number": 4}}
            logs = []
            updated = imp._refresh_recreated_db_references_on_skipped_pages(
                updated_in_pass2_cids=set(),
                root_node=None,
                progress_callback=logs.append,
            )
            self.assertEqual(updated, 1)
            self.assertEqual(imp.client.get_page_by_id.call_count, 1)
            self.assertEqual(imp.client.update_page.call_count, 1)
            new_body = imp.client.update_page.call_args.kwargs["body"]
            # 1234 -> /pages/5678（9999へ連鎖しないこと）、5678 -> /database/9999、12345 は不変
            self.assertIn("/pages/5678", new_body)
            self.assertIn("/database/9999", new_body)
            self.assertIn("/database/12345", new_body)
            self.assertTrue(any("開始" in m for m in logs))
            self.assertTrue(any("CQL検索進捗" in m for m in logs))
            self.assertTrue(any("ページ確認進捗" in m for m in logs))

    def test_cleanup_obsolete_aggregated_detail_pages_deletes_children_and_evacuates_protected(self):
        from src.importer import ConfluenceImporter

        db_id = _mk_uuid("d")
        row_old_id = _mk_uuid("1")
        nested_skip_id = _mk_uuid("2")
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = os.path.join(tmp, "reg.json")
            save_registry_file(reg_path, {
                "version": 1,
                "nodes": {
                    db_id: {
                        "confluence_id": "db-old-1",
                        "title": "Tasks",
                        "node_type": "database",
                        "space_key": "SP",
                        "aggregated_detail_page_id": "agg-old-1",
                        "aggregated_detail_pages": [
                            {"node_id": f"{db_id}__details__1", "confluence_id": "agg-old-1", "row_ids": [row_old_id]},
                            {"node_id": f"{db_id}__details__2", "confluence_id": "agg-old-2", "row_ids": []},
                        ],
                    },
                    f"{db_id}__details__1": {"confluence_id": "agg-old-1", "title": "Tasks - 詳細ページ一覧 (1/2)", "node_type": "page", "space_key": "SP"},
                    f"{db_id}__details__2": {"confluence_id": "agg-old-2", "title": "Tasks - 詳細ページ一覧 (2/2)", "node_type": "page", "space_key": "SP"},
                    f"{row_old_id}__subpages": {"confluence_id": "sub-old-1", "title": "Row1 - 子ページ集約", "node_type": "page", "space_key": "SP"},
                    nested_skip_id: {"confluence_id": "nested-keep-1", "title": "KeepNested", "node_type": "page", "space_key": "SP"},
                },
            })
            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SP",
                checkpoint=MagicMock(),
                cancel_manager=MagicMock(),
                telemetry=MagicMock(),
                registry_path=reg_path,
                skip_notion_ids={nested_skip_id},
            )
            imp.client = MagicMock()
            imp.client.get_direct_child_pages.side_effect = lambda pid: {
                "agg-old-1": ["sub-old-1", "nested-keep-1"],
                "sub-old-1": ["orphan-grandchild-1"],
                "agg-old-2": [],
                "orphan-grandchild-1": [],
            }.get(str(pid), [])
            imp.client.get_page_by_id.return_value = {
                "id": "nested-keep-1",
                "title": "KeepNested",
                "space": {"key": "SP"},
                "version": {"number": 2},
                "body": {"storage": {"value": "<p>keep</p>"}},
            }
            imp.client.delete_page.return_value = True

            ext_db = imp._lookup_external_entry([db_id], allowed_types=("database",))
            old_agg, old_sub = imp._collect_old_aggregated_entries_for_db(db_id, ext_db)
            deleted = imp._cleanup_obsolete_aggregated_detail_pages(
                old_agg_entries=old_agg,
                old_sub_agg_entries=old_sub,
                new_agg_ids={"agg-new-1"},
                current_db_id="db-new-2",
                wrapper_page_id=None,
                parent_id="parent-1",
                safe_reparent_id="agg-new-1",
            )
            self.assertEqual(deleted, 4)
            del_ids = [c.args[0] for c in imp.client.delete_page.call_args_list]
            # 子が先に削除され、その後親の旧集約詳細ページが削除される
            self.assertLess(del_ids.index("orphan-grandchild-1"), del_ids.index("sub-old-1"))
            self.assertEqual(set(del_ids), {"orphan-grandchild-1", "sub-old-1", "agg-old-1", "agg-old-2"})
            # スキップ済み（変更なし）ネスト子ページは削除せず新詳細ページへ退避される
            self.assertNotIn("nested-keep-1", del_ids)
            imp.client.update_page.assert_called_once()
            self.assertEqual(imp.client.update_page.call_args.kwargs["page_id"], "nested-keep-1")
            self.assertEqual(imp.client.update_page.call_args.kwargs["parent_id"], "agg-new-1")
            # レジストリの古い削除済みエントリが除去されている
            self.assertNotIn(f"{db_id}__details__1", imp._registry_data["nodes"])
            self.assertNotIn(f"{db_id}__details__2", imp._registry_data["nodes"])
            self.assertNotIn(f"{row_old_id}__subpages", imp._registry_data["nodes"])

    def test_recreate_database_for_delta_uploads_overflow_csv_with_file_bytes_kwarg(self):
        from src.converter import NotionToConfluenceConverter
        from src.importer import ConfluenceClient

        rows = [_mk_page(_mk_uuid(f"{i:02x}"), f"R{i}", node_type="database_row") for i in range(1, 4)]
        db_node = _mk_page(_mk_uuid("d"), "HugeDB", node_type="database", children=rows)
        db_node.properties = {"schema": {"Name": {"type": "title"}}}

        converter = NotionToConfluenceConverter()
        client = MagicMock(spec=ConfluenceClient)
        client.base_url = "https://example.atlassian.net/wiki"
        client.web_url = "https://example.atlassian.net/wiki"
        client.get_space_id.return_value = "sp-1"
        client.get_database_by_id.return_value = None
        client.get_database_fields.return_value = []
        client.get_database_views.return_value = []
        client.get_direct_child_pages.return_value = []
        client.search_pages_containing_text.return_value = []
        client.delete_database.return_value = True
        client.create_database.return_value = {"id": "new-db-2", "_links": {"webui": "/spaces/SP/database/new-db-2"}}
        client.get_page_by_id.return_value = None
        client.upload_attachment.return_value = {"id": "att-new"}
        client.get_page_attachments.return_value = [
            {"id": "att-old", "title": "HugeDB_webui_import_remaining_1rows.csv"},
            {"id": "att-new", "title": "HugeDB_delta_remaining_2rows.csv"},
        ]
        client.delete_attachment.return_value = True

        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                with patch("src.importer.MAX_CONFLUENCE_DB_CREATE_ROWS", 1):
                    ok, info = recreate_database_for_delta(
                        client, converter, db_node, "old-db-1", "SP", parent_id="parent-1"
                    )
            finally:
                os.chdir(cwd)

        self.assertTrue(ok)
        self.assertEqual(info["overflow_rows"], 2)
        client.upload_attachment.assert_called_once()
        up_kw = client.upload_attachment.call_args.kwargs
        self.assertIn("file_bytes", up_kw)
        self.assertNotIn("data", up_kw)
        self.assertEqual(up_kw["filename"], "HugeDB_delta_remaining_2rows.csv")
        client.delete_attachment.assert_called_once_with("att-old")

    def test_cleanup_obsolete_detail_page_protects_wrapper_and_moves_child_dbs_to_target_chunk(self):
        from src.importer import ConfluenceImporter

        db_id = _mk_uuid("d")
        child_db_id = _mk_uuid("c")
        child_page_id = _mk_uuid("e")
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = os.path.join(tmp, "reg.json")
            save_registry_file(reg_path, {
                "version": 1,
                "nodes": {
                    db_id: {
                        "confluence_id": "db-old-1",
                        "title": "Tasks",
                        "node_type": "database",
                        "space_key": "SP",
                        "aggregated_detail_page_id": "agg-old-1",
                    },
                    f"{db_id}__details__1": {"confluence_id": "agg-old-1", "title": "Tasks - 詳細 (1/2)", "node_type": "page", "space_key": "SP"},
                    f"{db_id}__details__2": {"confluence_id": "agg-old-2", "title": "Tasks - 詳細 (2/2)", "node_type": "page", "space_key": "SP"},
                    child_db_id: {
                        "confluence_id": "child-db-conf-1",
                        "wrapper_page_id": "child-db-wrap-1",
                        "title": "ChildDB",
                        "node_type": "database",
                        "space_key": "SP",
                    },
                    child_page_id: {
                        "confluence_id": "child-page-2",
                        "title": "Row2Child",
                        "node_type": "page",
                        "space_key": "SP",
                    },
                },
            })
            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SP",
                checkpoint=MagicMock(),
                cancel_manager=MagicMock(),
                telemetry=MagicMock(),
                registry_path=reg_path,
                skip_notion_ids={child_db_id, child_page_id},
            )
            imp.client = MagicMock()
            imp.client.get_direct_child_pages.side_effect = lambda pid: {
                "agg-old-1": ["child-db-wrap-1"],
                "agg-old-2": ["child-page-2"],
            }.get(str(pid), [])
            imp.client.get_direct_child_databases.side_effect = lambda pid: {
                "agg-old-1": ["unwrapped-db-1"],
                "agg-old-2": [],
            }.get(str(pid), [])
            imp.client.get_page_by_id.side_effect = lambda pid, expand="": {
                "id": str(pid),
                "title": f"Title-{pid}",
                "space": {"key": "SP"},
                "version": {"number": 1},
                "body": {"storage": {"value": "<p>x</p>"}},
            }
            imp.client.move_page_position.return_value = True
            imp.client.delete_page.return_value = True

            ext_db = imp._lookup_external_entry([db_id], allowed_types=("database",))
            old_agg, old_sub = imp._collect_old_aggregated_entries_for_db(db_id, ext_db)
            deleted = imp._cleanup_obsolete_aggregated_detail_pages(
                old_agg_entries=old_agg,
                old_sub_agg_entries=old_sub,
                new_agg_ids={"agg-new-1", "agg-new-2"},
                current_db_id="db-new-2",
                wrapper_page_id=None,
                parent_id="parent-1",
                safe_reparent_id="agg-new-1",
                child_target_parent_map={
                    "child-db-wrap-1": "agg-new-2",
                    "child-page-2": "agg-new-2",
                    "unwrapped-db-1": "agg-new-2",
                },
            )
            self.assertEqual(deleted, 2)
            moved_pages = {c.kwargs["page_id"]: c.kwargs["parent_id"] for c in imp.client.update_page.call_args_list}
            self.assertEqual(moved_pages, {"child-db-wrap-1": "agg-new-2", "child-page-2": "agg-new-2"})
            imp.client.move_page_position.assert_called_once_with("unwrapped-db-1", "append", "agg-new-2")
            del_ids = {c.args[0] for c in imp.client.delete_page.call_args_list}
            self.assertEqual(del_ids, {"agg-old-1", "agg-old-2"})

            # ラッパーなし子DBの移動に失敗した場合、親の旧詳細ページを削除せず保護する
            imp.client.reset_mock()
            imp.client.move_page_position.return_value = False
            imp.client.get_direct_child_pages.side_effect = None
            imp.client.get_direct_child_pages.return_value = []
            imp.client.get_direct_child_databases.side_effect = None
            imp.client.get_direct_child_databases.return_value = ["unwrapped-db-stuck"]
            deleted_blocked = imp._cleanup_obsolete_aggregated_detail_pages(
                old_agg_entries=[(f"{db_id}__details__1", "agg-old-stuck")],
                old_sub_agg_entries=[],
                new_agg_ids={"agg-new-1"},
                current_db_id="db-new-2",
                parent_id="parent-1",
                safe_reparent_id="agg-new-1",
            )
            self.assertEqual(deleted_blocked, 0)
            imp.client.delete_page.assert_not_called()

    def test_apply_zip_db_delta_without_recreate_csv_notice_detail_and_subpage_agg(self):
        from src.delta_planner import DeltaPlan, DatabaseRowDelta, apply_zip_db_delta_without_recreate
        from src.importer import ConfluenceImporter

        db_id = _mk_uuid("d")
        row1_id = _mk_uuid("1")
        row2_id = _mk_uuid("2")
        sub1_id = _mk_uuid("a")

        sub1 = _mk_page(sub1_id, "SubNote", node_type="page")
        sub1.blocks = [{"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "updated sub", "text": {"content": "updated sub"}}]}}]
        row1 = _mk_page(row1_id, "Row1", node_type="database_row", children=[sub1])
        row1.properties = {"Name": "Row1"}
        row2 = _mk_page(row2_id, "Row2", node_type="database_row")
        row2.properties = {"Name": "Row2"}
        row2.blocks = [{"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "new body", "text": {"content": "new body"}}]}}]
        db_node = _mk_page(db_id, "Tasks", node_type="database", children=[row1, row2])
        db_node.properties = {"schema": {"Name": {"type": "title"}}}

        reg_nodes = {
            db_id: {
                "confluence_id": "db-keep-1",
                "wrapper_page_id": "wrap-1",
                "title": "Tasks (DB)",
                "node_type": "database",
                "aggregated_detail_page_id": "agg-1",
                "aggregated_detail_page_title": "Tasks - 詳細ページ一覧 (1/2)",
                "aggregated_detail_page_url": "https://example.atlassian.net/wiki/spaces/SP/pages/agg-1",
            },
            row1_id: {
                "confluence_id": "agg-2",
                "title": "Row1",
                "node_type": "database_row",
                "url": "https://example.atlassian.net/wiki/spaces/SP/pages/agg-2#row1",
                "aggregated_page_title": "Tasks - 詳細ページ一覧 (2/2)",
            },
            f"{row1_id}__subpages": {
                "confluence_id": "sub-agg-1",
                "title": "Row1 - 子ページ集約",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP/pages/sub-agg-1",
            },
        }
        # row1自体は未変更だが配下 sub1 が変更されたケース + row2が新規追加 + スキーマ変更
        rd = DatabaseRowDelta(
            db_id=db_id,
            db_title="Tasks",
            schema_changed=True,
            added_row_ids=[row2_id],
            modified_row_ids=[],
            deleted_row_ids=["deletedrow"],
        )
        plan = DeltaPlan(added_ids={row2_id}, modified_ids={sub1_id})

        with tempfile.TemporaryDirectory() as tmp:
            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SP",
                checkpoint=MagicMock(),
                cancel_manager=MagicMock(),
                telemetry=MagicMock(),
                registry_path=os.path.join(tmp, "reg.json"),
                aggregate_row_subpages=True,
                row_subpage_max_blocks=50,
            )
            imp.client = MagicMock()
            imp.client.web_url = "https://example.atlassian.net/wiki"
            imp.client.base_url = "https://example.atlassian.net/wiki"
            old_notice = (
                '<ac:structured-macro ac:name="info"><ac:rich-text-body>'
                '<p><strong>データベース「Tasks」の差分レコードCSV（DB本体は再作成していません）</strong></p>'
                '<p><ac:link><ri:attachment ri:filename="Tasks_delta_rows_1rows.csv" /></ac:link></p>'
                '</ac:rich-text-body></ac:structured-macro>'
            )
            unrelated_info = '<ac:structured-macro ac:name="info"><ac:rich-text-body><p>残す案内</p></ac:rich-text-body></ac:structured-macro>'
            pages = {
                "wrap-1": {"id": "wrap-1", "title": "Tasks", "space": {"key": "SP"}, "version": {"number": 1}, "body": {"storage": {"value": old_notice + unrelated_info + "<p>embed</p>"}}},
                "agg-1": {"id": "agg-1", "title": "Tasks - 詳細ページ一覧 (1/2)", "space": {"key": "SP"}, "version": {"number": 1}, "body": {"storage": {"value": "<ul></ul>"}}},
                "agg-2": {"id": "agg-2", "title": "Tasks - 詳細ページ一覧 (2/2)", "space": {"key": "SP"}, "version": {"number": 2}, "body": {"storage": {"value": "<ul></ul>"}}},
                "sub-agg-1": {"id": "sub-agg-1", "title": "Row1 - 子ページ集約", "space": {"key": "SP"}, "version": {"number": 3}, "body": {"storage": {"value": "<p>old sub</p>"}}},
            }
            imp.client.get_page_by_id.side_effect = lambda pid, expand="": dict(pages[str(pid)])

            def _upd_page(**kw):
                p = pages[str(kw["page_id"])]
                p["body"]["storage"]["value"] = kw["body"]
                p["version"]["number"] += 1
                return {"id": kw["page_id"], "version": p["version"]}

            imp.client.update_page.side_effect = _upd_page
            imp.client.upload_attachment.return_value = {"id": "att-new"}
            imp.client.get_page_attachments.return_value = [
                {"id": "att-old-delta", "title": "Tasks_delta_rows_5rows.csv"},
                {"id": "att-new", "title": "Tasks_delta_rows_1rows.csv"},
            ]
            imp.client.delete_attachment.return_value = True

            st = apply_zip_db_delta_without_recreate(
                client=imp.client,
                importer=imp,
                converter=imp.converter,
                db_node=db_node,
                db_conf_id="db-keep-1",
                db_url="https://example.atlassian.net/wiki/spaces/SP/database/db-keep-1",
                row_delta=rd,
                plan=plan,
                reg_nodes=reg_nodes,
                space_key="SP",
                target_notice_page_id="wrap-1",
                triage_mode="aggregated",
                prev_snapshot_rows={"deletedrow": {"title": "GoneRow"}},
                reports_dir=tmp,
                redo_hint_cmd="python project.py redo-subtree p g --env test --subtree-id d --apply",
            )

            # DB本体は絶対に削除/再作成しない
            imp.client.delete_database.assert_not_called()
            imp.client.create_database.assert_not_called()
            # 差分CSVアップロード＋古い差分CSV削除
            self.assertTrue(st["csv_uploaded"])
            self.assertEqual(st["csv_rows"], 1)
            self.assertEqual(imp.client.upload_attachment.call_args.kwargs["filename"], "Tasks_delta_rows_1rows.csv")
            self.assertIn("file_bytes", imp.client.upload_attachment.call_args.kwargs)
            imp.client.delete_attachment.assert_called_once_with("att-old-delta")
            # 集約子ページ (sub-agg-1) と分割詳細ページ (agg-2 / agg-1) が更新される
            self.assertEqual(st["subpages_updated"], 1)
            self.assertIn("updated sub", pages["sub-agg-1"]["body"]["storage"]["value"])
            self.assertIn("Row1", pages["agg-2"]["body"]["storage"]["value"])
            self.assertIn("new body", pages["agg-1"]["body"]["storage"]["value"])
            # 親ラッパーページの案内パネルが差し替わり、削除行・スキーマ変更警告が含まれ、無関係infoは保持
            wrap_body = pages["wrap-1"]["body"]["storage"]["value"]
            self.assertIn("残す案内", wrap_body)
            self.assertIn("GoneRow", wrap_body)
            self.assertIn("redo-subtree", wrap_body)
            self.assertEqual(wrap_body.count("の差分レコードCSV"), 1)

    @patch("project.subprocess.run")
    def test_project_run_zip_delta_keeps_existing_db_in_skip_ids_by_default(self, mock_run):
        import zipfile

        mock_run.return_value = SimpleNamespace(returncode=0)
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_dbkeep", base_dir=tmp, test_space_key="TEST", test_parent_id="999")
            add_group(proj_dir, group_id="g1", group_name="G1", source_type="zip", pre_source_path="sources/pre/g1.zip", enrich_via_api=False)
            paths = get_env_paths(proj_dir, "test", "g1")

            db_id = _mk_uuid("d")
            row_id = _mk_uuid("1")
            zpath = os.path.join(proj_dir, "sources", "pre", "g1.zip")
            os.makedirs(os.path.dirname(zpath), exist_ok=True)
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr(
                    f"Tasks {db_id}.html",
                    "<html><body><article><h1 class='page-title'>Tasks</h1><div class='page-body'></div></article></body></html>",
                )
                zf.writestr(
                    f"Tasks {db_id}.csv",
                    "Name\nRow1\n".encode("utf-8-sig"),
                )
                zf.writestr(
                    f"Tasks/Row1 {row_id}.html",
                    "<html><body><article><h1 class='page-title'>Row1</h1><div class='page-body'><p>changed</p></div></article></body></html>",
                )

            save_registry_file(paths["registry"], {
                "version": 1,
                "nodes": {
                    db_id: {
                        "confluence_id": "db-existing-1",
                        "title": "Tasks",
                        "node_type": "database",
                        "space_key": "TEST",
                        "url": "https://example.atlassian.net/wiki/spaces/TEST/database/db-existing-1",
                    }
                },
            })
            save_snapshot(paths["snapshot"], {
                "version": 1,
                "nodes": {
                    db_id: {
                        "notion_id": db_id,
                        "node_type": "database",
                        "title": "Tasks",
                        "content_hash": "old_db_hash",
                        "schema_keys": ["Name"],
                        "rows": {row_id: {"notion_id": row_id, "title": "Row1", "content_hash": "old_row_hash"}},
                    }
                },
            })

            with patch.dict(
                os.environ,
                {
                    "CONFLUENCE_URL": "https://example.atlassian.net/wiki",
                    "CONFLUENCE_USERNAME": "u",
                    "CONFLUENCE_API_TOKEN": "t",
                    "NOTION_TOKEN": "",
                },
                clear=False,
            ), patch("project.apply_zip_db_delta_without_recreate", return_value={
                "csv_rows": 1, "csv_uploaded": True, "agg_replaced": 0, "agg_appended": 0, "subpages_updated": 0, "subpages_created": 0,
            }) as mock_apply_delta:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = project_cli.main([
                        "--base-dir", tmp, "run", "p_dbkeep", "g1", "--env", "test", "--phase", "pre", "--no-notion-mark", "--apply"
                    ])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertNotIn("差分CSV添付・詳細ページ更新中にエラーが発生しました", out)
            mock_apply_delta.assert_called_once()
            called_cmd = mock_run.call_args.args[0]
            self.assertIn("--skip-notion-ids-file", called_cmd)
            skip_path = called_cmd[called_cmd.index("--skip-notion-ids-file") + 1]
            with open(skip_path, "r", encoding="utf-8") as sf:
                skip_data = json.load(sf)
            # 変更のある既存DBであってもデフォルトでは再作成せずスキップ対象に入れる
            self.assertIn(db_id, skip_data["unchanged_ids"])

    @patch("project.subprocess.run")
    def test_zip_delta_db_postprocess_failure_reports_error_skips_snapshot_and_returns_nonzero(self, mock_run):
        import zipfile

        mock_run.return_value = SimpleNamespace(returncode=0)
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_dbfail", base_dir=tmp, test_space_key="TEST", test_parent_id="999")
            add_group(proj_dir, group_id="g1", group_name="G1", source_type="zip", pre_source_path="sources/pre/g1.zip", enrich_via_api=False)
            paths = get_env_paths(proj_dir, "test", "g1")

            db_id = _mk_uuid("d")
            row_id = _mk_uuid("1")
            zpath = os.path.join(proj_dir, "sources", "pre", "g1.zip")
            os.makedirs(os.path.dirname(zpath), exist_ok=True)
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr(
                    f"Tasks {db_id}.html",
                    "<html><body><article><h1 class='page-title'>Tasks</h1><div class='page-body'></div></article></body></html>",
                )
                zf.writestr(f"Tasks {db_id}.csv", "Name\nRow1\n".encode("utf-8-sig"))
                zf.writestr(
                    f"Tasks/Row1 {row_id}.html",
                    "<html><body><article><h1 class='page-title'>Row1</h1><div class='page-body'><p>changed</p></div></article></body></html>",
                )

            save_registry_file(paths["registry"], {
                "version": 1,
                "nodes": {
                    db_id: {
                        "confluence_id": "db-existing-1",
                        "title": "Tasks",
                        "node_type": "database",
                        "space_key": "TEST",
                        "url": "https://example.atlassian.net/wiki/spaces/TEST/database/db-existing-1",
                    }
                },
            })
            save_snapshot(paths["snapshot"], {
                "version": 1,
                "nodes": {
                    db_id: {
                        "notion_id": db_id,
                        "node_type": "database",
                        "title": "Tasks",
                        "content_hash": "old_db_hash",
                        "schema_keys": ["Name"],
                        "rows": {row_id: {"notion_id": row_id, "title": "Row1", "content_hash": "old_row_hash"}},
                    }
                },
            })

            with patch.dict(
                os.environ,
                {
                    "CONFLUENCE_URL": "https://example.atlassian.net/wiki",
                    "CONFLUENCE_USERNAME": "u",
                    "CONFLUENCE_API_TOKEN": "t",
                    "NOTION_TOKEN": "",
                },
                clear=False,
            ), patch(
                "project.apply_zip_db_delta_without_recreate",
                side_effect=RuntimeError("410 GoneException: deprecated"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = project_cli.main([
                        "--base-dir", tmp, "run", "p_dbfail", "g1", "--env", "test", "--phase", "pre", "--no-notion-mark", "--apply"
                    ])

            self.assertEqual(rc, 1)
            out = buf.getvalue()
            self.assertIn("失敗=1", out)
            self.assertIn("スナップショット更新をスキップしました", out)

            # スナップショットが更新されていないこと（次回再実行で同じ差分を再検出できること）
            snap_after = load_snapshot(paths["snapshot"])
            self.assertEqual(snap_after["nodes"][db_id]["content_hash"], "old_db_hash")

            # レポートとマニフェストにエラーが記録されていること
            runs_files = os.listdir(paths["runs_dir"])
            report_files = [f for f in runs_files if f.endswith("_delta_report.md")]
            self.assertTrue(report_files)
            with open(os.path.join(paths["runs_dir"], report_files[0]), "r", encoding="utf-8") as rf:
                report_md = rf.read()
            self.assertIn("取得・作成・更新に失敗した項目 (1 件)", report_md)
            self.assertIn("410 GoneException: deprecated", report_md)

            manifest_dirs = [d for d in runs_files if d.endswith("_pre") and os.path.isdir(os.path.join(paths["runs_dir"], d))]
            self.assertTrue(manifest_dirs)
            with open(os.path.join(paths["runs_dir"], manifest_dirs[0], "run_manifest.json"), "r", encoding="utf-8") as mf:
                manifest = json.load(mf)
            self.assertGreaterEqual(manifest["errors_count"], 1)

    @patch("src.delta_planner.time.sleep")
    @patch("src.delta_planner.requests.get")
    def test_hydrate_missing_attachments_retries_ssl_error_and_prints_progress(self, mock_get, mock_sleep):
        import requests as real_requests

        node = _mk_page(_mk_uuid("a"), "AttPage", node_type="page")
        node.blocks = [{
            "id": _mk_uuid("b"),
            "type": "image",
            "_attachment_missing_in_zip": True,
            "_attachment_filename": "diagram.png",
            "image": {"type": "file", "file": {"url": "diagram.png"}},
        }]

        meta_resp = MagicMock(ok=True, status_code=200)
        meta_resp.json.return_value = {
            "type": "image",
            "image": {"file": {"url": "https://prod-files-secure.s3.amazonaws.com/diagram.png?X=1"}},
        }
        bin_resp = MagicMock(ok=True, status_code=200, content=b"PNGDATA")
        mock_get.side_effect = [
            real_requests.exceptions.SSLError("EOF occurred in violation of protocol"),
            meta_resp,
            real_requests.exceptions.SSLError("SSL pool max retry exceeded"),
            bin_resp,
        ]

        buf = io.StringIO()
        with redirect_stdout(buf):
            stats = hydrate_missing_attachments_via_api(node, "tok")

        self.assertEqual(stats, {"checked_blocks": 1, "hydrated": 1, "failed": 0})
        self.assertEqual(node.blocks[0]["_attachment_bytes"], b"PNGDATA")
        self.assertFalse(node.blocks[0]["_attachment_missing_in_zip"])
        self.assertEqual(mock_sleep.call_count, 2)
        out = buf.getvalue()
        self.assertIn("対象: 1 件", out)
        self.assertIn("1/1 (100.0%)", out)
        self.assertIn("AttPage / diagram.png", out)
        self.assertIn("添付ファイルAPI補完完了", out)

    @patch("src.delta_planner.time.sleep")
    @patch("src.delta_planner.requests.get")
    @patch("src.delta_planner.requests.post")
    def test_find_notion_api_updates_skips_db_query_by_default_and_memoizes_non_anchor_with_retry(
        self, mock_post, mock_get, mock_sleep
    ):
        import requests as real_requests

        known_db = _mk_uuid("2")
        unrel_parent = _mk_uuid("9")
        sib1 = _mk_uuid("a")
        sib2 = _mk_uuid("b")
        prev_snap = {
            "version": 1,
            "nodes": {
                known_db: {"notion_id": known_db, "node_type": "database", "title": "KnownDB", "rows": {}},
            },
        }
        search_resp = SimpleNamespace(
            ok=True,
            status_code=200,
            headers={},
            json=lambda: {
                "has_more": False,
                "results": [
                    {"object": "page", "id": sib1, "parent": {"type": "page_id", "page_id": unrel_parent}, "last_edited_time": "2026-12-02T10:00:00.000Z"},
                    {"object": "page", "id": sib2, "parent": {"type": "page_id", "page_id": unrel_parent}, "last_edited_time": "2026-12-02T09:00:00.000Z"},
                ],
            },
        )
        # 初回 /v1/search で SSLError -> リトライで成功
        mock_post.side_effect = [
            real_requests.exceptions.SSLError("transient ssl"),
            search_resp,
        ]
        # unrel_parent の親は workspace（アンカー外確定） -> sib2 では再GETしない
        mock_get.return_value = SimpleNamespace(
            ok=True,
            status_code=200,
            headers={},
            json=lambda: {"parent": {"type": "workspace", "workspace": True}},
        )

        buf = io.StringIO()
        with redirect_stdout(buf):
            res = find_notion_api_updates_since("tok", "2026-12-01T00:00:00Z", prev_snap, rate_limit_delay=0.0)

        self.assertEqual(res.search_api_calls, 1)
        self.assertEqual(res.db_query_api_calls, 0)
        self.assertEqual(mock_post.call_count, 2)  # SSLError 1回 + リトライ成功1回
        self.assertEqual(mock_get.call_count, 1)   # non_anchor_cache により sib2 で再GETしない
        self.assertEqual(mock_sleep.call_count, 1)
        out = buf.getvalue()
        self.assertIn("--strict-db-query", out)
        self.assertIn("差分スキャン完了", out)

    def test_api_delta_cache_and_new_db_triage_csv_roundtrip(self):
        from src.delta_planner import (
            ApiDeltaResult,
            build_new_db_triage_rows,
            export_new_db_triage_csv,
            load_api_delta_cache,
            load_new_db_triage_modes,
            load_new_db_triage_rows,
            merge_via_api_updates_into_snapshot,
            save_api_delta_cache,
        )

        with tempfile.TemporaryDirectory() as tmp:
            small_db = _mk_uuid("a")
            big_db = _mk_uuid("b")
            delta = ApiDeltaResult(
                since_iso="2026-12-01T00:00:00.000Z",
                modified_page_ids=[_mk_uuid("1")],
                added_pages=[{"notion_id": _mk_uuid("2"), "title": "NewPage", "parent_notion_id": _mk_uuid("1"), "url": "https://n/p2"}],
                new_databases=[
                    {"notion_id": small_db, "title": "SmallDB", "parent_notion_id": _mk_uuid("1"), "url": "https://n/small"},
                    {"notion_id": big_db, "title": "BigDB", "parent_notion_id": _mk_uuid("1"), "url": "https://n/big"},
                ],
                search_api_calls=2,
            )
            cache_path = os.path.join(tmp, "delta_cache.json")
            save_api_delta_cache(cache_path, delta, group_id="g1", env="prod", phase="pre")
            loaded = load_api_delta_cache(cache_path)
            self.assertIsNotNone(loaded)
            l_delta, l_meta = loaded
            self.assertEqual(l_delta.modified_page_ids, delta.modified_page_ids)
            self.assertEqual(len(l_delta.new_databases), 2)
            self.assertEqual(l_meta["since_iso"], "2026-12-01T00:00:00.000Z")

            probe_calls = []

            def _probe(nid):
                probe_calls.append(nid)
                if nid == small_db:
                    return {"title": "SmallDB", "url": "https://n/small", "col_count": 4, "total_rows": 12, "row_count_capped": False}
                return {"title": "BigDB", "url": "https://n/big", "col_count": 6, "total_rows": 101, "row_count_capped": True}

            csv_path = os.path.join(tmp, "new_db_triage.csv")
            rows1 = build_new_db_triage_rows(delta.new_databases, probe_fn=_probe, static_max_rows=100, static_max_cols=15)
            export_new_db_triage_csv(rows1, csv_path)
            modes1 = load_new_db_triage_modes(csv_path)
            self.assertEqual(modes1[small_db], "static_table")
            self.assertEqual(modes1[big_db], "manual")
            self.assertEqual(len(probe_calls), 2)

            # ユーザーが big_db を skip に編集した状態で再出力しても、編集値が保持され再プローブされないこと
            rows1[1]["migration_mode"] = "skip"
            export_new_db_triage_csv(rows1, csv_path)
            existing = load_new_db_triage_rows(csv_path)
            rows2 = build_new_db_triage_rows(delta.new_databases, probe_fn=_probe, existing_rows=existing)
            export_new_db_triage_csv(rows2, csv_path)
            modes2 = load_new_db_triage_modes(csv_path)
            self.assertEqual(modes2[small_db], "static_table")
            self.assertEqual(modes2[big_db], "skip")
            self.assertEqual(len(probe_calls), 2)

            # スナップショットマージ: captured_at は保持され、last_via_api_sync_at が設定される
            prev_snap = {
                "version": 1,
                "group_id": "g1",
                "captured_at": "2026-12-01T00:00:00+00:00",
                "nodes": {},
            }
            p_node = _mk_page(_mk_uuid("2"), "NewPage")
            db_row = _mk_page(_mk_uuid("f"), "Row1", node_type="database_row")
            db_node = _mk_page(small_db, "SmallDB", node_type="database", children=[db_row])
            merged = merge_via_api_updates_into_snapshot(
                prev_snap,
                updated_page_nodes=[p_node],
                created_db_nodes=[db_node],
                registry_nodes={_mk_uuid("2"): {"confluence_id": "c-p2"}, small_db: {"confluence_id": "c-db1"}},
                group_id="g1",
            )
            self.assertEqual(merged["captured_at"], "2026-12-01T00:00:00+00:00")
            self.assertTrue(bool(merged.get("last_via_api_sync_at")))
            self.assertEqual(merged["nodes"][_mk_uuid("2")]["confluence_id"], "c-p2")
            self.assertEqual(merged["nodes"][small_db]["node_type"], "database")
            self.assertIn(_mk_uuid("f"), merged["nodes"][small_db]["rows"])

    def test_via_api_pre_phase_repeatable_with_cache_and_new_db_triage(self):
        import argparse
        import project as proj_cli
        from src.delta_planner import ApiDeltaResult, load_new_db_triage_rows, export_new_db_triage_csv, load_snapshot, save_snapshot
        from src.registry import load_registry_file, save_registry_file

        parent_id = _mk_uuid("1")
        small_db_id = _mk_uuid("a")
        manual_db_id = _mk_uuid("b")
        skip_db_id = _mk_uuid("c")

        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = os.path.join(tmp, "runs")
            os.makedirs(runs_dir, exist_ok=True)
            reg_path = os.path.join(tmp, "registry.json")
            snap_path = os.path.join(tmp, "snapshot.json")
            cache_path = os.path.join(runs_dir, "g1_via_api_delta_cache.json")
            new_triage_path = os.path.join(tmp, "triage", "g1_new_db_triage.csv")

            save_registry_file(
                reg_path,
                {
                    "version": 1,
                    "nodes": {
                        parent_id: {"confluence_id": "conf-parent", "title": "Parent", "node_type": "page", "url": "https://x/p"},
                    },
                },
            )
            save_snapshot(
                snap_path,
                {
                    "version": 1,
                    "group_id": "g1",
                    "captured_at": "2026-12-20T00:00:00+00:00",
                    "nodes": {
                        parent_id: {"notion_id": parent_id, "title": "Parent", "node_type": "page", "confluence_id": "conf-parent"},
                    },
                },
            )
            paths = {
                "registry": reg_path,
                "checkpoint": os.path.join(tmp, "cp.json"),
                "snapshot": snap_path,
                "notion_marked": os.path.join(tmp, "marked.json"),
                "runs_dir": runs_dir,
                "api_delta_cache": cache_path,
                "new_db_triage": new_triage_path,
            }
            api_delta = ApiDeltaResult(
                since_iso="2026-12-19T00:00:00.000Z",
                new_databases=[
                    {"notion_id": small_db_id, "title": "SmallDB", "parent_notion_id": parent_id, "url": "https://n/s"},
                    {"notion_id": manual_db_id, "title": "ManualDB", "parent_notion_id": parent_id, "url": "https://n/m"},
                    {"notion_id": skip_db_id, "title": "SkipDB", "parent_notion_id": parent_id, "url": "https://n/k"},
                ],
                search_api_calls=1,
            )

            small_db_node = _mk_page(small_db_id, "SmallDB", node_type="database", children=[_mk_page(_mk_uuid("d"), "Row1", node_type="database_row")])
            manual_db_node = _mk_page(manual_db_id, "ManualDB", node_type="database", children=[_mk_page(_mk_uuid("e"), "RowM", node_type="database_row")])

            mock_ext = MagicMock()
            mock_ext.probe_database_for_triage.side_effect = lambda uid, max_probe_rows=101: (
                {"title": "SmallDB", "url": "https://n/s", "col_count": 3, "total_rows": 5, "row_count_capped": False}
                if uid.replace("-", "") == small_db_id
                else (
                    {"title": "ManualDB", "url": "https://n/m", "col_count": 3, "total_rows": 101, "row_count_capped": True}
                    if uid.replace("-", "") == manual_db_id
                    else {"title": "SkipDB", "url": "https://n/k", "col_count": 2, "total_rows": 2, "row_count_capped": False}
                )
            )
            mock_ext._extract_database.side_effect = (
                lambda uid: small_db_node if uid.replace("-", "") == small_db_id else manual_db_node
            )

            mock_imp = MagicMock()
            mock_imp.migration_map = {}
            mock_imp.external_migration_map = {}
            mock_imp.db_mode_overrides = {}
            mock_imp.pass1_errors = []
            mock_imp.pass2_errors = []
            mock_imp.converter = MagicMock()
            created_calls = []

            def _fake_import_tree(vroot, parent_id=None, overwrite=False):
                self.assertTrue(getattr(vroot, "_is_virtual_container", False))
                self.assertTrue(getattr(vroot, "_parallel_sub_roots", False))
                self.assertTrue(getattr(vroot, "_continue_on_sub_root_error", False))
                for node in vroot.children:
                    nid_norm = node.id.replace("-", "")
                    resolved_pid = getattr(node, "_resolved_parent_id", None) or parent_id
                    created_calls.append((nid_norm, resolved_pid, mock_imp.db_mode_overrides.get(nid_norm)))
                    mock_imp.migration_map[node.id] = {
                        "confluence_id": f"conf-new-{node.id[:4]}",
                        "title": node.title,
                        "node_type": node.node_type,
                        "url": f"https://x/spaces/SP/pages/conf-new-{node.id[:4]}",
                    }
                return mock_imp.migration_map

            mock_imp.import_tree.side_effect = _fake_import_tree

            def _make_args(apply=False, refresh_delta=False):
                return argparse.Namespace(
                    group_id="g1",
                    env="prod",
                    phase="pre",
                    apply=apply,
                    refresh_delta=refresh_delta,
                    no_notion_mark=False,
                    strict_db_query=False,
                    since="2026-12-19T00:00:00+00:00",
                    allow_old_since=True,
                )

            with patch.dict(os.environ, {"NOTION_TOKEN": "tok", "CONFLUENCE_URL": "https://x"}, clear=False), \
                 patch.object(proj_cli, "find_notion_api_updates_since", return_value=api_delta) as mock_scan, \
                 patch.object(proj_cli, "NotionExtractor", return_value=mock_ext), \
                 patch("src.extractor.NotionExtractor", return_value=mock_ext), \
                 patch("src.importer.ConfluenceImporter", return_value=mock_imp), \
                 patch.object(proj_cli, "NotionMigrationMarker") as mock_marker, \
                 patch.object(proj_cli, "update_group_fields") as mock_update_grp, \
                 patch.object(proj_cli, "_resolve_env_space_and_parent", return_value=("SP", "conf-root", "")):
                # 1) phase=pre DRY-RUN: キャッシュ作成＋新規DBトリアージCSV作成
                rc1 = proj_cli._run_via_api(_make_args(apply=False), tmp, {"notion_mark": {"enabled_on_final": True}}, {"group_id": "g1", "phase_status": ""}, paths, phase="pre")
                self.assertEqual(rc1, 0)
                self.assertEqual(mock_scan.call_count, 1)
                self.assertTrue(os.path.exists(cache_path))
                self.assertTrue(os.path.exists(new_triage_path))

                # ユーザーが SkipDB を skip に編集
                t_rows = load_new_db_triage_rows(new_triage_path)
                t_rows[skip_db_id]["migration_mode"] = "skip"
                export_new_db_triage_csv(list(t_rows.values()), new_triage_path)

                # 2) phase=pre --apply: キャッシュ再利用 (再スキャンしない), SmallDBのみ作成, markしない, status=pre_transferred
                rc2 = proj_cli._run_via_api(_make_args(apply=True), tmp, {"notion_mark": {"enabled_on_final": True}}, {"group_id": "g1", "phase_status": ""}, paths, phase="pre")
                self.assertEqual(rc2, 0)
                self.assertEqual(mock_scan.call_count, 1)
                self.assertEqual(created_calls, [(small_db_id, "conf-parent", "static_table")])
                mock_marker.assert_not_called()
                mock_update_grp.assert_called_with(tmp, "g1", {"phase_status": "pre_transferred"})
                self.assertIn(small_db_id, load_registry_file(reg_path)["nodes"])
                self.assertIn(small_db_id, load_snapshot(snap_path)["nodes"])

                # 3) ManualDB を aggregated に変更して再 --apply: キャッシュ再利用, SmallDBは重複作成せずManualDBのみ作成
                t_rows2 = load_new_db_triage_rows(new_triage_path)
                t_rows2[manual_db_id]["migration_mode"] = "aggregated"
                export_new_db_triage_csv(list(t_rows2.values()), new_triage_path)
                rc3 = proj_cli._run_via_api(_make_args(apply=True), tmp, {"notion_mark": {"enabled_on_final": True}}, {"group_id": "g1", "phase_status": "pre_transferred"}, paths, phase="pre")
                self.assertEqual(rc3, 0)
                self.assertEqual(mock_scan.call_count, 1)
                self.assertEqual(
                    created_calls,
                    [
                        (small_db_id, "conf-parent", "static_table"),
                        (manual_db_id, "conf-parent", "aggregated"),
                    ],
                )

                # 4) --refresh-delta 指定時はキャッシュを無視して再スキャン
                rc4 = proj_cli._run_via_api(_make_args(apply=False, refresh_delta=True), tmp, {}, {"group_id": "g1"}, paths, phase="pre")
                self.assertEqual(rc4, 0)
                self.assertEqual(mock_scan.call_count, 2)

            # 5) phase=pre でベースラインスナップショットが無い場合はエラー終了
            os.remove(snap_path)
            rc_missing = proj_cli._run_via_api(_make_args(apply=False), tmp, {}, {"group_id": "g1"}, paths, phase="pre")
            self.assertEqual(rc_missing, 1)

    def test_new_db_triage_checks_relation_rich_views_and_delta_refs(self):
        from src.db_triage import count_db_refs_in_blocks
        from src.delta_planner import build_new_db_triage_rows
        from src.extractor import NotionExtractor

        db_simple = _mk_uuid("1")
        db_rel = _mk_uuid("2")
        db_rich = _mk_uuid("3")
        db_ref = _mk_uuid("4")

        blocks = [
            {
                "type": "toggle",
                "children_blocks": [
                    {"type": "child_database", "is_linked_database": True, "database_id": db_ref},
                    {"type": "link_to_page", "link_to_page": {"database_id": db_ref}},
                    {"type": "child_database", "is_linked_database": False, "database_id": db_simple},
                ],
            }
        ]
        ref_counts = count_db_refs_in_blocks(blocks, {db_simple, db_rel, db_rich, db_ref})
        self.assertEqual(ref_counts[db_ref], 2)
        self.assertEqual(ref_counts[db_simple], 0)

        def _probe(nid):
            return {
                "title": f"DB-{nid[:4]}",
                "url": f"https://n/{nid}",
                "col_count": 4,
                "total_rows": 5,
                "row_count_capped": False,
                "has_relation": (nid == db_rel),
                "has_rich_views": (nid == db_rich),
            }

        rows = build_new_db_triage_rows(
            [
                {"notion_id": db_simple, "title": "Simple"},
                {"notion_id": db_rel, "title": "Rel"},
                {"notion_id": db_rich, "title": "Rich"},
                {"notion_id": db_ref, "title": "Ref"},
            ],
            probe_fn=_probe,
            embedded_view_counts=ref_counts,
        )
        by_id = {r["db_id"]: r for r in rows}
        self.assertEqual(by_id[db_simple]["migration_mode"], "static_table")
        self.assertEqual(by_id[db_rel]["migration_mode"], "manual")
        self.assertIn("relation列あり", by_id[db_rel]["recommendation"])
        self.assertEqual(by_id[db_rich]["migration_mode"], "manual")
        self.assertIn("リッチビューあり", by_id[db_rich]["recommendation"])
        self.assertEqual(by_id[db_ref]["migration_mode"], "manual")
        self.assertIn("差分ページ参照あり(2件)", by_id[db_ref]["recommendation"])

        # probe_database_for_triage: relation 列と /v1/views (board) を検知すること
        ext = NotionExtractor("tok")
        ext.notion = MagicMock()
        ext.notion.databases.retrieve.return_value = {
            "title": [{"plain_text": "BoardRelDB"}],
            "url": "https://n/br",
            "properties": {
                "Name": {"type": "title"},
                "Link": {"type": "relation"},
            },
        }
        ext.notion.request.return_value = {"results": [{"id": "r1"}], "has_more": False}
        with patch("requests.get") as mock_get:
            mock_get.side_effect = [
                SimpleNamespace(status_code=200, ok=True, json=lambda: {"results": [{"id": "v1"}]}),
                SimpleNamespace(status_code=200, ok=True, json=lambda: {"id": "v1", "type": "board"}),
            ]
            p_res = ext.probe_database_for_triage(db_rich, max_probe_rows=101)
        self.assertTrue(p_res["has_relation"])
        self.assertTrue(p_res["has_rich_views"])
        self.assertTrue(p_res["views_checked"])
        self.assertEqual(p_res["total_rows"], 1)
        self.assertEqual(p_res["col_count"], 2)

    def test_project_console_noise_filter_suppresses_http_and_triage_extractor_info(self):
        import logging
        import project as proj_cli

        flt = proj_cli._ProjectConsoleNoiseFilter()
        self.assertFalse(flt.filter(logging.LogRecord("httpx", logging.INFO, "", 0, "HTTP Request: GET ...", (), None)))
        self.assertFalse(flt.filter(logging.LogRecord("httpcore.http11", logging.INFO, "", 0, "send_request", (), None)))
        self.assertFalse(flt.filter(logging.LogRecord("urllib3.connectionpool", logging.INFO, "", 0, "pool", (), None)))
        self.assertFalse(flt.filter(logging.LogRecord("notion_client", logging.INFO, "", 0, "GET ...", (), None)))
        self.assertTrue(flt.filter(logging.LogRecord("httpx", logging.WARNING, "", 0, "warn", (), None)))
        self.assertTrue(flt.filter(logging.LogRecord("project.final", logging.INFO, "", 0, "summary", (), None)))
        self.assertTrue(flt.filter(logging.LogRecord("src.extractor", logging.INFO, "", 0, "Extracting", (), None)))

        flt.suppress_extractor_info = True
        self.assertFalse(flt.filter(logging.LogRecord("src.extractor", logging.INFO, "", 0, "Extracting", (), None)))
        self.assertTrue(flt.filter(logging.LogRecord("src.extractor", logging.WARNING, "", 0, "warn", (), None)))

    def test_importer_base64_data_uri_and_external_download(self):
        import base64
        from src.converter import NotionToConfluenceConverter
        from src.importer import ConfluenceImporter, _decode_data_uri

        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        b64 = base64.b64encode(png_bytes).decode("ascii")
        uri = f"data:image/png;base64,{b64}"
        decoded = _decode_data_uri(uri)
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded[0], png_bytes)
        self.assertEqual(decoded[1], "image/png")
        self.assertEqual(decoded[2], ".png")

        imp = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="u",
            token="t",
            space_key="SP",
            allow_external_download=False,
        )
        imp.client = MagicMock()
        imp.client.upload_attachment.return_value = {"results": [{"title": "image_abcd1234.png"}]}
        imp.converter = NotionToConfluenceConverter()

        blk = {
            "id": "abcd1234-0000-0000-0000-000000000000",
            "type": "image",
            "image": {"external": {"url": uri}},
        }
        imp._process_attachments([blk], "page-1")
        self.assertTrue(blk.get("_attachment_uploaded"))
        self.assertEqual(blk.get("_attachment_filename"), "image_abcd1234.png")
        imp.client.upload_attachment.assert_called_once()
        self.assertEqual(imp.client.upload_attachment.call_args.kwargs["file_bytes"], png_bytes)

    def test_upsert_agg_section_handles_roundtripped_attrs_legacy_anchor_and_no_trailing_hr(self):
        from src.converter import NotionToConfluenceConverter
        from src.delta_planner import upsert_aggregated_detail_page_sections

        r1_id = _mk_uuid("1")
        r2_id = _mk_uuid("2")
        db_node = _mk_page(_mk_uuid("d"), "MyDB", node_type="database")
        r1 = _mk_page(r1_id, "Alpha", node_type="database_row", blocks=[
            {"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "NEW ALPHA", "annotations": {}}]}}
        ])
        r2 = _mk_page(r2_id, "Beta", node_type="database_row", blocks=[
            {"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "NEW BETA", "annotations": {}}]}}
        ])
        cur_html = (
            '<ul><li><ac:link ac:anchor="legacy-alpha"><ac:link-body>Alpha</ac:link-body></ac:link></li></ul>'
            '<hr />'
            '<h2 local-id="x1"><ac:structured-macro ac:macro-id="m1" ac:name="anchor">'
            '<ac:parameter ac:name="">legacy-alpha</ac:parameter></ac:structured-macro>Alpha</h2>'
            '<p>OLD ALPHA</p><hr />'
            f'<h2><ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">row-{r2_id}</ac:parameter></ac:structured-macro>Beta</h2>'
            '<p>OLD BETA</p>'  # 末尾に <hr /> が無いケース
        )
        client = MagicMock()
        client.get_page_by_id.return_value = {
            "id": "agg-1",
            "title": "MyDB - 詳細ページ一覧",
            "space": {"key": "SP"},
            "version": {"number": 3},
            "body": {"storage": {"value": cur_html}},
        }
        conv = NotionToConfluenceConverter()
        ok, st = upsert_aggregated_detail_page_sections(
            client=client,
            converter=conv,
            db_node=db_node,
            db_web_url="https://x/db/1",
            agg_page_id="agg-1",
            space_key="SP",
            updated_rows=[r1, r2],
            extra_anchor_by_row_id={r1_id: "legacy-alpha"},
        )
        self.assertTrue(ok)
        self.assertEqual(st["replaced"], 2)
        self.assertEqual(st["appended"], 0)
        new_body = client.update_page.call_args.kwargs["body"]
        self.assertIn("NEW ALPHA", new_body)
        self.assertNotIn("OLD ALPHA", new_body)
        self.assertIn("NEW BETA", new_body)
        self.assertNotIn("OLD BETA", new_body)

    def test_sync_db_row_bodies_routes_split_agg_page_and_updates_subpages_agg(self):
        from src.converter import NotionToConfluenceConverter
        from src.delta_planner import sync_db_row_bodies_for_delta

        db_id = _mk_uuid("d")
        row2_id = _mk_uuid("2")
        sub_id = _mk_uuid("5")
        db_node = _mk_page(db_id, "SplitDB", node_type="database")
        sub_page = _mk_page(sub_id, "ChildNote", blocks=[
            {"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "SUB BODY", "annotations": {}}]}}
        ])
        row2_page = _mk_page(row2_id, "RowOnPage2", node_type="database_row", blocks=[
            {"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "UPDATED ROW2", "annotations": {}}]}}
        ])
        row2_page.blocks.append({"type": "child_page", "id": sub_id, "child_page": {"title": "ChildNote"}})

        reg_nodes = {
            db_id: {
                "confluence_id": "conf-db",
                "title": "SplitDB",
                "node_type": "database",
                "aggregated_detail_page_id": "agg-page-1",
                "aggregated_detail_page_title": "SplitDB - 詳細ページ一覧 (1)",
                "aggregated_detail_page_url": "https://x/spaces/SP/pages/agg-page-1",
                "aggregated_detail_pages": [
                    {"confluence_id": "agg-page-1", "title": "SplitDB - 詳細ページ一覧 (1)", "url": "https://x/spaces/SP/pages/agg-page-1", "row_ids": [_mk_uuid("1")]},
                    {"confluence_id": "agg-page-2", "title": "SplitDB - 詳細ページ一覧 (2)", "url": "https://x/spaces/SP/pages/agg-page-2", "row_ids": [row2_id]},
                ],
            },
            f"{row2_id}__subpages": {
                "confluence_id": "sub-agg-99",
                "title": "RowOnPage2 - 子ページ集約",
                "node_type": "page",
                "url": "https://x/spaces/SP/pages/sub-agg-99",
            },
        }
        ext = MagicMock()
        ext.extract_single_page.return_value = row2_page
        ext.extract_tree.return_value = sub_page

        imp = MagicMock()
        imp._prepare_row_subpage_aggregation.return_value = ([sub_page], [])
        imp._iter_aggregated_subpage_descendants.return_value = [sub_page]
        imp.client = MagicMock()
        imp.client.web_url = "https://x"
        imp.client.base_url = "https://x/wiki"
        page_bodies = {
            "agg-page-2": f'<ul></ul><hr /><h2><ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">row-{row2_id}</ac:parameter></ac:structured-macro>RowOnPage2</h2><p>OLD ROW2</p><hr />',
            "sub-agg-99": "<p>old sub</p>",
        }
        imp.client.get_page_by_id.side_effect = lambda pid, expand="": {
            "id": pid,
            "title": "Title",
            "space": {"key": "SP"},
            "version": {"number": 2},
            "body": {"storage": {"value": page_bodies[pid]}},
        }
        conv = NotionToConfluenceConverter()

        st = sync_db_row_bodies_for_delta(
            extractor=ext,
            importer=imp,
            converter=conv,
            db_id=db_id,
            db_node=db_node,
            changed_row_ids=[row2_id],
            reg_nodes=reg_nodes,
            space_key="SP",
            db_conf_id="conf-db",
            db_url="https://x/spaces/SP/database/conf-db",
            triage_mode="aggregated",
        )
        self.assertEqual(st["agg_replaced"], 1)
        self.assertEqual(st["subpages_updated"], 1)
        updated_pids = [c.kwargs["page_id"] for c in imp.client.update_page.call_args_list]
        self.assertIn("sub-agg-99", updated_pids)
        self.assertIn("agg-page-2", updated_pids)
        self.assertNotIn("agg-page-1", updated_pids)
        self.assertIn(sub_id, reg_nodes)
        self.assertEqual(reg_nodes[sub_id]["confluence_id"], "sub-agg-99")

    def test_via_api_creates_new_with_overwrite_false_and_enables_external_download_and_merges_overrides(self):
        import argparse
        import csv
        import project as proj_cli
        from src.delta_planner import ApiDeltaResult, save_snapshot
        from src.registry import save_registry_file

        parent_id = _mk_uuid("1")
        dup_page_id = _mk_uuid("2")
        dup_db_id = _mk_uuid("3")
        static_db_id = _mk_uuid("4")

        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = os.path.join(tmp, "runs")
            os.makedirs(runs_dir, exist_ok=True)
            triage_dir = os.path.join(tmp, "triage")
            os.makedirs(triage_dir, exist_ok=True)
            db_triage_csv = os.path.join(triage_dir, "g1_db_triage.csv")
            with open(db_triage_csv, "w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["db_id", "db_title", "migration_mode", "consolidate_target"])
                w.writeheader()
                w.writerow({"db_id": static_db_id, "db_title": "StaticDB", "migration_mode": "static_table", "consolidate_target": ""})
            new_db_triage_csv = os.path.join(triage_dir, "g1_new_db_triage.csv")
            with open(new_db_triage_csv, "w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["db_id", "db_title", "parent_notion_id", "total_rows", "col_count", "has_relation", "has_rich_views", "embedded_view_count", "migration_mode", "recommendation", "url"])
                w.writeheader()
                w.writerow({"db_id": static_db_id, "db_title": "StaticDB", "parent_notion_id": parent_id, "total_rows": "3", "col_count": "2", "has_relation": "false", "has_rich_views": "false", "embedded_view_count": "0", "migration_mode": "manual", "recommendation": "", "url": ""})
                w.writerow({"db_id": dup_db_id, "db_title": "ExistingDB", "parent_notion_id": parent_id, "total_rows": "2", "col_count": "2", "has_relation": "false", "has_rich_views": "false", "embedded_view_count": "0", "migration_mode": "static_table", "recommendation": "", "url": ""})

            reg_path = os.path.join(tmp, "registry.json")
            save_registry_file(reg_path, {"version": 1, "nodes": {parent_id: {"confluence_id": "conf-parent", "title": "Parent", "node_type": "page", "url": "https://x/p"}}})
            snap_path = os.path.join(tmp, "snapshot.json")
            save_snapshot(snap_path, {"version": 1, "captured_at": "2026-12-20T00:00:00+00:00", "nodes": {parent_id: {"notion_id": parent_id, "title": "Parent", "node_type": "page"}}})
            paths = {
                "registry": reg_path,
                "checkpoint": os.path.join(tmp, "cp.json"),
                "snapshot": snap_path,
                "notion_marked": os.path.join(tmp, "marked.json"),
                "runs_dir": runs_dir,
                "api_delta_cache": os.path.join(runs_dir, "cache.json"),
                "new_db_triage": new_db_triage_csv,
                "db_triage": db_triage_csv,
            }
            api_delta = ApiDeltaResult(
                since_iso="2026-12-19T00:00:00.000Z",
                added_pages=[{"notion_id": dup_page_id, "title": "ExistingPage", "parent_notion_id": parent_id, "url": "https://n/p"}],
                new_databases=[
                    {"notion_id": dup_db_id, "title": "ExistingDB", "parent_notion_id": parent_id, "url": "https://n/d1"},
                    {"notion_id": static_db_id, "title": "StaticDB", "parent_notion_id": parent_id, "url": "https://n/d2"},
                ],
            )
            mock_ext = MagicMock()
            mock_ext.extract_single_page.return_value = _mk_page(dup_page_id, "ExistingPage")
            mock_ext._extract_database.side_effect = (
                lambda uid: _mk_page(dup_db_id, "ExistingDB", node_type="database")
                if uid.replace("-", "") == dup_db_id
                else _mk_page(static_db_id, "StaticDB", node_type="database")
            )

            mock_imp = MagicMock()
            mock_imp.migration_map = {}
            mock_imp.external_migration_map = {}
            mock_imp.db_mode_overrides = {}
            mock_imp.pass1_errors = []
            mock_imp.pass2_errors = []
            mock_imp.converter = MagicMock()
            mock_imp.client.get_page_by_title.side_effect = lambda space_key, title: {"id": "ex-1"} if title in ("ExistingPage", "ExistingDB") else None
            mock_imp.client.get_database_by_title.return_value = None
            captured_roots = []

            def _fake_import_tree(vroot, parent_id=None, overwrite=False):
                captured_roots.append((vroot, overwrite))
                for n in vroot.children:
                    mock_imp.migration_map[n.id] = {
                        "confluence_id": f"conf-{n.title}",
                        "title": n.title,
                        "node_type": n.node_type,
                        "url": f"https://x/spaces/SP/pages/conf-{n.title}",
                    }
                return mock_imp.migration_map

            mock_imp.import_tree.side_effect = _fake_import_tree

            args = argparse.Namespace(
                project_id="p1",
                group_id="g1",
                env="prod",
                phase="pre",
                apply=True,
                refresh_delta=True,
                no_notion_mark=True,
                strict_db_query=False,
                since="2026-12-19T00:00:00+00:00",
                allow_old_since=True,
            )
            with patch.dict(os.environ, {"NOTION_TOKEN": "tok", "CONFLUENCE_URL": "https://x"}, clear=False), \
                 patch.object(proj_cli, "find_notion_api_updates_since", return_value=api_delta), \
                 patch.object(proj_cli, "NotionExtractor", return_value=mock_ext), \
                 patch("src.importer.ConfluenceImporter", return_value=mock_imp) as mock_imp_cls, \
                 patch.object(proj_cli, "update_group_fields"), \
                 patch.object(proj_cli, "_resolve_env_space_and_parent", return_value=("SP", "conf-root", "")):
                rc = proj_cli._run_via_api(args, tmp, {}, {"group_id": "g1", "phase_status": ""}, paths, phase="pre")

            self.assertEqual(rc, 0)
            self.assertTrue(mock_imp_cls.call_args.kwargs.get("allow_external_download"))
            self.assertEqual(mock_imp_cls.call_args.kwargs["db_mode_overrides"][static_db_id], "static_table")
            # 同名既存ページ/DBがあってもスキップせず、overwrite=False（別名採番で新規作成）で全3件が virtual_root に入る
            self.assertEqual(len(captured_roots), 1)
            vroot, v_overwrite = captured_roots[0]
            self.assertFalse(v_overwrite)
            self.assertTrue(getattr(vroot, "_is_virtual_container", False))
            self.assertTrue(getattr(vroot, "_parallel_sub_roots", False))
            self.assertEqual(len(vroot.children), 3)
            for c_node in vroot.children:
                self.assertFalse(getattr(c_node, "_overwrite_override", True))
            self.assertEqual(mock_imp.db_mode_overrides[static_db_id], "static_table")

    def test_via_api_resolves_block_id_parent_for_new_database(self):
        import argparse
        import project as proj_cli
        from src.delta_planner import ApiDeltaResult, save_snapshot
        from src.registry import save_registry_file

        root_page_id = _mk_uuid("1")
        col_block_id = _mk_uuid("b")
        new_db_id = _mk_uuid("d")

        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = os.path.join(tmp, "runs")
            os.makedirs(runs_dir, exist_ok=True)
            reg_path = os.path.join(tmp, "registry.json")
            snap_path = os.path.join(tmp, "snapshot.json")
            # レジストリにハイフン付きUUIDキーで保存されていても解決できること
            root_uuid = f"{root_page_id[:8]}-{root_page_id[8:12]}-{root_page_id[12:16]}-{root_page_id[16:20]}-{root_page_id[20:]}"
            save_registry_file(
                reg_path,
                {"version": 1, "nodes": {root_uuid: {"confluence_id": "conf-owner-77", "title": "OwnerPage", "node_type": "page", "url": "https://x/p"}}},
            )
            save_snapshot(snap_path, {"version": 1, "captured_at": "2026-12-20T00:00:00+00:00", "nodes": {root_page_id: {"notion_id": root_page_id, "title": "OwnerPage", "node_type": "page"}}})
            triage_dir = os.path.join(tmp, "triage")
            os.makedirs(triage_dir, exist_ok=True)
            new_triage = os.path.join(triage_dir, "g1_new_db_triage.csv")
            with open(new_triage, "w", encoding="utf-8", newline="") as f:
                f.write("db_id,db_title,parent_notion_id,total_rows,col_count,has_relation,has_rich_views,embedded_view_count,migration_mode,recommendation,url\n")
                f.write(f"{new_db_id},NestedDB,{col_block_id},2,2,false,false,0,static_table,,\n")
            paths = {
                "registry": reg_path,
                "checkpoint": os.path.join(tmp, "cp.json"),
                "snapshot": snap_path,
                "notion_marked": os.path.join(tmp, "marked.json"),
                "runs_dir": runs_dir,
                "api_delta_cache": os.path.join(runs_dir, "cache.json"),
                "new_db_triage": new_triage,
            }
            api_delta = ApiDeltaResult(
                since_iso="2026-12-19T00:00:00.000Z",
                new_databases=[{"notion_id": new_db_id, "title": "NestedDB", "parent_notion_id": col_block_id, "url": "https://n/d"}],
            )
            mock_ext = MagicMock()
            mock_ext.notion.blocks.retrieve.return_value = {"parent": {"type": "page_id", "page_id": root_uuid}}
            mock_ext._extract_database.return_value = _mk_page(new_db_id, "NestedDB", node_type="database")
            mock_imp = MagicMock()
            mock_imp.migration_map = {}
            mock_imp.external_migration_map = {}
            mock_imp.db_mode_overrides = {}
            mock_imp.pass1_errors = []
            mock_imp.pass2_errors = []
            mock_imp.converter = MagicMock()
            captured_parent_ids = []

            def _fake_import_tree(vroot, parent_id=None, overwrite=False):
                for n in vroot.children:
                    captured_parent_ids.append(getattr(n, "_resolved_parent_id", None) or parent_id)
                    mock_imp.migration_map[n.id] = {
                        "confluence_id": "conf-new-db",
                        "title": n.title,
                        "node_type": n.node_type,
                        "url": "https://x/spaces/SP/pages/conf-new-db",
                    }
                return mock_imp.migration_map

            mock_imp.import_tree.side_effect = _fake_import_tree

            args = argparse.Namespace(
                project_id="p1",
                group_id="g1",
                env="prod",
                phase="pre",
                apply=True,
                refresh_delta=True,
                no_notion_mark=True,
                strict_db_query=False,
                since="2026-12-19T00:00:00+00:00",
                allow_old_since=True,
            )
            with patch.dict(os.environ, {"NOTION_TOKEN": "tok", "CONFLUENCE_URL": "https://x"}, clear=False), \
                 patch.object(proj_cli, "find_notion_api_updates_since", return_value=api_delta), \
                 patch.object(proj_cli, "NotionExtractor", return_value=mock_ext), \
                 patch("src.importer.ConfluenceImporter", return_value=mock_imp), \
                 patch.object(proj_cli, "update_group_fields"), \
                 patch.object(proj_cli, "_resolve_env_space_and_parent", return_value=("SP", "", "")):
                rc = proj_cli._run_via_api(args, tmp, {}, {"group_id": "g1", "phase_status": ""}, paths, phase="pre")

            self.assertEqual(rc, 0)
            self.assertEqual(captured_parent_ids, ["conf-owner-77"])

    def test_via_api_modified_page_updates_existing_registry_id_in_place_without_creating_duplicate(self):
        import argparse
        import project as proj_cli
        from src.delta_planner import ApiDeltaResult, save_snapshot
        from src.registry import save_registry_file

        mod_id = _mk_uuid("a")
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = os.path.join(tmp, "runs")
            os.makedirs(runs_dir, exist_ok=True)
            reg_path = os.path.join(tmp, "registry.json")
            snap_path = os.path.join(tmp, "snapshot.json")
            save_registry_file(
                reg_path,
                {
                    "version": 1,
                    "nodes": {
                        mod_id: {
                            "confluence_id": "conf-existing-55",
                            "title": "ExistingPage [aaaaaaaa]",
                            "node_type": "page",
                            "url": "https://x/spaces/SP/pages/conf-existing-55",
                        }
                    },
                },
            )
            save_snapshot(
                snap_path,
                {"version": 1, "captured_at": "2026-12-20T00:00:00+00:00", "nodes": {mod_id: {"notion_id": mod_id, "node_type": "page"}}},
            )
            paths = {
                "registry": reg_path,
                "checkpoint": os.path.join(tmp, "cp.json"),  # checkpoint には未登録（別バッチ移行済想定）
                "snapshot": snap_path,
                "notion_marked": os.path.join(tmp, "marked.json"),
                "runs_dir": runs_dir,
                "api_delta_cache": os.path.join(runs_dir, "cache.json"),
                "new_db_triage": os.path.join(tmp, "triage", "g1_new_db_triage.csv"),
            }
            api_delta = ApiDeltaResult(
                since_iso="2026-12-19T00:00:00.000Z",
                modified_page_ids=[mod_id],
            )
            p_node = _mk_page(
                mod_id,
                "ExistingPage",
                blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "UPDATED TEXT", "annotations": {}}]}}],
            )
            mock_ext = MagicMock()
            mock_ext.extract_single_page.return_value = p_node
            from src.importer import ConfluenceImporter

            real_imp = ConfluenceImporter(
                url="https://x",
                username="u",
                token="t",
                space_key="SP",
                page_workers=2,
            )
            real_imp.client = MagicMock()
            real_imp.client.web_url = "https://x"
            real_imp.client.get_page_by_id.return_value = {
                "id": "conf-existing-55",
                "title": "ExistingPage [aaaaaaaa]",
                "space": {"key": "SP"},
                "version": {"number": 4},
                "ancestors": [{"id": "conf-parent-10"}],
            }
            real_imp._process_attachments = MagicMock()
            real_imp._import_node_recursive = MagicMock()
            real_imp._resolve_and_update_page_links = MagicMock()
            real_imp.save_inpage_repair_candidates = MagicMock()

            args = argparse.Namespace(
                project_id="p1",
                group_id="g1",
                env="prod",
                phase="final",
                apply=True,
                refresh_delta=True,
                no_notion_mark=True,
                strict_db_query=False,
                since="2026-12-19T00:00:00+00:00",
                allow_old_since=True,
            )
            with patch.dict(os.environ, {"NOTION_TOKEN": "tok", "CONFLUENCE_URL": "https://x"}, clear=False), \
                 patch.object(proj_cli, "find_notion_api_updates_since", return_value=api_delta), \
                 patch.object(proj_cli, "NotionExtractor", return_value=mock_ext), \
                 patch("src.importer.ConfluenceImporter", return_value=real_imp), \
                 patch.object(proj_cli, "update_group_fields"), \
                 patch.object(proj_cli, "_resolve_env_space_and_parent", return_value=("SP", "conf-root", "")):
                rc = proj_cli._run_via_api(args, tmp, {}, {"group_id": "g1", "phase_status": ""}, paths, phase="final")

            self.assertEqual(rc, 0)
            real_imp._import_node_recursive.assert_not_called()
            real_imp._process_attachments.assert_called_once_with(p_node.blocks, "conf-existing-55")
            real_imp.client.update_page.assert_called_once_with(
                page_id="conf-existing-55",
                space_key="SP",
                title="ExistingPage [aaaaaaaa]",
                body="<p>UPDATED TEXT</p>",
                current_version=4,
                parent_id="conf-parent-10",
            )

    def test_sync_db_row_bodies_updates_individual_and_rem_sub_in_place(self):
        from src.delta_planner import sync_db_row_bodies_for_delta

        db_id = _mk_uuid("d")
        row_id = _mk_uuid("2")
        rem_id = _mk_uuid("6")
        db_node = _mk_page(db_id, "IndDB", node_type="database")
        rem_page = _mk_page(rem_id, "ChildPage", node_type="page", blocks=[{"type": "paragraph"}])
        row_page = _mk_page(row_id, "RowA", node_type="database_row", blocks=[{"type": "paragraph"}])
        row_page.blocks.append({"type": "child_page", "id": rem_id, "child_page": {"title": "ChildPage"}})

        reg_nodes = {
            db_id: {"confluence_id": "conf-db", "title": "IndDB", "node_type": "database"},
            row_id: {"confluence_id": "conf-row-22", "title": "RowA [22222222]", "node_type": "database_row", "url": "https://x/spaces/SP/pages/conf-row-22"},
            rem_id: {"confluence_id": "conf-rem-66", "title": "ChildPage [66666666]", "node_type": "page", "url": "https://x/spaces/SP/pages/conf-rem-66"},
        }
        ext = MagicMock()
        ext.extract_single_page.return_value = row_page
        ext.extract_tree.return_value = rem_page
        imp = MagicMock()
        imp.client = MagicMock()
        imp.client.web_url = "https://x"
        imp.client.get_page_by_id.side_effect = lambda pid, expand="": {
            "id": pid,
            "title": "RowA [22222222]" if pid == "conf-row-22" else "ChildPage [66666666]",
            "space": {"key": "SP"},
            "version": {"number": 2},
            "ancestors": [{"id": "conf-par"}],
        }
        conv = MagicMock()
        conv.blocks_to_storage_format.return_value = "<p>updated</p>"

        st = sync_db_row_bodies_for_delta(
            extractor=ext,
            importer=imp,
            converter=conv,
            db_id=db_id,
            db_node=db_node,
            changed_row_ids=[row_id],
            reg_nodes=reg_nodes,
            space_key="SP",
            db_conf_id="conf-db",
            db_url="https://x/db",
            triage_mode="individual",
        )
        self.assertEqual(st["individual_synced"], 1)
        imp._import_node_recursive.assert_not_called()
        updated_ids = [c.kwargs["page_id"] for c in imp.client.update_page.call_args_list]
        self.assertEqual(updated_ids, ["conf-row-22", "conf-rem-66"])

    @patch("src.delta_planner.requests.put")
    @patch("src.delta_planner.requests.get")
    def test_apply_database_row_level_delta_rejects_duplicate_row_title(self, mock_get, mock_put):
        from src.converter import NotionToConfluenceConverter
        from src.delta_planner import DatabaseRowDelta

        r1_id = _mk_uuid("1")
        db_node = _mk_page(
            _mk_uuid("d"),
            "DupTitleDB",
            node_type="database",
            properties={"schema": {"Name": {"type": "title"}}},
            children=[_mk_page(r1_id, "SameName", node_type="database_row", properties={"Name": {"type": "title", "value": "SameName"}})],
        )
        client = MagicMock()
        client._database_put_unsupported = False
        client._db_put_base_url = "https://example.atlassian.net/wiki"
        client._db_put_auth = ("u", "t")
        client.get_database_fields.return_value = [{"name": "Name", "type": "text"}]
        client.get_database_entries.return_value = [
            {"values": {"Name": {"plain": "SameName"}}},
            {"values": {"Name": {"plain": "SameName"}}},
        ]
        mock_get.return_value = SimpleNamespace(ok=True, status_code=200, json=lambda: {"version": {"number": 1}})
        rd = DatabaseRowDelta(db_id=_mk_uuid("d"), db_title="DupTitleDB", modified_row_ids=[r1_id])

        ok, info = apply_database_row_level_delta(client, NotionToConfluenceConverter(), db_node, "db-1", rd)
        self.assertFalse(ok)
        self.assertIn("duplicate_row_title_ambiguous:SameName", info["reason"])
        mock_put.assert_not_called()

    def test_generate_delta_transfer_report_markdown_prioritizes_manual_actions(self):
        from src.delta_planner import generate_delta_transfer_report_markdown, save_delta_transfer_report

        md_zero = generate_delta_transfer_report_markdown(
            project_id="p1",
            group_id="g1",
            env="prod",
            phase="final",
            mode="via-api",
        )
        self.assertIn("手動操作が必要な項目はありません", md_zero)
        self.assertIn("**0 件**", md_zero)

        md = generate_delta_transfer_report_markdown(
            project_id="p1",
            group_id="g1",
            env="prod",
            phase="final",
            mode="via-api",
            since_iso="2026-12-20T00:00:00.000Z",
            elapsed_sec=12.3,
            manual_csv_dbs=[{
                "title": "SalesDB",
                "notion_id": _mk_uuid("1"),
                "db_url": "https://x/spaces/SP/database/111",
                "reason": "duplicate_row_title_ambiguous:RowX",
                "csv_rows": 3,
                "csv_path": "/tmp/sales_delta.csv",
                "csv_uploaded": True,
                "notice_page_id": "wrap-1",
                "redo_cmd": "python project.py redo-subtree p1 g1 --env prod --subtree-id abc --apply",
            }],
            manual_new_dbs=[{
                "title": "HugeNewDB",
                "notion_id": _mk_uuid("2"),
                "url": "https://notion.so/huge",
            }],
            top_level_items=[{
                "node_type": "page",
                "title": "OrphanPage",
                "notion_id": _mk_uuid("3"),
                "confluence_id": "999",
                "parent_notion_id": "",
            }],
            failed_items=[{"kind": "update_page", "title": "Broken", "notion_id": _mk_uuid("4"), "error": "HTTP 500"}],
            auto_applied_db_puts=[{"title": "SmallDB", "notion_id": _mk_uuid("5"), "confluence_id": "222", "added": 1, "updated": 2}],
            auto_applied_pages=[{"title": "UpdPage", "notion_id": _mk_uuid("6"), "confluence_id": "333"}],
            artifacts={"詳細ログ": "/tmp/run.log"},
        )
        # 手動対応セクションが自動反映セクションより前に配置されていること
        self.assertLess(md.index("## 手動操作が必要な項目"), md.index("## 自動反映済み一覧"))
        self.assertIn("**4 件**", md)
        self.assertIn("SalesDB", md)
        self.assertIn("/tmp/sales_delta.csv", md)
        self.assertIn("HugeNewDB", md)
        self.assertIn("OrphanPage", md)
        self.assertIn("HTTP 500", md)
        self.assertIn("SmallDB", md)
        self.assertIn("UpdPage", md)

        with tempfile.TemporaryDirectory() as tmp:
            rp = os.path.join(tmp, "report.md")
            save_delta_transfer_report(rp, md)
            with open(rp, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), md)

    def test_static_table_pass2_agg_detail_uses_page_url_and_writes_row_body(self):
        from src.importer import ConfluenceImporter

        db_id = _mk_uuid("d")
        row_id = _mk_uuid("1")
        row_node = _mk_page(
            row_id,
            "DetailRow",
            node_type="database_row",
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "ROW DETAIL BODY", "text": {"content": "ROW DETAIL BODY"}, "annotations": {}}]}}],
        )
        db_node = _mk_page(db_id, "StaticWithDetails", node_type="database", children=[row_node])
        db_node._aggregated_detail_pages = [
            {"node_id": f"{db_id}__details", "confluence_id": "agg-77", "title": "StaticWithDetails - 詳細ページ一覧", "row_ids": [row_id]}
        ]

        imp = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="u",
            token="t",
            space_key="SP",
        )
        imp.client = MagicMock()
        imp.client.web_url = "https://example.atlassian.net/wiki"
        imp.client.get_page_by_id.return_value = {"id": "agg-77", "version": {"number": 1}}
        imp.migration_map[db_id] = {
            "confluence_id": "page-static-10",
            "node_type": "page",
            "url": "https://example.atlassian.net/wiki/spaces/SP/pages/page-static-10",
            "aggregated_detail_pages": db_node._aggregated_detail_pages,
        }

        imp._update_aggregated_detail_page_pass2(db_node)

        imp.client.get_database_entries.assert_not_called()
        imp.client.update_page.assert_called_once()
        body = imp.client.update_page.call_args.kwargs["body"]
        self.assertIn("ROW DETAIL BODY", body)
        self.assertIn("/spaces/SP/pages/page-static-10", body)
        self.assertNotIn("/database/page-static-10", body)

    def test_import_tree_parallel_sub_roots_continue_on_error_and_in_place_update(self):
        import threading
        import time
        from src.importer import ConfluenceImporter

        upd_id = _mk_uuid("1")
        new_id = _mk_uuid("2")
        child_id = _mk_uuid("3")
        fail_id = _mk_uuid("4")

        upd_node = _mk_page(upd_id, "UpdPage")
        upd_node._existing_confluence_id = "conf-upd-1"
        upd_node._existing_reg_entry = {"confluence_id": "conf-upd-1", "title": "UpdPage [11111111]", "node_type": "page"}
        upd_node._overwrite_override = True

        child_node = _mk_page(child_id, "NestedChild")
        new_node = _mk_page(new_id, "NewRoot", children=[child_node])
        new_node._overwrite_override = False
        new_node._resolved_parent_id = "conf-parent-x"

        fail_node = _mk_page(fail_id, "BoomPage")
        fail_node._overwrite_override = False

        vroot = _mk_page("__via_api_delta__", "__via_api_delta__", children=[upd_node, new_node, fail_node])
        vroot._is_virtual_container = True
        vroot._parallel_sub_roots = True
        vroot._continue_on_sub_root_error = True

        imp = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="u",
            token="t",
            space_key="SP",
            page_workers=3,
        )
        imp.client = MagicMock()
        imp.client.web_url = "https://example.atlassian.net/wiki"
        imp.client.get_page_by_id.return_value = {
            "id": "conf-upd-1",
            "title": "UpdPage [11111111]",
            "space": {"key": "SP"},
            "version": {"number": 2},
            "ancestors": [{"id": "conf-parent-u"}],
        }
        imp.converter = MagicMock()
        imp.converter.blocks_to_storage_format.return_value = "<p>OK</p>"
        imp._resolve_external_and_remote_references = MagicMock()
        imp._resolve_and_update_page_links = MagicMock()
        imp._flush_pending_database_views = MagicMock(return_value=set())
        imp.resolve_pending_database_row_views = MagicMock()
        imp.resolve_pending_external_references = MagicMock()
        imp._build_incoming_links_map = MagicMock(return_value={})
        imp.save_inpage_repair_candidates = MagicMock()
        imp.save_registry = MagicMock()

        active_threads = set()
        t_lock = threading.Lock()
        seen_new_calls = []

        def _fake_import_rec(node, parent_id=None, overwrite=True, allow_sub_parallel=False, depth=0):
            with t_lock:
                active_threads.add(threading.get_ident())
            if node.id == fail_id:
                raise RuntimeError("simulated sub-root failure")
            time.sleep(0.03)
            with t_lock:
                seen_new_calls.append((node.id, parent_id, overwrite))
            imp.migration_map[node.id] = {
                "confluence_id": f"conf-{node.title}",
                "title": node.title,
                "node_type": node.node_type,
                "url": f"https://example.atlassian.net/wiki/spaces/SP/pages/conf-{node.title}",
            }
            return f"conf-{node.title}"

        imp._import_node_recursive = MagicMock(side_effect=_fake_import_rec)

        result = imp.import_tree(vroot, parent_id="conf-default", overwrite=False)

        self.assertIn(upd_id, result)
        self.assertEqual(result[upd_id]["confluence_id"], "conf-upd-1")
        self.assertIn(new_id, result)
        self.assertEqual(seen_new_calls, [(new_id, "conf-parent-x", False)])
        self.assertEqual(len(imp.pass1_errors), 1)
        self.assertEqual(imp.pass1_errors[0]["node_id"], fail_id)
        self.assertIn("simulated sub-root failure", imp.pass1_errors[0]["error"])
        imp.client.update_page.assert_called_once_with(
            page_id="conf-upd-1",
            space_key="SP",
            title="UpdPage [11111111]",
            body="<p>OK</p>",
            current_version=2,
            parent_id="conf-parent-u",
        )
        imp._resolve_and_update_page_links.assert_called_once()
        imp.save_registry.assert_called_once()

    def test_continue_on_sub_root_error_contains_nested_child_failure_without_halting(self):
        import time
        from src.cancellation import CancellationManager
        from src.importer import ConfluenceImporter
        from src.telemetry import SanitizedTelemetry

        parent_a_id = _mk_uuid("a")
        child_fail_id = _mk_uuid("b")
        ok_b_id = _mk_uuid("c")

        child_fail = _mk_page(child_fail_id, "FailingChild")
        parent_a = _mk_page(parent_a_id, "ParentA", children=[child_fail])
        parent_a._existing_confluence_id = "conf-pa"
        parent_a._existing_reg_entry = {"confluence_id": "conf-pa", "title": "ParentA", "node_type": "page"}
        ok_b = _mk_page(ok_b_id, "SiblingOK")

        vroot = _mk_page("__via_api_delta__", "__via_api_delta__", children=[parent_a, ok_b])
        vroot._is_virtual_container = True
        vroot._parallel_sub_roots = True
        vroot._continue_on_sub_root_error = True

        cm = CancellationManager()
        tel = SanitizedTelemetry()
        imp = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="u",
            token="t",
            space_key="SP",
            cancel_manager=cm,
            telemetry=tel,
            page_workers=3,
        )
        imp.client = MagicMock()
        imp.client.web_url = "https://example.atlassian.net/wiki"
        imp.client.get_page_by_id.return_value = {
            "id": "conf-pa",
            "title": "ParentA",
            "space": {"key": "SP"},
            "version": {"number": 1},
            "ancestors": [{"id": "conf-root"}],
        }
        imp._resolve_external_and_remote_references = MagicMock()
        imp._resolve_and_update_page_links = MagicMock()
        imp._flush_pending_database_views = MagicMock(return_value=set())
        imp.resolve_pending_database_row_views = MagicMock()
        imp.resolve_pending_external_references = MagicMock()
        imp._build_incoming_links_map = MagicMock(return_value={})
        imp.save_inpage_repair_candidates = MagicMock()
        imp.save_registry = MagicMock()

        def _fake_rec(node, parent_id=None, overwrite=True, allow_sub_parallel=False, depth=0):
            if node.id == child_fail_id:
                raise RuntimeError("nested child boom")
            time.sleep(0.03)
            imp.migration_map[node.id] = {
                "confluence_id": "conf-ok-b",
                "title": node.title,
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP/pages/conf-ok-b",
            }
            return "conf-ok-b"

        imp._import_node_recursive = MagicMock(side_effect=_fake_rec)

        result = imp.import_tree(vroot, parent_id="conf-root", overwrite=False)

        self.assertFalse(cm.is_cancelled)
        self.assertIn(ok_b_id, result)
        self.assertEqual(len(imp.pass1_errors), 1)
        self.assertEqual(imp.pass1_errors[0]["node_id"], child_fail_id)
        self.assertIn("nested child boom", imp.pass1_errors[0]["error"])
        self.assertTrue(tel.errors)
        self.assertNotEqual(tel.errors[0]["error_type"], "str")
        self.assertEqual(tel.errors[0]["error_type"], "RuntimeError")
        imp._resolve_and_update_page_links.assert_called_once()

    def test_import_or_update_sub_root_resets_converter_tls_and_records_pass1_hash(self):
        from src.importer import ConfluenceImporter

        nid = _mk_uuid("5")
        heading_bid = _mk_uuid("9")
        sub_root = _mk_page(
            nid,
            "FreshPage",
            blocks=[
                {
                    "id": heading_bid,
                    "type": "heading_2",
                    "heading_2": {"rich_text": [{"type": "text", "plain_text": "ActualHeading", "text": {"content": "ActualHeading"}, "annotations": {}}]},
                },
                {
                    "id": _mk_uuid("8"),
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [
                            {
                                "type": "text",
                                "plain_text": "Jump",
                                "text": {"content": "Jump", "link": {"url": f"#{heading_bid}"}},
                                "href": f"#{heading_bid}",
                                "annotations": {},
                            }
                        ]
                    },
                },
            ],
        )
        sub_root._existing_confluence_id = "conf-fresh-5"
        sub_root._existing_reg_entry = {"confluence_id": "conf-fresh-5", "title": "FreshPage", "node_type": "page"}

        imp = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="u",
            token="t",
            space_key="SP",
        )
        imp.client = MagicMock()
        imp.client.web_url = "https://example.atlassian.net/wiki"
        imp.client.get_page_by_id.return_value = {
            "id": "conf-fresh-5",
            "title": "FreshPage",
            "space": {"key": "OTHER_SP"},
            "version": {"number": 3},
            "ancestors": [{"id": "conf-parent-5"}],
        }
        # 前ページ処理の残留 TLS 状態を意図的に注入
        imp.converter.current_page_headings = {"StaleHeading"}
        imp.converter.current_page_block_anchors = {"stale-bid": "StaleHeading"}
        imp.converter.referenced_anchors = {"StaleHeading"}
        imp.converter._unresolved_seq = 99

        cid = imp._import_or_update_sub_root(sub_root, parent_id="conf-root", overwrite=True)

        self.assertEqual(cid, "conf-fresh-5")
        self.assertNotIn("StaleHeading", imp.converter.current_page_headings)
        self.assertIn("ActualHeading", imp.converter.current_page_headings)
        self.assertIn(nid, imp._pass1_body_hashes)
        self.assertEqual(imp.migration_map[nid]["space_key"], "OTHER_SP")
        self.assertEqual(imp.converter._unresolved_seq, 0)
        imp.client.update_page.assert_called_once()
        self.assertEqual(imp.client.update_page.call_args.kwargs["space_key"], "OTHER_SP")

    def test_converter_unresolved_seq_is_thread_local(self):
        import threading
        from src.converter import NotionToConfluenceConverter

        conv = NotionToConfluenceConverter()
        conv.emit_unresolved_markers = True
        barrier = threading.Barrier(2)
        results = {}
        err_box = []

        def _worker(tag: str, page_id: str):
            try:
                conv.current_node_id = page_id
                conv.current_page_title = f"Page-{tag}"
                conv._unresolved_seq = 0
                barrier.wait(timeout=2.0)
                ids = []
                for idx in range(5):
                    conv._unresolved_seq += 0  # property access smoke check
                    mid = conv._make_unresolved_marker_id("page", f"target-{idx}")
                    ids.append(mid)
                    if idx == 1:
                        barrier.wait(timeout=2.0)
                results[tag] = ids
            except Exception as e:
                err_box.append(e)

        t1 = threading.Thread(target=_worker, args=("A", _mk_uuid("1")))
        t2 = threading.Thread(target=_worker, args=("B", _mk_uuid("2")))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        self.assertEqual(err_box, [])
        all_ids = results["A"] + results["B"]
        self.assertEqual(len(all_ids), 10)
        self.assertEqual(len(set(all_ids)), 10)

    def test_notion_rate_limiter_cooldown_and_extractor_close_and_delta_session_cleanup(self):
        from src.extractor import NotionExtractor, NotionRateLimiter
        from src.delta_planner import find_notion_api_updates_since

        rl = NotionRateLimiter(min_interval=0.05)
        with patch("src.extractor.time.monotonic", return_value=100.0):
            rl.record_rate_limit(5.0)
            self.assertGreaterEqual(rl._next_allowed_ts, 105.0)

        ext = NotionExtractor("tok", rate_limiter=rl)
        ext.notion = MagicMock()
        ext._views_session = MagicMock()
        vs = ext._views_session
        ext.close()
        ext.notion.close.assert_called_once()
        vs.close.assert_called_once()
        self.assertIsNone(ext._views_session)

        # delta_planner: セッションが finally でクローズされ、429 時に共有クールダウンされること
        created_sessions = []

        class _FakeResp:
            def __init__(self, status_code, payload, headers=None):
                self.status_code = status_code
                self.ok = 200 <= status_code < 300
                self._payload = payload
                self.headers = headers or {}
                self.text = ""

            def json(self):
                return self._payload

        class _FakeSession:
            def __init__(self):
                self.closed = False
                self.calls = 0
                created_sessions.append(self)

            def post(self, url, headers=None, json=None, timeout=30):
                self.calls += 1
                if self.calls == 1:
                    return _FakeResp(429, {}, headers={"Retry-After": "2"})
                return _FakeResp(200, {"results": [], "has_more": False})

            def close(self):
                self.closed = True

        with patch("src.delta_planner.requests.Session", _FakeSession), \
             patch("src.delta_planner.time.sleep") as mock_sleep:
            find_notion_api_updates_since(
                "tok",
                since_iso="2026-12-01T00:00:00Z",
                prev_snapshot={"nodes": {}},
                rate_limit_delay=0.05,
            )
        self.assertTrue(created_sessions)
        self.assertTrue(all(s.closed for s in created_sessions))
        self.assertTrue(mock_sleep.called)

    def test_sync_db_row_bodies_registers_nested_db_and_skips_manual_or_existing_db(self):
        from src.delta_planner import sync_db_row_bodies_for_delta

        db_id = _mk_uuid("d")
        row_id = _mk_uuid("1")
        new_child_db_id = _mk_uuid("2")
        manual_db_id = _mk_uuid("3")
        existing_db_id = _mk_uuid("4")
        wrapper_child_id = _mk_uuid("5")

        new_child_db = _mk_page(new_child_db_id, "AutoNestedDB", node_type="database")
        manual_db = _mk_page(manual_db_id, "ManualNestedDB", node_type="database")
        existing_db = _mk_page(existing_db_id, "ExistingNestedDB", node_type="database")
        wrapper_child = _mk_page(
            wrapper_child_id,
            "RowChildPage",
            node_type="page",
            blocks=[{"type": "paragraph"}],
            children=[new_child_db, manual_db, existing_db],
        )
        row_page = _mk_page(
            row_id,
            "RowWithDBs",
            node_type="database_row",
            blocks=[
                {"type": "paragraph"},
                {"type": "child_page", "id": wrapper_child_id, "child_page": {"title": "RowChildPage"}},
            ],
        )
        db_node = _mk_page(db_id, "ParentDB", node_type="database")

        reg_nodes = {
            db_id: {"confluence_id": "conf-parent-db", "node_type": "database"},
            row_id: {"confluence_id": "conf-row-1", "title": "RowWithDBs", "node_type": "database_row"},
            existing_db_id: {"confluence_id": "conf-existing-db", "title": "ExistingNestedDB", "node_type": "database"},
        }

        mock_ext = MagicMock()
        mock_ext.extract_single_page.return_value = row_page
        mock_ext.extract_tree.return_value = wrapper_child

        mock_imp = MagicMock()
        mock_imp.migration_map = {}
        mock_imp.client.web_url = "https://example.atlassian.net/wiki"
        mock_imp.client.get_page_by_id.return_value = {
            "id": "conf-row-1",
            "title": "RowWithDBs",
            "space": {"key": "SP"},
            "version": {"number": 2},
            "ancestors": [{"id": "conf-parent-db"}],
        }
        mock_imp.converter.blocks_to_storage_format.return_value = "<p>ROW</p>"

        def _fake_imp_rec(node, **kw):
            # manual DB と既存 DB はすでに剪定されていること
            child_ids = {c.id for c in (getattr(node, "children", None) or [])}
            self.assertIn(new_child_db_id, child_ids)
            self.assertNotIn(manual_db_id, child_ids)
            self.assertNotIn(existing_db_id, child_ids)
            mock_imp.migration_map[node.id] = {
                "confluence_id": "conf-wrap-5",
                "title": node.title,
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP/pages/conf-wrap-5",
            }
            mock_imp.migration_map[new_child_db_id] = {
                "confluence_id": "conf-new-nested-db",
                "title": "AutoNestedDB",
                "node_type": "database",
                "url": "https://example.atlassian.net/wiki/spaces/SP/database/conf-new-nested-db",
            }
            return "conf-wrap-5"

        mock_imp._import_node_recursive.side_effect = _fake_imp_rec

        st = sync_db_row_bodies_for_delta(
            extractor=mock_ext,
            importer=mock_imp,
            converter=mock_imp.converter,
            db_id=db_id,
            db_node=db_node,
            changed_row_ids=[row_id],
            reg_nodes=reg_nodes,
            space_key="SP",
            db_conf_id="conf-parent-db",
            db_url="https://example.atlassian.net/wiki/spaces/SP/database/conf-parent-db",
            triage_mode="individual",
            manual_skip_db_ids={manual_db_id},
        )

        self.assertGreaterEqual(st["nested_registered"], 2)
        self.assertEqual(reg_nodes[new_child_db_id]["confluence_id"], "conf-new-nested-db")
        self.assertEqual(reg_nodes[wrapper_child_id]["confluence_id"], "conf-wrap-5")
        self.assertNotIn(manual_db_id, reg_nodes)
        self.assertEqual(reg_nodes[existing_db_id]["confluence_id"], "conf-existing-db")

    def test_via_api_prunes_nested_duplicate_manual_and_registered_dbs_before_import_tree(self):
        import argparse
        import project as proj_cli
        from src.delta_planner import ApiDeltaResult, save_snapshot
        from src.registry import save_registry_file

        parent_id = _mk_uuid("1")
        parent_db_id = _mk_uuid("a")
        dup_child_db_id = _mk_uuid("b")
        manual_child_db_id = _mk_uuid("c")
        reg_child_db_id = _mk_uuid("e")
        row_id = _mk_uuid("2")

        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = os.path.join(tmp, "runs")
            triage_dir = os.path.join(tmp, "triage")
            os.makedirs(runs_dir, exist_ok=True)
            os.makedirs(triage_dir, exist_ok=True)
            reg_path = os.path.join(tmp, "registry.json")
            snap_path = os.path.join(tmp, "snapshot.json")
            save_registry_file(
                reg_path,
                {
                    "version": 1,
                    "nodes": {
                        parent_id: {"confluence_id": "conf-parent", "title": "Parent", "node_type": "page", "url": "https://x/p"},
                        reg_child_db_id: {"confluence_id": "conf-reg-db", "title": "RegDB", "node_type": "database", "url": "https://x/d"},
                    },
                },
            )
            save_snapshot(snap_path, {"version": 1, "captured_at": "2026-12-20T00:00:00+00:00", "nodes": {parent_id: {"notion_id": parent_id, "node_type": "page"}}})
            new_triage = os.path.join(triage_dir, "g1_new_db_triage.csv")
            with open(new_triage, "w", encoding="utf-8", newline="") as f:
                f.write("db_id,db_title,parent_notion_id,total_rows,col_count,has_relation,has_rich_views,embedded_view_count,migration_mode,recommendation,url\n")
                f.write(f"{parent_db_id},ParentDB,{parent_id},1,2,false,false,0,static_table,,\n")
                f.write(f"{dup_child_db_id},DupChildDB,{parent_id},1,2,false,false,0,static_table,,\n")
                f.write(f"{manual_child_db_id},ManualChildDB,{parent_id},101,5,true,false,0,manual,,\n")
            paths = {
                "registry": reg_path,
                "checkpoint": os.path.join(tmp, "cp.json"),
                "snapshot": snap_path,
                "notion_marked": os.path.join(tmp, "marked.json"),
                "runs_dir": runs_dir,
                "api_delta_cache": os.path.join(runs_dir, "cache.json"),
                "new_db_triage": new_triage,
            }
            api_delta = ApiDeltaResult(
                since_iso="2026-12-19T00:00:00.000Z",
                new_databases=[
                    {"notion_id": parent_db_id, "title": "ParentDB", "parent_notion_id": parent_id, "url": "https://n/pa"},
                    {"notion_id": dup_child_db_id, "title": "DupChildDB", "parent_notion_id": parent_id, "url": "https://n/dup"},
                    {"notion_id": manual_child_db_id, "title": "ManualChildDB", "parent_notion_id": parent_id, "url": "https://n/man"},
                ],
            )
            nested_row = _mk_page(
                row_id,
                "Row1",
                node_type="database_row",
                children=[
                    _mk_page(dup_child_db_id, "DupChildDB", node_type="database"),
                    _mk_page(manual_child_db_id, "ManualChildDB", node_type="database"),
                    _mk_page(reg_child_db_id, "RegDB", node_type="database"),
                ],
            )
            parent_db_node = _mk_page(parent_db_id, "ParentDB", node_type="database", children=[nested_row])
            dup_db_node = _mk_page(dup_child_db_id, "DupChildDB", node_type="database")

            mock_ext = MagicMock()
            mock_ext._extract_database.side_effect = (
                lambda uid: parent_db_node if uid.replace("-", "") == parent_db_id else dup_db_node
            )
            mock_imp = MagicMock()
            mock_imp.migration_map = {}
            mock_imp.external_migration_map = {}
            mock_imp.db_mode_overrides = {}
            mock_imp.pass1_errors = []
            mock_imp.pass2_errors = []
            seen_vroot = []

            def _fake_import_tree(vroot, parent_id=None, overwrite=False):
                seen_vroot.append(vroot)
                for sr in vroot.children:
                    mock_imp.migration_map[sr.id] = {
                        "confluence_id": f"conf-{sr.title}",
                        "title": sr.title,
                        "node_type": "page",
                        "url": f"https://x/spaces/SP/pages/conf-{sr.title}",
                    }
                return mock_imp.migration_map

            mock_imp.import_tree.side_effect = _fake_import_tree
            args = argparse.Namespace(
                project_id="p1",
                group_id="g1",
                env="prod",
                phase="pre",
                apply=True,
                refresh_delta=True,
                no_notion_mark=True,
                strict_db_query=False,
                since="2026-12-19T00:00:00+00:00",
                allow_old_since=True,
            )
            with patch.dict(os.environ, {"NOTION_TOKEN": "tok", "CONFLUENCE_URL": "https://x"}, clear=False), \
                 patch.object(proj_cli, "find_notion_api_updates_since", return_value=api_delta), \
                 patch.object(proj_cli, "NotionExtractor", return_value=mock_ext), \
                 patch("src.importer.ConfluenceImporter", return_value=mock_imp), \
                 patch.object(proj_cli, "update_group_fields"), \
                 patch.object(proj_cli, "_resolve_env_space_and_parent", return_value=("SP", "conf-root", "")):
                rc = proj_cli._run_via_api(args, tmp, {}, {"group_id": "g1", "phase_status": ""}, paths, phase="pre")

            self.assertEqual(rc, 0)
            self.assertEqual(len(seen_vroot), 1)
            self.assertEqual([c.id for c in nested_row.children], [])
            top_ids = {c.id.replace("-", "") for c in seen_vroot[0].children}
            self.assertEqual(top_ids, {parent_db_id, dup_child_db_id})

    def test_hydrate_missing_attachments_429_does_not_raise_nameerror(self):
        from src.delta_planner import hydrate_missing_attachments_via_api

        blk_id = _mk_uuid("b")
        node = _mk_page(
            _mk_uuid("1"),
            "AttPage",
            blocks=[{"id": blk_id, "type": "image", "image": {"type": "file", "file": {"url": "x"}}, "_attachment_missing_in_zip": True}],
        )
        r429 = MagicMock(status_code=429, ok=False, headers={"Retry-After": "1"})
        r_blk = MagicMock(
            status_code=200,
            ok=True,
            headers={},
            json=lambda: {"type": "image", "image": {"file": {"url": "https://s3.example/img.png"}}},
        )
        r_bin = MagicMock(status_code=200, ok=True, headers={}, content=b"PNGDATA")

        with patch("src.delta_planner.requests.get", side_effect=[r429, r_blk, r_bin]), \
             patch("src.delta_planner.time.sleep"):
            st = hydrate_missing_attachments_via_api(node, "tok")
        self.assertEqual(st["hydrated"], 1)
        self.assertEqual(st["failed"], 0)
        self.assertEqual(node.blocks[0]["_attachment_bytes"], b"PNGDATA")

    def test_apply_zip_db_delta_passes_extra_anchor_marks_empty_and_skips_native_csv_for_static_table(self):
        from src.delta_planner import DatabaseRowDelta, apply_zip_db_delta_without_recreate

        db_id = _mk_uuid("d")
        row_id = _mk_uuid("1")
        row_node = _mk_page(
            row_id,
            "RenamedRow",
            node_type="database_row",
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "BODY", "text": {"content": "BODY"}, "annotations": {}}]}}],
        )
        db_node = _mk_page(db_id, "MyDB", node_type="database", children=[row_node])
        rd = DatabaseRowDelta(db_id=db_id, db_title="MyDB", modified_row_ids=[row_id])

        # 1) aggregated: 新規aggページ作成時に mark_page_attachments_empty が呼ばれ、旧アンカーが渡される
        client = MagicMock()
        client.web_url = "https://x"
        client.create_page.return_value = {"id": "agg-new-1", "_links": {"webui": "/spaces/SP/pages/agg-new-1"}}
        client.get_page_by_id.return_value = {"id": "agg-new-1", "title": "MyDB - 詳細ページ一覧", "space": {"key": "SP"}, "version": {"number": 1}, "body": {"storage": {"value": ""}}}
        conv = MagicMock()
        conv.generate_aggregated_database_details_html.return_value = "<p>ROW</p>"
        conv.generate_database_static_table_html.return_value = "<table><tr><td>Row1</td></tr></table>"
        conv.generate_database_csv.return_value = "a,b\n1,2\n"
        reg_nodes = {
            db_id: {"confluence_id": "conf-db-1", "title": "MyDB", "node_type": "database"},
            row_id: {"confluence_id": "agg-new-1", "title": "OldRowName", "aggregated_anchor": "row-old-anchor"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            with patch("src.delta_planner.upsert_aggregated_detail_page_sections", return_value=(True, {"replaced": 1, "appended": 0})) as mock_upsert:
                # 1a: static_table ではネイティブDB向け差分CSVアップロードがスキップされる
                st_static = apply_zip_db_delta_without_recreate(
                    client=client,
                    importer=MagicMock(),
                    converter=conv,
                    db_node=db_node,
                    db_conf_id="page-static-1",
                    db_url="https://x/spaces/SP/pages/page-static-1",
                    row_delta=rd,
                    plan=None,
                    reg_nodes={
                        db_id: {"confluence_id": "page-static-1", "title": "MyDB", "node_type": "page"},
                        row_id: {"confluence_id": "agg-new-1", "title": "OldRowName", "aggregated_anchor": "row-old-anchor"},
                    },
                    space_key="SP",
                    target_notice_page_id="page-static-1",
                    triage_mode="static_table",
                    reports_dir=tmp,
                )
                self.assertTrue(st_static["skipped_native_csv_for_page_db"])
                self.assertTrue(st_static["static_table_updated"])
                self.assertEqual(mock_upsert.call_args.kwargs["extra_anchor_by_row_id"].get(row_id), "row-old-anchor")
                client.upload_attachment.assert_not_called()

                # 1b: 新規aggページ作成時に mark_page_attachments_empty が呼ばれる
                apply_zip_db_delta_without_recreate(
                    client=client,
                    importer=MagicMock(),
                    converter=conv,
                    db_node=db_node,
                    db_conf_id="conf-db-1",
                    db_url="https://x/spaces/SP/database/conf-db-1",
                    row_delta=rd,
                    plan=None,
                    reg_nodes={db_id: {"confluence_id": "conf-db-1", "title": "MyDB", "node_type": "database"}},
                    space_key="SP",
                    target_notice_page_id="wrap-1",
                    triage_mode="aggregated",
                    reports_dir=tmp,
                )
                client.mark_page_attachments_empty.assert_called_once_with("agg-new-1")

    def test_build_merged_db_triage_csv_and_build_migrate_cli_args_override(self):
        from src.delta_planner import build_merged_db_triage_csv
        from src.db_triage import load_db_triage_config
        from src.project_manager import build_migrate_cli_args

        base_id = _mk_uuid("1")
        new_static_id = _mk_uuid("2")
        new_skip_id = _mk_uuid("3")
        new_manual_id = _mk_uuid("4")
        with tempfile.TemporaryDirectory() as tmp:
            base_csv = os.path.join(tmp, "base.csv")
            merged_csv = os.path.join(tmp, "merged.csv")
            with open(base_csv, "w", encoding="utf-8", newline="") as f:
                f.write("db_id,db_title,migration_mode,consolidate_target\n")
                f.write(f"{base_id},BaseDB,aggregated,\n")
            build_merged_db_triage_csv(
                base_csv,
                {new_static_id: "static_table", new_skip_id: "skip", new_manual_id: "manual"},
                merged_csv,
            )
            overrides, _ = load_db_triage_config(merged_csv)
            self.assertEqual(overrides[base_id], "aggregated")
            self.assertEqual(overrides[new_static_id], "static_table")
            self.assertEqual(overrides[new_skip_id], "skip")
            self.assertNotIn(new_manual_id, overrides)

            proj_dir = init_project("p_merge", base_dir=tmp, prod_space_key="PROD", prod_parent_id="999")
            add_group(proj_dir, group_id="g1", group_name="G1", source_type="zip_file", pre_source_path=os.path.join(tmp, "a.zip"))
            cli_args = build_migrate_cli_args(
                project_dir=proj_dir,
                group_id="g1",
                env="prod",
                phase="pre",
                override_triage_csv=merged_csv,
            )
            idx = cli_args.index("--import-db-triage")
            self.assertEqual(cli_args[idx + 1], merged_csv)

    def test_zip_delta_run_generates_new_db_triage_and_merges_modes(self):
        from src.delta_planner import load_new_db_triage_modes, save_snapshot
        from src.db_triage import load_db_triage_config
        from src.registry import save_registry_file

        old_page_id = _mk_uuid("1")
        simple_db_id = _mk_uuid("2")
        manual_db_id = _mk_uuid("3")
        with tempfile.TemporaryDirectory() as tmp:
            fake_zip = os.path.join(tmp, "final.zip")
            with open(fake_zip, "wb") as f:
                f.write(b"PK")
            proj_dir = init_project("p_zip_tr", base_dir=tmp, prod_space_key="PROD", prod_parent_id="999")
            add_group(
                proj_dir,
                group_id="g1",
                group_name="G1",
                source_type="zip_file",
                pre_source_path=fake_zip,
                final_source_path=fake_zip,
            )
            paths = get_env_paths(proj_dir, "prod", "g1")
            save_registry_file(
                paths["registry"],
                {"version": 1, "nodes": {old_page_id: {"confluence_id": "conf-old", "title": "Old", "node_type": "page"}}},
            )
            save_snapshot(
                paths["snapshot"],
                {"version": 1, "captured_at": "2026-12-20T00:00:00Z", "nodes": {old_page_id: {"notion_id": old_page_id, "node_type": "page", "content_hash": "h1"}}},
            )
            simple_db = _mk_page(
                simple_db_id,
                "SimpleZipDB",
                node_type="database",
                properties={"schema": {"Title": {"type": "title"}, "Note": {"type": "rich_text"}}},
                children=[_mk_page(_mk_uuid("a"), "R1", node_type="database_row")],
            )
            manual_db = _mk_page(
                manual_db_id,
                "RelZipDB",
                node_type="database",
                properties={"schema": {"Title": {"type": "title"}, "Rel": {"type": "relation"}}},
                children=[_mk_page(_mk_uuid("b"), "R2", node_type="database_row")],
            )
            tree = _mk_page(old_page_id, "Old", node_type="page", children=[simple_db, manual_db])

            captured_cmd = []

            def _fake_run(cmd, *a, **kw):
                captured_cmd.append(list(cmd))
                return SimpleNamespace(returncode=0)

            with patch.object(project_cli, "_extract_group_tree", return_value=tree), \
                 patch.object(project_cli.subprocess, "run", side_effect=_fake_run):
                # 1) DRY-RUN: new_db_triage.csv が出力され、シンプルDBは static_table、relation持ちは manual
                rc1 = project_cli.main(["--base-dir", tmp, "run", "p_zip_tr", "g1", "--env", "prod", "--phase", "final"])
                self.assertEqual(rc1, 0)
                self.assertTrue(os.path.exists(paths["new_db_triage"]))
                modes = load_new_db_triage_modes(paths["new_db_triage"])
                self.assertEqual(modes[simple_db_id], "static_table")
                self.assertEqual(modes[manual_db_id], "manual")
                self.assertEqual(captured_cmd, [])

                # 2) --apply: manual DB は skip_ids.json に入り、static_table DB は merged CSV 経由で migrate.py に渡る
                rc2 = project_cli.main(["--base-dir", tmp, "run", "p_zip_tr", "g1", "--env", "prod", "--phase", "final", "--apply"])
                self.assertEqual(rc2, 0)
                self.assertEqual(len(captured_cmd), 1)
                cmd = captured_cmd[0]
                t_idx = cmd.index("--import-db-triage")
                merged_csv_path = cmd[t_idx + 1]
                merged_ov, _ = load_db_triage_config(merged_csv_path)
                self.assertEqual(merged_ov[simple_db_id], "static_table")
                self.assertNotIn(manual_db_id, merged_ov)
                s_idx = cmd.index("--skip-notion-ids-file")
                with open(cmd[s_idx + 1], "r", encoding="utf-8") as sf:
                    skipped = set(json.load(sf)["unchanged_ids"])
                self.assertIn(manual_db_id, skipped)
                self.assertNotIn(simple_db_id, skipped)

    def test_resolve_redo_target_specs_supports_confluence_id_and_suffixes(self):
        root_id = _mk_uuid("1")
        child_page_id = _mk_uuid("2")
        db_id = _mk_uuid("d")
        missing_nid = _mk_uuid("9")
        tree = _mk_page(
            root_id,
            "RootPage",
            children=[
                _mk_page(child_page_id, "ChildPage"),
                _mk_page(db_id, "MyDB", node_type="database"),
            ],
        )
        reg_nodes = {
            root_id: {"confluence_id": "1001", "title": "RootPage", "node_type": "page"},
            child_page_id: {"confluence_id": "2002", "title": "ChildPage", "node_type": "page"},
            db_id: {
                "confluence_id": "3003",
                "title": "MyDB (DB)",
                "node_type": "database",
                "wrapper_page_id": "3001",
                "aggregated_detail_page_id": "3002",
            },
            f"{db_id}__details": {"confluence_id": "3002", "title": "MyDB - 詳細ページ一覧", "node_type": "page"},
            missing_nid: {"confluence_id": "9999", "title": "AddedLater", "node_type": "page"},
        }

        # 1) 通常ページの Confluence ID
        specs1 = project_cli._resolve_redo_target_specs(tree, ["2002"], reg_nodes, "999")
        self.assertEqual([s["target_id"] for s in specs1], [child_page_id])
        self.assertEqual(specs1[0]["resolved_parent_id"], "1001")

        # 2) DB の wrapper_page_id / aggregated_detail_page_id からベース DB を逆引き
        specs2 = project_cli._resolve_redo_target_specs(tree, ["3001"], reg_nodes, "999")
        self.assertEqual([s["target_id"] for s in specs2], [db_id])
        specs3 = project_cli._resolve_redo_target_specs(tree, ["3002"], reg_nodes, "999")
        self.assertEqual([s["target_id"] for s in specs3], [db_id])

        # 3) __details サフィックス付き Notion ID からベース DB を解決
        specs4 = project_cli._resolve_redo_target_specs(tree, [f"{db_id}__details"], reg_nodes, "999")
        self.assertEqual([s["target_id"] for s in specs4], [db_id])

        # 4) レジストリに存在するが ZIP ツリーに無い Confluence ID は分かりやすいエラーを出す
        with self.assertRaises(ValueError) as ctx:
            project_cli._resolve_redo_target_specs(tree, ["9999"], reg_nodes, "999")
        self.assertIn(missing_nid, str(ctx.exception))
        self.assertIn("--phase final", str(ctx.exception))

    def test_redo_subtree_refreshes_old_to_new_ids_for_both_page_and_db_without_resolved_history(self):
        from src.registry import save_registry_file

        root_id = _mk_uuid("1")
        page_id = _mk_uuid("2")
        db_id = _mk_uuid("d")
        linker_id = _mk_uuid("5")

        linker_page = _mk_page(
            linker_id,
            "LinkerPage",
            blocks=[
                {"type": "link_to_page", "link_to_page": {"type": "page_id", "page_id": page_id}},
                {"type": "child_database", "id": db_id, "is_linked_database": True},
            ],
        )
        target_page = _mk_page(page_id, "TargetPage")
        target_db = _mk_page(db_id, "TargetDB", node_type="database")
        tree = _mk_page(root_id, "Root", children=[linker_page, target_page, target_db])

        with tempfile.TemporaryDirectory() as tmp:
            fake_zip = os.path.join(tmp, "pre.zip")
            with open(fake_zip, "wb") as f:
                f.write(b"PK")
            proj_dir = init_project("p_redo_ref", base_dir=tmp, prod_space_key="PROD", prod_parent_id="999")
            add_group(
                proj_dir,
                group_id="g1",
                group_name="G1",
                source_type="zip_file",
                pre_source_path=fake_zip,
            )
            paths = get_env_paths(proj_dir, "prod", "g1")
            save_registry_file(
                paths["registry"],
                {
                    "version": 1,
                    "nodes": {
                        root_id: {"confluence_id": "100001", "title": "Root", "node_type": "page", "url": "https://x/spaces/PROD/pages/100001"},
                        linker_id: {"confluence_id": "200002", "title": "LinkerPage", "node_type": "page", "url": "https://x/spaces/PROD/pages/200002"},
                        page_id: {"confluence_id": "300003", "title": "TargetPage", "node_type": "page", "url": "https://x/spaces/PROD/pages/300003"},
                        db_id: {"confluence_id": "400004", "title": "TargetDB", "node_type": "database", "url": "https://x/spaces/PROD/database/400004"},
                    },
                },
            )

            def _fake_subprocess(cmd, *a, **kw):
                # 再移行後のレジストリに新 ID が書き込まれた状態をシミュレート
                save_registry_file(
                    paths["registry"],
                    {
                        "version": 1,
                        "nodes": {
                            root_id: {"confluence_id": "100001", "title": "Root", "node_type": "page", "url": "https://x/spaces/PROD/pages/100001"},
                            linker_id: {"confluence_id": "200002", "title": "LinkerPage", "node_type": "page", "url": "https://x/spaces/PROD/pages/200002"},
                            page_id: {"confluence_id": "800008", "title": "TargetPage", "node_type": "page", "url": "https://x/spaces/PROD/pages/800008"},
                            db_id: {"confluence_id": "900009", "title": "TargetDB", "node_type": "database", "url": "https://x/spaces/PROD/database/900009"},
                        },
                    },
                )
                return SimpleNamespace(returncode=0)

            page_state = {
                "version": 5,
                "body": (
                    '<p><a href="https://x/spaces/PROD/pages/300003">TargetPage</a></p>'
                    '<p><a href="https://x/spaces/PROD/database/400004">TargetDB</a></p>'
                ),
            }
            mock_client = MagicMock()
            mock_client.search_pages_containing_text.return_value = ["200002"]
            mock_client.get_page_by_id.side_effect = lambda pid, expand="": {
                "id": "200002",
                "title": "LinkerPage",
                "space": {"key": "PROD"},
                "version": {"number": page_state["version"]},
                "body": {"storage": {"value": page_state["body"]}},
            }

            def _fake_update_page(page_id, space_key, title, body, current_version):
                page_state["body"] = body
                page_state["version"] = current_version + 1

            mock_client.update_page.side_effect = _fake_update_page

            env_vars = {
                "CONFLUENCE_URL": "https://x",
                "CONFLUENCE_USERNAME": "u",
                "CONFLUENCE_API_TOKEN": "t",
            }
            with patch.dict(os.environ, env_vars), \
                 patch.object(project_cli, "_extract_group_tree", return_value=tree), \
                 patch.object(project_cli, "rollback_subtree_migration", return_value={"delete_targets": [], "deleted_count": 0, "failed_deletes": [], "revert_pages_count": 0, "reverted_refs_count": 0, "cleaned_checkpoints": []}), \
                 patch.object(project_cli, "_build_nonscope_confluence_client_from_env", return_value=mock_client), \
                 patch.object(project_cli.subprocess, "run", side_effect=_fake_subprocess):
                rc = project_cli.main([
                    "--base-dir", tmp,
                    "redo-subtree", "p_redo_ref", "g1",
                    "--env", "prod",
                    "--subtree-id", page_id, db_id,
                    "--apply",
                ])

            self.assertEqual(rc, 0)
            self.assertEqual(mock_client.get_page_by_id.call_count, 1)
            self.assertEqual(mock_client.update_page.call_count, 1)
            self.assertIn("/pages/800008", page_state["body"])
            self.assertIn("/database/900009", page_state["body"])
            self.assertNotIn("300003", page_state["body"])
            self.assertNotIn("400004", page_state["body"])

            # --skip-ref-refresh 指定時は Step 4 の検索・更新を一切実行しないこと
            mock_client.reset_mock()
            with patch.dict(os.environ, env_vars), \
                 patch.object(project_cli, "_extract_group_tree", return_value=tree), \
                 patch.object(project_cli, "rollback_subtree_migration", return_value={"delete_targets": [], "deleted_count": 0, "failed_deletes": [], "revert_pages_count": 0, "reverted_refs_count": 0, "cleaned_checkpoints": []}), \
                 patch.object(project_cli, "_build_nonscope_confluence_client_from_env", return_value=mock_client), \
                 patch.object(project_cli.subprocess, "run", side_effect=_fake_subprocess):
                rc_skip = project_cli.main([
                    "--base-dir", tmp,
                    "redo-subtree", "p_redo_ref", "g1",
                    "--env", "prod",
                    "--subtree-id", page_id, db_id,
                    "--skip-ref-refresh",
                    "--apply",
                ])
            self.assertEqual(rc_skip, 0)
            mock_client.search_pages_containing_text.assert_not_called()
            mock_client.get_page_by_id.assert_not_called()
            mock_client.update_page.assert_not_called()

    def test_defer_notion_mark_and_mark_notion_cli_and_ledger_merge(self):
        from src.delta_planner import ApiDeltaResult, save_snapshot
        from src.notion_marker import NotionMigrationMarker
        from src.registry import save_registry_file

        p1 = _mk_uuid("1")
        p2 = _mk_uuid("2")
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_defer", base_dir=tmp, prod_space_key="PROD", prod_parent_id="999")
            add_group(proj_dir, group_id="g1", group_name="G1", pre_exported_at="2026-12-01T00:00:00Z")
            paths = get_env_paths(proj_dir, "prod", "g1")
            save_snapshot(
                paths["snapshot"],
                {
                    "version": 1,
                    "captured_at": "2026-12-01T01:00:00Z",
                    "nodes": {
                        p1: {"notion_id": p1, "node_type": "page", "title": "Page1", "url": "https://x/spaces/PROD/pages/101"},
                        p2: {"notion_id": p2, "node_type": "page", "title": "Page2", "url": "https://x/spaces/PROD/pages/102"},
                    },
                },
            )
            save_registry_file(paths["registry"], {"version": 1, "nodes": {}})

            # 1) --via-api --phase final --defer-notion-mark --apply: 即完了しキュー保存、mark_nodes は呼ばない
            mock_imp = MagicMock()
            mock_imp.migration_map = {}
            mock_imp.pass1_errors = []
            mock_imp.pass2_errors = []
            env_vars = {
                "NOTION_TOKEN": "tok",
                "CONFLUENCE_URL": "https://x",
                "CONFLUENCE_USERNAME": "u",
                "CONFLUENCE_API_TOKEN": "t",
            }
            with patch.dict(os.environ, env_vars), \
                 patch.object(project_cli, "find_notion_api_updates_since", return_value=ApiDeltaResult(since_iso="2026-12-01T00:00:00.000Z")), \
                 patch.object(project_cli, "NotionExtractor"), \
                 patch("src.importer.ConfluenceImporter", return_value=mock_imp), \
                 patch.object(project_cli, "NotionMigrationMarker") as mock_marker_cls:
                rc = project_cli.main([
                    "--base-dir", tmp, "run", "p_defer", "g1",
                    "--env", "prod", "--phase", "final", "--via-api", "--defer-notion-mark", "--apply",
                ])
            self.assertEqual(rc, 0)
            mock_marker_cls.assert_not_called()
            pending_path = project_cli._get_pending_notion_marks_path(paths, "g1")
            self.assertTrue(os.path.exists(pending_path))

            # 2) mark-notion DRY-RUN はキューを残す
            rc_dry = project_cli.main(["--base-dir", tmp, "mark-notion", "p_defer", "g1", "--env", "prod"])
            self.assertEqual(rc_dry, 0)
            self.assertTrue(os.path.exists(pending_path))

            # 3) mark-notion --all-pending --apply (失敗あり -> キュー保持)
            with patch.dict(os.environ, env_vars), \
                 patch.object(NotionMigrationMarker, "mark_nodes", return_value={"total": 2, "marked": 1, "skipped": 0, "failed": 1}):
                rc_fail = project_cli.main(["--base-dir", tmp, "mark-notion", "p_defer", "--env", "prod", "--all-pending", "--apply"])
            self.assertEqual(rc_fail, 1)
            self.assertTrue(os.path.exists(pending_path))

            # 4) mark-notion --all-pending --apply (全件成功 -> キュー削除)
            with patch.dict(os.environ, env_vars), \
                 patch.object(NotionMigrationMarker, "mark_nodes", return_value={"total": 2, "marked": 1, "skipped": 1, "failed": 0}) as mock_mn:
                rc_ok = project_cli.main(["--base-dir", tmp, "mark-notion", "p_defer", "--env", "prod", "--all-pending", "--apply"])
            self.assertEqual(rc_ok, 0)
            self.assertFalse(os.path.exists(pending_path))
            self.assertEqual(mock_mn.call_args.kwargs["group_id"], "g1")

            # 5) 2つの NotionMigrationMarker が別々に保存しても台帳エントリがマージされ失われない
            ledger_p = os.path.join(tmp, "ledger.json")
            m1 = NotionMigrationMarker("tok", ledger_path=ledger_p)
            m2 = NotionMigrationMarker("tok", ledger_path=ledger_p)
            m1._ledger[p1] = {"notion_id": p1, "callout_block_id": "blk-1", "group_id": "g1"}
            m1._save_ledger()
            m2._ledger[p2] = {"notion_id": p2, "callout_block_id": "blk-2", "group_id": "g2"}
            m2._save_ledger()
            with open(ledger_p, "r", encoding="utf-8") as lf:
                merged = json.load(lf)
            self.assertIn(p1, merged)
            self.assertIn(p2, merged)

    def test_notion_marker_parallel_retries_429_ssl_and_graceful_stop_resume(self):
        import requests
        import threading
        from src.notion_marker import NotionMigrationMarker

        ids = [_mk_uuid(str(i)) for i in range(1, 5)]
        targets = [
            {"notion_id": nid, "node_type": "page", "title": f"P{i}", "confluence_url": f"https://conf/p/{i}"}
            for i, nid in enumerate(ids, start=1)
        ]

        # 1) SSLError / ConnectionError / 503 / 429(Retry-After) を回復し、Session が close されること
        with tempfile.TemporaryDirectory() as tmp:
            ledger_p = os.path.join(tmp, "ledger.json")
            created_sessions = []
            attempts = {}
            attempts_lock = threading.Lock()

            class _FakeSession:
                def __init__(self):
                    self.closed = False
                    created_sessions.append(self)

                def patch(self, url, headers=None, json=None, timeout=30):
                    with attempts_lock:
                        n = attempts.get(url, 0) + 1
                        attempts[url] = n
                    if ids[0][:8] in url and n == 1:
                        raise requests.exceptions.SSLError("EOF occurred in violation of protocol")
                    if ids[1][:8] in url and n == 1:
                        return SimpleNamespace(ok=False, status_code=429, headers={"Retry-After": "0.02"}, text="rate limited")
                    if ids[2][:8] in url and n == 1:
                        return SimpleNamespace(ok=False, status_code=503, headers={}, text="service unavailable")
                    if ids[3][:8] in url and n == 1:
                        raise requests.exceptions.ConnectionError("connection reset by peer")
                    return SimpleNamespace(ok=True, status_code=200, headers={}, json=lambda: {"results": [{"id": f"blk-{url[-4:]}"}]})

                def close(self):
                    self.closed = True

            marker = NotionMigrationMarker(
                "tok",
                ledger_path=ledger_p,
                rate_limit_delay=0.0,
                workers=2,
                max_retries=4,
            )
            with patch("src.notion_marker.requests.Session", _FakeSession), \
                 patch.object(marker, "_sleep", return_value=False) as mock_sleep:
                stats = marker.mark_nodes(targets, group_id="g1", dry_run=False, progress_interval=2)

            self.assertEqual(stats, {"total": 4, "marked": 4, "skipped": 0, "failed": 0})
            self.assertFalse(marker.last_cancelled)
            self.assertEqual(marker.last_remaining, 0)
            self.assertGreaterEqual(len(created_sessions), 1)
            self.assertTrue(all(s.closed for s in created_sessions))
            # 429 により共有クールダウンが設定され、他のエラーも含めリトライ待機が行われたこと
            self.assertGreaterEqual(mock_sleep.call_count, 3)

        # 2) cancel_event による安全停止と resume（付与済みはスキップして残りだけ完了）
        with tempfile.TemporaryDirectory() as tmp:
            ledger_p = os.path.join(tmp, "ledger_stop.json")
            cancel_ev = threading.Event()
            call_count = {"n": 0}

            def _fake_patch(url, headers=None, json=None, timeout=30):
                call_count["n"] += 1
                if call_count["n"] == 1:
                    cancel_ev.set()
                return SimpleNamespace(ok=True, status_code=200, headers={}, json=lambda: {"results": [{"id": f"blk-{call_count['n']}"}]})

            marker = NotionMigrationMarker("tok", ledger_path=ledger_p, rate_limit_delay=0.0, workers=1)
            with patch("src.notion_marker.requests.patch", side_effect=_fake_patch):
                stats1 = marker.mark_nodes(targets, group_id="g1", cancel_event=cancel_ev)

            self.assertTrue(marker.last_cancelled)
            self.assertEqual(stats1["marked"], 1)
            self.assertEqual(marker.last_remaining, 3)

            # 再開時は 1 件スキップし残り 3 件のみ付与
            marker_resume = NotionMigrationMarker("tok", ledger_path=ledger_p, rate_limit_delay=0.0, workers=2)
            with patch("src.notion_marker.requests.patch", side_effect=_fake_patch):
                stats2 = marker_resume.mark_nodes(targets, group_id="g1")

            self.assertFalse(marker_resume.last_cancelled)
            self.assertEqual(stats2, {"total": 4, "marked": 3, "skipped": 1, "failed": 0})
            self.assertEqual(call_count["n"], 4)

    def test_mark_notion_cli_workers_and_interrupt_exit_130(self):
        from src.notion_marker import NotionMigrationMarker

        p1 = _mk_uuid("a")
        p2 = _mk_uuid("b")
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_mn_stop", base_dir=tmp, prod_space_key="PROD", prod_parent_id="999")
            add_group(proj_dir, group_id="g1", group_name="G1", pre_exported_at="2026-12-01T00:00:00Z")
            paths = get_env_paths(proj_dir, "prod", "g1")
            pending_path = project_cli._get_pending_notion_marks_path(paths, "g1")
            project_cli._save_pending_notion_marks(
                pending_path,
                [
                    {"notion_id": p1, "node_type": "page", "title": "Page1", "confluence_url": "https://x/1"},
                    {"notion_id": p2, "node_type": "page", "title": "Page2", "confluence_url": "https://x/2"},
                ],
                group_id="g1",
                env="prod",
                phase="final",
            )

            def _fake_mark_interrupted(self_m, targets, group_id="", dry_run=False, workers=None, cancel_event=None):
                self_m.last_cancelled = True
                self_m.last_remaining = 1
                return {"total": 2, "marked": 1, "skipped": 0, "failed": 0}

            with patch.dict(os.environ, {"NOTION_TOKEN": "tok"}), \
                 patch.object(NotionMigrationMarker, "mark_nodes", autospec=True, side_effect=_fake_mark_interrupted) as mock_mn:
                rc = project_cli.main([
                    "--base-dir", tmp, "mark-notion", "p_mn_stop", "g1",
                    "--env", "prod", "--workers", "6", "--apply",
                ])

            self.assertEqual(rc, 130)
            self.assertEqual(mock_mn.call_args.kwargs["workers"], 6)
            self.assertTrue(os.path.exists(pending_path))

    def test_static_table_delta_updates_table_page_and_agg_detail_for_zip_and_via_api(self):
        from src.converter import NotionToConfluenceConverter
        from src.delta_planner import (
            DatabaseRowDelta,
            apply_zip_db_delta_without_recreate,
            sync_db_row_bodies_for_delta,
        )

        db_id = _mk_uuid("d")
        row1_id = _mk_uuid("1")
        row2_id = _mk_uuid("2")
        row1 = PageNode(
            id=row1_id,
            title="行1",
            node_type="database_row",
            properties={"名前": {"type": "title", "value": "行1"}},
            blocks=[{"id": "b1", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "本文1", "text": {"content": "本文1"}}]}}],
        )
        row2 = PageNode(
            id=row2_id,
            title="行2",
            node_type="database_row",
            properties={"名前": {"type": "title", "value": "行2"}},
            blocks=[{"id": "b2", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "新規本文2", "text": {"content": "新規本文2"}}]}}],
        )
        db_node = PageNode(
            id=db_id,
            title="静的テーブルDB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}}},
            children=[row1, row2],
        )
        reg_nodes = {
            db_id.replace("-", ""): {
                "confluence_id": "7001",
                "title": "静的テーブルDB",
                "node_type": "page",
                "migration_mode": "static_table",
                "url": "https://conf/spaces/PROD/pages/7001",
                "aggregated_detail_page_id": "7002",
                "aggregated_detail_page_title": "静的テーブルDB - 詳細ページ一覧",
                "aggregated_detail_page_url": "https://conf/spaces/PROD/pages/7002",
            }
        }
        updated_pages = {}

        mock_client = MagicMock()
        mock_client.web_url = "https://conf"
        mock_client.base_url = "https://conf/wiki"
        mock_client.get_page_by_id.side_effect = lambda pid, expand="": {
            "id": str(pid),
            "title": "静的テーブルDB" if str(pid) == "7001" else "静的テーブルDB - 詳細ページ一覧",
            "version": {"number": 2},
            "space": {"key": "PROD"},
            "body": {"storage": {"value": "<p>old</p>"}},
        }
        mock_client.update_page.side_effect = lambda **kw: updated_pages.__setitem__(str(kw["page_id"]), kw["body"])

        conv = NotionToConfluenceConverter()
        rd = DatabaseRowDelta(db_id=db_id, db_title="静的テーブルDB", schema_changed=False, added_row_ids=[row2_id], modified_row_ids=[])

        # 1) ZIP 差分: 集約詳細ページ＋static_table 本体の両方が更新され、CSV添付はスキップ
        st = apply_zip_db_delta_without_recreate(
            client=mock_client,
            importer=None,
            converter=conv,
            db_node=db_node,
            db_conf_id="7001",
            db_url="https://conf/spaces/PROD/pages/7001",
            row_delta=rd,
            plan=None,
            reg_nodes=reg_nodes,
            space_key="PROD",
            target_notice_page_id="7001",
            triage_mode="static_table",
        )
        self.assertTrue(st["static_table_updated"])
        self.assertTrue(st["skipped_native_csv_for_page_db"])
        self.assertIn("7001", updated_pages)
        self.assertIn("7002", updated_pages)
        self.assertIn("行2", updated_pages["7001"])
        self.assertIn("https://conf/spaces/PROD/pages/7002#", updated_pages["7001"])
        self.assertIn("新規本文2", updated_pages["7002"])
        mock_client.upload_attachment.assert_not_called()

        # 2) via-api 差分: sync_db_row_bodies_for_delta でも static_table の集約詳細ページが同期される
        updated_pages.clear()
        mock_extractor = MagicMock()
        mock_extractor.extract_single_page.return_value = row2
        mock_importer = MagicMock()
        mock_importer.client = mock_client
        bs = sync_db_row_bodies_for_delta(
            extractor=mock_extractor,
            importer=mock_importer,
            converter=conv,
            db_id=db_id.replace("-", ""),
            db_node=db_node,
            changed_row_ids=[row2_id],
            reg_nodes=reg_nodes,
            space_key="PROD",
            db_conf_id="7001",
            db_url="https://conf/spaces/PROD/pages/7001",
            default_parent_id="7001",
            triage_mode="static_table",
        )
        self.assertGreaterEqual(bs["agg_replaced"] + bs["agg_appended"], 1)
        self.assertIn("7002", updated_pages)
        self.assertIn("新規本文2", updated_pages["7002"])


if __name__ == "__main__":
    unittest.main()
