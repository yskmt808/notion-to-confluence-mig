import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from src.auto_split import (
    count_subtree_nodes,
    extract_root_tree_name,
    find_cross_batch_consolidations,
    format_batch_root_label,
    format_split_status_report,
    get_batch_checkpoint_path,
    get_split_progress_path,
    load_split_progress,
    plan_subtree_batches,
    reorder_split_parent_siblings,
    resolve_batch_parent_confluence_id,
    save_split_progress,
    summarize_split_progress,
)
from src.extractor import PageNode
from src.project_manager import add_group, build_migrate_cli_args, init_project
from src.registry import save_registry_file


def _make_page_tree(prefix: str, num_leaves: int) -> PageNode:
    children = [
        PageNode(id=f"{prefix}-leaf-{i}", title=f"{prefix}-Leaf-{i}", node_type="page")
        for i in range(num_leaves)
    ]
    return PageNode(id=f"{prefix}-root", title=f"{prefix} Root", node_type="page", children=children)


class TestAutoSplit(unittest.TestCase):
    def test_plan_subtree_batches_packs_siblings_around_huge_page_and_preserves_top_down_order(self):
        # 兄弟に [small_a(801), huge_parent(3705), small_b(901), db_node(aggregated)] が混在するケース
        small_a = _make_page_tree("A", 800)      # 801
        small_b = _make_page_tree("B", 900)      # 901
        huge_sub1 = _make_page_tree("H1", 1200)  # 1201
        huge_sub2 = _make_page_tree("H2", 1300)  # 1301
        huge_sub3 = _make_page_tree("H3", 1200)  # 1201
        huge_parent = PageNode(
            id="huge-parent",
            title="Huge Parent",
            node_type="page",
            children=[
                PageNode(id="hp-leaf", title="HP Leaf", node_type="page"),
                huge_sub1,
                huge_sub2,
                huge_sub3,
            ],
        )  # 3705 (> 3000)

        db_node = PageNode(
            id="big-db",
            title="Big DB",
            node_type="database",
            children=[
                PageNode(id=f"row-{i}", title=f"Row {i}", node_type="database_row")
                for i in range(250)
            ],
        )  # 本文なし行なので migratable = 1 (DB本体のみ)

        root = PageNode(
            id="top-root",
            title="Top Root",
            node_type="page",
            children=[
                PageNode(id="top-leaf", title="Top Leaf", node_type="page"),
                small_a,
                huge_parent,
                small_b,
                db_node,
            ],
        )

        total = count_subtree_nodes(root)
        batches = plan_subtree_batches(root, min_pages=1000, max_pages=3000)

        # 全移行対象ノード数が一致すること
        self.assertEqual(sum(b["estimated_pages"] for b in batches), total)

        # 最初のバッチは top-root の親本体のみ (--exclude-child-subtrees)
        self.assertEqual(batches[0]["subtree_ids"], ["top-root"])
        self.assertTrue(batches[0]["exclude_child_subtrees"])
        self.assertIsNone(batches[0]["parent_notion_id"])

        # huge_parent を挟んでいた small_a と small_b と db_node が1バッチにまとまっていること
        self.assertEqual(batches[1]["subtree_ids"], ["A-root", "B-root", "big-db"])
        self.assertEqual(batches[1]["parent_notion_id"], "top-root")
        self.assertFalse(batches[1]["exclude_child_subtrees"])

        # huge_parent は 3705 > 3000 なので親本体バッチが先に出る
        huge_parent_idx = next(i for i, b in enumerate(batches) if b["subtree_ids"] == ["huge-parent"])
        self.assertTrue(batches[huge_parent_idx]["exclude_child_subtrees"])
        self.assertEqual(batches[huge_parent_idx]["parent_notion_id"], "top-root")

        # huge_parent の子 (H1, H2, H3) は huge_parent バッチの後に配置される
        h1_idx = next(i for i, b in enumerate(batches) if "H1-root" in b["subtree_ids"])
        self.assertGreater(h1_idx, huge_parent_idx)
        self.assertEqual(batches[h1_idx]["parent_notion_id"], "huge-parent")

        # DB内部は分割されないこと
        db_batches = [b for b in batches if "big-db" in b["subtree_ids"]]
        self.assertEqual(len(db_batches), 1)
        for b in batches:
            if not b["exclude_child_subtrees"]:
                self.assertLessEqual(b["estimated_pages"], 3000)

    def test_db_triage_skip_and_cross_batch_consolidation_warning(self):
        db_copy = PageNode(
            id="db-copy-1",
            title="Copy DB",
            node_type="database",
            children=[PageNode(id="r1", title="R1", node_type="database_row")],
        )
        db_target = PageNode(
            id="db-target-1",
            title="Target DB",
            node_type="database",
            children=[PageNode(id="r2", title="R2", node_type="database_row")],
        )
        db_skip = PageNode(
            id="db-skip-1",
            title="Skip DB",
            node_type="database",
            children=[PageNode(id="r3", title="R3", node_type="database_row")],
        )
        p1 = PageNode(id="p1", title="P1", node_type="page", children=[db_copy, PageNode(id="p1a", title="P1A", node_type="page")])
        p2 = PageNode(id="p2", title="P2", node_type="page", children=[db_target, PageNode(id="p2a", title="P2A", node_type="page")])
        root = PageNode(id="root", title="Root", node_type="page", children=[p1, p2, db_skip])

        overrides = {"db-skip-1": "skip", "db-copy-1": "consolidate"}
        # db-skip-1 と db-copy-1 は skip/consolidate のため 0 件カウント
        self.assertEqual(count_subtree_nodes(db_skip, db_mode_overrides=overrides), 0)
        batches = plan_subtree_batches(root, min_pages=1, max_pages=3, db_mode_overrides=overrides)
        # db-skip-1 はバッチに含まれない
        all_sids = [sid for b in batches for sid in b["subtree_ids"]]
        self.assertNotIn("db-skip-1", all_sids)

        # db_copy (p1) と db_target (p2) が別バッチなら検知されること
        cross = find_cross_batch_consolidations(root, batches, {"db-copy-1": "db-target-1"})
        self.assertEqual(len(cross), 1)
        self.assertEqual(cross[0]["copy_id"], "db-copy-1")
        self.assertEqual(cross[0]["target_id"], "db-target-1")
        self.assertNotEqual(cross[0]["copy_batch"], cross[0]["target_batch"])

    def test_progress_roundtrip_and_parent_resolution(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            p = get_split_progress_path(tmpdir, "test", "G1", "pre")
            data = {"version": 1, "batches": [{"index": 1, "status": "completed"}]}
            save_split_progress(p, data)
            loaded = load_split_progress(p)
            self.assertEqual(loaded, data)

            reg_nodes = {
                "aaaa1111222233334444555566667777": {
                    "notion_id": "aaaa1111-2222-3333-4444-555566667777",
                    "confluence_id": "999888",
                }
            }
            cid = resolve_batch_parent_confluence_id("aaaa1111-2222-3333-4444-555566667777", reg_nodes)
            self.assertEqual(cid, "999888")

    def test_build_migrate_cli_args_overrides(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = init_project(tmpdir, "p1", test_space_key="TESTSP")
            add_group(proj, group_id="G1", group_name="Group 1", source_type="zip_dir", pre_source_path="/tmp/zips", subtree_ids="orig-1")
            cli = build_migrate_cli_args(
                proj,
                "G1",
                env="test",
                override_subtree_ids=["sub-1", "sub-2"],
                override_exclude_child_subtrees=True,
                override_parent_id="conf-parent-77",
                override_checkpoint_path="/tmp/batch002_cp.json",
            )
            self.assertIn("sub-1", cli)
            self.assertIn("sub-2", cli)
            self.assertNotIn("orig-1", cli)
            self.assertIn("--exclude-child-subtrees", cli)
            idx = cli.index("--confluence-parent-id")
            self.assertEqual(cli[idx + 1], "conf-parent-77")
            cp_idx = cli.index("--checkpoint")
            self.assertEqual(cli[cp_idx + 1], "/tmp/batch002_cp.json")

    def test_project_run_auto_split_rejects_final_phase(self):
        import project as proj_cli

        with tempfile.TemporaryDirectory() as tmpdir:
            proj = init_project(os.path.join(tmpdir, "p1"), "p1", test_space_key="TESTSP", prod_space_key="PRODSP")
            add_group(proj, group_id="G1", group_name="Group 1", source_type="zip_dir", pre_source_path="/tmp/zips")
            rc = proj_cli.main([
                "--base-dir", tmpdir, "run", "p1", "G1", "--env", "prod", "--phase", "final",
                "--auto-split", "--apply",
            ])
            self.assertEqual(rc, 1)

    def test_project_run_auto_split_resumes_with_isolated_checkpoints_and_preserves_state(self):
        import project as proj_cli

        with tempfile.TemporaryDirectory() as tmpdir:
            proj = init_project(os.path.join(tmpdir, "p1"), "p1", test_space_key="TESTSP", test_parent_id="100")
            add_group(proj, group_id="G1", group_name="Group 1", source_type="zip_dir", pre_source_path="/tmp/zips")

            sub1 = _make_page_tree("S1", 10)
            sub2 = _make_page_tree("S2", 10)
            root = PageNode(id="root-1", title="Root", node_type="page", children=[sub1, sub2])

            recorded_cmds = []
            reg_path = os.path.join(proj, "test", "registry.json")
            base_cp = os.path.join(proj, "test", "checkpoints", "G1_checkpoint.json")
            batch2_cp = get_batch_checkpoint_path(base_cp, "pre", 2)

            def fake_subproc(cmd, *args, **kwargs):
                recorded_cmds.append(list(cmd))
                res = MagicMock()
                call_idx = len(recorded_cmds)
                if call_idx == 1:
                    # Batch 1 が root-1 をレジストリに書き込んだ状態を模擬
                    save_registry_file(reg_path, {
                        "version": 1,
                        "nodes": {"root-1": {"confluence_id": "conf-root-1", "title": "Root", "node_type": "page"}},
                    })
                    res.returncode = 0
                elif call_idx == 2:
                    # Batch 2 が途中失敗し、Batch 2 固有チェックポイントが残った状態を模擬
                    os.makedirs(os.path.dirname(batch2_cp), exist_ok=True)
                    with open(batch2_cp, "w", encoding="utf-8") as f:
                        json.dump({"status": "INTERRUPTED", "nodes": {}}, f)
                    res.returncode = 1
                else:
                    # Batch 2 リトライ・Batch 3 成功時にノード追記を模擬
                    cur = json.load(open(reg_path, "r", encoding="utf-8"))
                    cur["nodes"][f"node-call-{call_idx}"] = {"confluence_id": f"conf-{call_idx}", "title": f"N{call_idx}", "node_type": "page"}
                    save_registry_file(reg_path, cur)
                    res.returncode = 0
                return res

            def fake_report_collect(report_dir):
                if "batch001" in report_dir:
                    return 0, ["batch1-warn-413"]
                return 0, []

            with patch.object(proj_cli, "_extract_group_tree", return_value=root), \
                 patch.object(proj_cli.subprocess, "run", side_effect=fake_subproc), \
                 patch.object(proj_cli, "_load_migration_result_mapping", return_value=({}, 1.0)), \
                 patch.object(proj_cli, "_collect_warnings_and_errors_from_report_dir", side_effect=fake_report_collect), \
                 patch.object(proj_cli, "save_snapshot"), \
                 patch.object(proj_cli, "build_tree_snapshot", return_value={"nodes": {}}):
                # 1回目: Batch 1 成功, Batch 2 失敗 -> returncode 1
                rc1 = proj_cli.main([
                    "--base-dir", tmpdir, "run", "p1", "G1", "--env", "test",
                    "--auto-split", "--split-min-pages", "5", "--split-max-pages", "12", "--apply",
                ])
                self.assertEqual(rc1, 1)
                self.assertEqual(len(recorded_cmds), 2)

                # Batch 1 と Batch 2 は独立したチェックポイントを使うこと
                cp1 = recorded_cmds[0][recorded_cmds[0].index("--checkpoint") + 1]
                cp2 = recorded_cmds[1][recorded_cmds[1].index("--checkpoint") + 1]
                self.assertNotEqual(cp1, cp2)
                self.assertTrue(cp1.endswith("_pre_batch001.json"))
                self.assertTrue(cp2.endswith("_pre_batch002.json"))
                self.assertNotIn("--resume", recorded_cmds[1])

                # Batch 1 / Batch 2 にジョブ番号/全数とルートツリー名が渡されていること
                self.assertEqual(recorded_cmds[0][recorded_cmds[0].index("--job-index") + 1], "1")
                self.assertEqual(recorded_cmds[0][recorded_cmds[0].index("--job-total") + 1], "3")
                self.assertIn("Root", recorded_cmds[0][recorded_cmds[0].index("--job-root-name") + 1])
                self.assertEqual(recorded_cmds[1][recorded_cmds[1].index("--job-index") + 1], "2")
                self.assertEqual(recorded_cmds[1][recorded_cmds[1].index("--job-total") + 1], "3")
                self.assertIn("Root / ", recorded_cmds[1][recorded_cmds[1].index("--job-root-name") + 1])

                # Batch 2 には親ページ conf-root-1 が引き継がれていること
                p2 = recorded_cmds[1][recorded_cmds[1].index("--confluence-parent-id") + 1]
                self.assertEqual(p2, "conf-root-1")

                # 2回目: Batch 1 はスキップ、Batch 2 は --resume 付きで再開、Batch 3 完了
                rc2 = proj_cli.main([
                    "--base-dir", tmpdir, "run", "p1", "G1", "--env", "test",
                    "--auto-split", "--split-min-pages", "5", "--split-max-pages", "12", "--apply",
                ])
                self.assertEqual(rc2, 0)
                self.assertEqual(len(recorded_cmds), 4)
                # Batch 2 リトライでは batch2_cp が存在するため --resume が付与されること
                self.assertIn("--resume", recorded_cmds[2])
                # Batch 3 初回実行では --resume が付かないこと
                self.assertNotIn("--resume", recorded_cmds[3])

                # 最終マニフェストに Batch 1 の root-1 と警告 batch1-warn-413 が保持されていること
                runs_dir = os.path.join(proj, "test", "runs")
                manifests = [
                    os.path.join(r, "run_manifest.json")
                    for r, _, fs in os.walk(runs_dir)
                    if "run_manifest.json" in fs
                ]
                self.assertEqual(len(manifests), 1)
                mf = json.load(open(manifests[0], "r", encoding="utf-8"))
                created_ids = {n.get("notion_id") or n.get("confluence_id") for n in mf.get("created_nodes") or []}
                self.assertIn("conf-root-1", {n.get("confluence_id") for n in mf.get("created_nodes") or []})
                self.assertIn("batch1-warn-413", mf.get("warnings") or [])

    def test_project_run_auto_split_preserves_warnings_from_failed_batch_attempt(self):
        import csv
        import project as proj_cli

        with tempfile.TemporaryDirectory() as tmpdir:
            proj = init_project(os.path.join(tmpdir, "p2"), "p2", test_space_key="TESTSP", test_parent_id="100")
            add_group(proj, group_id="G1", group_name="Group 1", source_type="zip_dir", pre_source_path="/tmp/zips")
            triage_path = os.path.join(proj, "triage", "G1_db_triage.csv")
            os.makedirs(os.path.dirname(triage_path), exist_ok=True)
            with open(triage_path, "w", encoding="utf-8-sig", newline="") as tf:
                w = csv.DictWriter(tf, fieldnames=["db_title", "recommendation"])
                w.writeheader()
                w.writerow({"db_title": "DB_B2", "recommendation": "aggregated"})
                w.writerow({"db_title": "DB_B3", "recommendation": "aggregated"})

            sub1 = _make_page_tree("S1", 10)
            sub2 = _make_page_tree("S2", 10)
            root = PageNode(id="root-1", title="Root", node_type="page", children=[sub1, sub2])
            reg_path = os.path.join(proj, "test", "registry.json")
            base_cp = os.path.join(proj, "test", "checkpoints", "G1_checkpoint.json")
            batch2_cp = get_batch_checkpoint_path(base_cp, "pre", 2)

            call_idx = 0
            def fake_subproc(cmd, *args, **kwargs):
                nonlocal call_idx
                call_idx += 1
                res = MagicMock()
                if call_idx == 1:
                    save_registry_file(reg_path, {
                        "version": 1,
                        "nodes": {"root-1": {"confluence_id": "conf-root-1", "title": "Root", "node_type": "page"}},
                    })
                    res.returncode = 0
                elif call_idx == 2:
                    os.makedirs(os.path.dirname(batch2_cp), exist_ok=True)
                    with open(batch2_cp, "w", encoding="utf-8") as f:
                        json.dump({"status": "INTERRUPTED", "nodes": {}}, f)
                    res.returncode = 1
                else:
                    res.returncode = 0
                return res

            report_calls = 0
            def fake_report_collect(report_dir):
                nonlocal report_calls
                report_calls += 1
                if report_calls == 2:
                    # Batch 2 の 1回目（失敗時）に出た 413 警告
                    return 1, [
                        "[Step 2] Database [DB_B2] exceeded 1MB (HTTP 413 on /views); deleted old DB (1) and recreated with 40/100 rows (New ID: 2, URL: u, status: resolved)."
                    ]
                if report_calls == 3:
                    # Batch 2 の 2回目（再開・成功時）は既に縮小済みのため 413 警告なし
                    return 0, []
                if report_calls == 4:
                    # Batch 3 の 413 警告
                    return 0, [
                        "[Step 2] Database [DB_B3] exceeded 1MB (HTTP 413 on /views); deleted old DB (3) and recreated with 20/80 rows (New ID: 4, URL: u, status: resolved)."
                    ]
                return 0, []

            with patch.object(proj_cli, "_extract_group_tree", return_value=root), \
                 patch.object(proj_cli.subprocess, "run", side_effect=fake_subproc), \
                 patch.object(proj_cli, "_load_migration_result_mapping", return_value=({}, 1.0)), \
                 patch.object(proj_cli, "_collect_warnings_and_errors_from_report_dir", side_effect=fake_report_collect), \
                 patch.object(proj_cli, "save_snapshot"), \
                 patch.object(proj_cli, "build_tree_snapshot", return_value={"nodes": {}}):
                rc1 = proj_cli.main([
                    "--base-dir", tmpdir, "run", "p2", "G1", "--env", "test",
                    "--auto-split", "--split-min-pages", "5", "--split-max-pages", "12",
                    "--apply-triage-suggestions", "--apply",
                ])
                self.assertEqual(rc1, 1)
                rc2 = proj_cli.main([
                    "--base-dir", tmpdir, "run", "p2", "G1", "--env", "test",
                    "--auto-split", "--split-min-pages", "5", "--split-max-pages", "12",
                    "--apply-triage-suggestions", "--apply",
                ])
                self.assertEqual(rc2, 0)

            with open(triage_path, "r", encoding="utf-8-sig", newline="") as tf:
                rows = {r["db_title"]: r["recommendation"] for r in csv.DictReader(tf)}
            self.assertIn("413縮小実績(40/100行)", rows["DB_B2"])
            self.assertIn("413縮小実績(20/80行)", rows["DB_B3"])

    def test_project_run_auto_split_keyboard_interrupt_returns_130(self):
        import project as proj_cli

        with tempfile.TemporaryDirectory() as tmpdir:
            proj = init_project(os.path.join(tmpdir, "p1"), "p1", test_space_key="TESTSP")
            add_group(proj, group_id="G1", group_name="Group 1", source_type="zip_dir", pre_source_path="/tmp/zips")
            root = _make_page_tree("R", 5)

            with patch.object(proj_cli, "_extract_group_tree", return_value=root), \
                 patch.object(proj_cli.subprocess, "run", side_effect=KeyboardInterrupt()):
                rc = proj_cli.main([
                    "--base-dir", tmpdir, "run", "p1", "G1", "--env", "test",
                    "--auto-split", "--apply",
                ])
                self.assertEqual(rc, 130)

    def test_cleanup_batch_enriched_step1_cache_only_removes_scoped_enriched_pkl(self):
        import zipfile
        import project as proj_cli
        from src.step1_cache import default_step1_cache_path, normalize_subtree_scope

        with tempfile.TemporaryDirectory() as tmpdir:
            zip_dir = os.path.join(tmpdir, "zips")
            os.makedirs(zip_dir, exist_ok=True)
            zp = os.path.join(zip_dir, "export.zip")
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr("index.html", "<html></html>")

            proj = init_project(os.path.join(tmpdir, "p_pkl"), "p_pkl", test_space_key="TESTSP")
            group = add_group(proj, group_id="G1", group_name="Group 1", source_type="zip_dir", pre_source_path=zip_dir)

            batch = {"index": 1, "subtree_ids": ["aaaaaaaa-1111-2222-3333-444444444444"], "exclude_child_subtrees": True}
            scope = normalize_subtree_scope(batch["subtree_ids"])
            raw_pkl = default_step1_cache_path([zp], enriched=False)
            unscoped_enr_pkl = default_step1_cache_path([zp], enriched=True)
            scoped_enr_pkl = default_step1_cache_path(
                [zp],
                enriched=True,
                subtree_scope=scope,
                exclude_child_subtrees=True,
                skip_row_query=False,
            )
            for p in (raw_pkl, unscoped_enr_pkl, scoped_enr_pkl):
                with open(p, "wb") as f:
                    f.write(b"dummy")

            # 明示 --step1-cache 指定時は削除しない
            self.assertEqual(
                proj_cli._cleanup_batch_enriched_step1_cache(proj, group, "pre", ["--step1-cache", scoped_enr_pkl], batch),
                [],
            )
            self.assertTrue(os.path.exists(scoped_enr_pkl))

            # 通常完了時はバッチ専用 enriched .pkl のみ削除し、raw / unscoped は保持する
            removed = proj_cli._cleanup_batch_enriched_step1_cache(proj, group, "pre", ["--zip-dir", zip_dir], batch)
            self.assertEqual(removed, [scoped_enr_pkl])
            self.assertFalse(os.path.exists(scoped_enr_pkl))
            self.assertTrue(os.path.exists(raw_pkl))
            self.assertTrue(os.path.exists(unscoped_enr_pkl))

    def test_reorder_split_parent_siblings_best_effort_and_bails_out(self):
        c1 = PageNode(id="c1", title="C1", node_type="page")
        c2 = PageNode(id="c2", title="C2", node_type="database")
        c3 = PageNode(id="c3", title="C3", node_type="page")
        c4 = PageNode(id="c4", title="C4", node_type="page")
        c5 = PageNode(id="c5", title="C5", node_type="page")
        root = PageNode(id="root-1", title="Root", node_type="page", children=[c1, c2, c3, c4, c5])

        batches = [
            {"index": 1, "subtree_ids": ["root-1"], "exclude_child_subtrees": True, "parent_notion_id": None},
            {"index": 2, "subtree_ids": ["c2", "c3"], "exclude_child_subtrees": False, "parent_notion_id": "root-1"},
        ]
        reg_nodes = {
            "c1": {"confluence_id": "101"},
            "c2": {"confluence_id": "202", "wrapper_page_id": "200"},
            "c3": {"confluence_id": "303"},
            "c4": {"confluence_id": "404"},
            "c5": {"confluence_id": "505"},
        }

        client = MagicMock()
        # 1回目成功(200 after 101)、2回目False、3回目例外 -> 連続2回失敗で打ち切り(505は試さない)
        client.move_page_position.side_effect = [True, False, RuntimeError("too large subtree")]

        stats = reorder_split_parent_siblings(
            root_node=root,
            batches=batches,
            registry_nodes=reg_nodes,
            confluence_client=client,
            max_consecutive_failures=2,
        )
        self.assertEqual(stats, {"parents": 1, "moved": 1, "failed": 2})
        self.assertEqual(client.move_page_position.call_count, 3)
        self.assertEqual(client.move_page_position.call_args_list[0].args, ("200", "after", "101"))
        self.assertEqual(client.move_page_position.call_args_list[1].args, ("303", "after", "200"))
        self.assertEqual(client.move_page_position.call_args_list[2].args, ("404", "after", "303"))

    def test_project_run_auto_split_waits_for_dns_recovery_and_retries_batch(self):
        import socket
        import project as proj_cli

        with tempfile.TemporaryDirectory() as tmpdir:
            proj = init_project(os.path.join(tmpdir, "p_dns"), "p_dns", test_space_key="TESTSP")
            add_group(proj, group_id="G1", group_name="Group 1", source_type="zip_dir", pre_source_path="/tmp/zips")
            root = _make_page_tree("R", 5)

            base_cp = os.path.join(proj, "test", "checkpoints", "G1_checkpoint.json")
            batch1_cp = get_batch_checkpoint_path(base_cp, "pre", 1)
            recorded_cmds = []

            def fake_subproc(cmd, *args, **kwargs):
                recorded_cmds.append(list(cmd))
                res = MagicMock()
                if len(recorded_cmds) == 1:
                    rdir = cmd[cmd.index("--debug-report-dir") + 1]
                    with open(os.path.join(rdir, "fatal_error.json"), "w", encoding="utf-8") as ff:
                        json.dump({"error": "NameResolutionError: [Errno 11001] getaddrinfo failed", "is_dns_error": True}, ff)
                    os.makedirs(os.path.dirname(batch1_cp), exist_ok=True)
                    with open(batch1_cp, "w", encoding="utf-8") as cpf:
                        json.dump({"status": "INTERRUPTED", "nodes": {}}, cpf)
                    res.returncode = 1
                else:
                    res.returncode = 0
                return res

            # 1回目は名前解決失敗、2回目(待機後)で回復する動きを模擬
            dns_side_effects = [
                socket.gaierror(11001, "getaddrinfo failed"),
                [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", 443))],
            ]

            with patch.dict(
                os.environ,
                {
                    "CONFLUENCE_URL": "https://example.atlassian.net/wiki",
                    "CONFLUENCE_API_URL": "",
                    "DB_PUT_CONFLUENCE_URL": "",
                    "NOTION_TOKEN": "",
                },
            ), \
                 patch.object(proj_cli, "_extract_group_tree", return_value=root), \
                 patch.object(proj_cli.subprocess, "run", side_effect=fake_subproc), \
                 patch.object(proj_cli.socket, "getaddrinfo", side_effect=dns_side_effects) as mock_gai, \
                 patch.object(proj_cli.time, "sleep") as mock_sleep, \
                 patch.object(proj_cli, "_load_migration_result_mapping", return_value=({}, 1.0)), \
                 patch.object(proj_cli, "_collect_warnings_and_errors_from_report_dir", return_value=(0, [])), \
                 patch.object(proj_cli, "save_snapshot"), \
                 patch.object(proj_cli, "build_tree_snapshot", return_value={"nodes": {}}):
                rc = proj_cli.main([
                    "--base-dir", tmpdir, "run", "p_dns", "G1", "--env", "test",
                    "--auto-split", "--apply",
                ])

            self.assertEqual(rc, 0)
            self.assertEqual(len(recorded_cmds), 2)
            self.assertNotIn("--resume", recorded_cmds[0])
            self.assertIn("--resume", recorded_cmds[1])
            self.assertGreaterEqual(mock_gai.call_count, 2)
            self.assertGreaterEqual(mock_sleep.call_count, 1)

    def test_format_batch_root_label_and_extract_root_tree_name(self):
        v_root = PageNode(
            id="virtual",
            title="virtual",
            node_type="page",
            children=[
                PageNode(id="c1", title="Tree A", node_type="page"),
                PageNode(id="c2", title="Tree B", node_type="page"),
                PageNode(id="c3", title="Tree C", node_type="page"),
                PageNode(id="c4", title="Tree D", node_type="page"),
            ],
        )
        v_root._is_virtual_container = True
        self.assertEqual(extract_root_tree_name(v_root), "Tree A, Tree B, Tree C 他1件")
        self.assertEqual(
            format_batch_root_label(["Root A (本体+葉ページ)"], root_tree_name="Root A"),
            "Root A (本体+葉ページ)",
        )
        self.assertEqual(
            format_batch_root_label(["Sub 1", "Sub 2", "Sub 3", "Sub 4"], root_tree_name="Root A"),
            "Root A / Sub 1, Sub 2, Sub 3 他1件",
        )

    def test_split_status_cli_and_checkpoint_summary(self):
        import contextlib
        import io
        import project as proj_cli

        with tempfile.TemporaryDirectory() as tmpdir:
            proj = init_project(os.path.join(tmpdir, "p_st"), "p_st", test_space_key="TESTSP")
            add_group(proj, group_id="G1", group_name="Group 1", source_type="zip_dir", pre_source_path="/tmp/zips")
            add_group(proj, group_id="G2", group_name="Group 2", source_type="zip_dir", pre_source_path="/tmp/zips")
            runs_dir = os.path.join(proj, "test", "runs")
            base_cp_g1 = os.path.join(proj, "test", "checkpoints", "G1_checkpoint.json")

            # 進捗ファイル未作成時は returncode 1
            buf_missing = io.StringIO()
            with contextlib.redirect_stdout(buf_missing):
                rc_missing = proj_cli.main([
                    "--base-dir", tmpdir, "split-status", "p_st", "G1", "--env", "test",
                ])
            self.assertEqual(rc_missing, 1)

            # G1: 20バッチ (1完了, 2実行中+CPあり, 3..20未着手)
            batches_g1 = []
            for i in range(1, 21):
                st = "completed" if i == 1 else ("running" if i == 2 else "pending")
                batches_g1.append({
                    "index": i,
                    "subtree_ids": [f"s-{i}"],
                    "titles": [f"Subtree {i}"],
                    "estimated_pages": 100,
                    "status": st,
                    "elapsed_sec": 45.0 if i == 1 else 0.0,
                    "migrated_count": 98 if i == 1 else 0,
                    "errors_count": 0,
                })
            p_g1 = get_split_progress_path(runs_dir, "test", "G1", "pre")
            save_split_progress(p_g1, {
                "version": 1,
                "env": "test",
                "group_id": "G1",
                "phase": "pre",
                "root_tree_name": "Root G1",
                "total_pages": 2000,
                "batches": batches_g1,
            })

            cp2 = get_batch_checkpoint_path(base_cp_g1, "pre", 2)
            os.makedirs(os.path.dirname(cp2), exist_ok=True)
            with open(cp2, "w", encoding="utf-8") as f:
                json.dump({
                    "status": "IN_PROGRESS",
                    "last_updated_at": "2026-12-19T18:00:00+09:00",
                    "stats": {
                        "total_recorded_nodes": 55,
                        "pass1_completed": 40,
                        "pass2_completed": 10,
                        "shell_created": 5,
                    },
                }, f)

            # G2: 全完了 (stats なしチェックポイントフォールバックも summarize で別途検証)
            p_g2 = get_split_progress_path(runs_dir, "test", "G2", "pre")
            save_split_progress(p_g2, {
                "version": 1,
                "env": "test",
                "group_id": "G2",
                "phase": "pre",
                "root_tree_name": "Root G2",
                "total_pages": 500,
                "batches": [{
                    "index": 1,
                    "subtree_ids": ["g2-1"],
                    "titles": ["Root G2"],
                    "estimated_pages": 500,
                    "status": "completed",
                    "elapsed_sec": 120.0,
                    "migrated_count": 500,
                    "errors_count": 0,
                }],
            })

            # 単一グループ指定（省略表示）
            buf_g1 = io.StringIO()
            with contextlib.redirect_stdout(buf_g1):
                rc_g1 = proj_cli.main([
                    "--base-dir", tmpdir, "split-status", "p_st", "G1", "--env", "test",
                ])
            self.assertEqual(rc_g1, 0)
            out_g1 = buf_g1.getvalue()
            self.assertIn("Root G1", out_g1)
            self.assertIn("完了 1/20", out_g1)
            self.assertIn("実行中 1", out_g1)
            self.assertIn("Pass1=40 / Pass2=10 / 記録=55", out_g1)
            self.assertIn("バッチ省略", out_g1)

            # --all 指定時は全バッチ表示
            buf_all = io.StringIO()
            with contextlib.redirect_stdout(buf_all):
                rc_all = proj_cli.main([
                    "--base-dir", tmpdir, "split-status", "p_st", "G1", "--env", "test", "--all",
                ])
            self.assertEqual(rc_all, 0)
            self.assertIn("Subtree 15", buf_all.getvalue())
            self.assertNotIn("バッチ省略", buf_all.getvalue())

            # グループ省略 + --json で全グループ返却
            buf_json = io.StringIO()
            with contextlib.redirect_stdout(buf_json):
                rc_json = proj_cli.main([
                    "--base-dir", tmpdir, "split-status", "p_st", "--env", "test", "--json",
                ])
            self.assertEqual(rc_json, 0)
            parsed = json.loads(buf_json.getvalue())
            self.assertEqual([x["group_id"] for x in parsed], ["G1", "G2"])
            self.assertEqual(parsed[0]["batches"][1]["checkpoint"]["pass1_completed"], 40)
            self.assertEqual(parsed[1]["overall_status"], "completed")

            # stats キーが無い古いチェックポイントのフォールバック集計
            cp_legacy = get_batch_checkpoint_path(base_cp_g1, "pre", 3)
            with open(cp_legacy, "w", encoding="utf-8") as f:
                json.dump({
                    "status": "INTERRUPTED",
                    "nodes": {
                        "n1": {"pass1_done": True, "pass2_done": True},
                        "n2": {"pass1_done": True, "pass2_done": False},
                        "n3": {"shell_created": True, "pass1_done": False},
                    },
                }, f)
            s_legacy = summarize_split_progress(
                {
                    "env": "test",
                    "group_id": "G1",
                    "phase": "pre",
                    "batches": [{"index": 3, "status": "failed", "estimated_pages": 10, "titles": ["Legacy"]}],
                },
                base_checkpoint_path=base_cp_g1,
            )
            self.assertEqual(s_legacy["overall_status"], "failed")
            self.assertEqual(s_legacy["batches"][0]["checkpoint"]["pass1_completed"], 2)
            self.assertEqual(s_legacy["batches"][0]["checkpoint"]["pass2_completed"], 1)
            self.assertEqual(s_legacy["batches"][0]["checkpoint"]["shell_created"], 1)
            self.assertIn("❌ failed", format_split_status_report(s_legacy))

    def test_auto_split_returns_zero_when_all_batches_completed_with_report_errors(self):
        """全バッチが returncode=0 で completed の場合、個別レポートエラーがあっても終了コード 0 を返すこと"""
        import contextlib
        import io
        from unittest.mock import MagicMock, patch
        import project as proj_cli
        from src.auto_split import get_split_progress_path, load_split_progress
        from src.project_manager import add_group, get_env_paths, init_project

        with tempfile.TemporaryDirectory() as tmpdir:
            proj_dir = init_project("p_rpt", base_dir=tmpdir, test_space_key="TESTSP", prod_space_key="PRODSP")
            zp = os.path.join(tmpdir, "exp.zip")
            with open(zp, "wb") as zf:
                zf.write(b"PK\x05\x06" + b"\x00" * 18)
            add_group(proj_dir, "G1", source_type="zip", pre_source_path=zp)
            paths = get_env_paths(proj_dir, "prod", "G1")

            fake_root = PageNode(
                id="root-1",
                title="Root G1",
                node_type="page",
                children=[PageNode(id="child-1", title="Child 1", node_type="page")],
            )

            def _fake_run(cmd, *args, **kwargs):
                rpt_dir = cmd[cmd.index("--debug-report-dir") + 1]
                os.makedirs(rpt_dir, exist_ok=True)
                with open(os.path.join(rpt_dir, "migration_issues_20261230_120000.md"), "w", encoding="utf-8") as rf:
                    rf.write(
                        "# 移行レポート\n\n## エラー一覧\n"
                        "- 移動エラー1\n- 移動エラー2\n- 添付エラー3\n"
                    )
                return MagicMock(returncode=0)

            buf = io.StringIO()
            with patch.object(proj_cli, "_extract_group_tree", return_value=fake_root), \
                 patch.object(proj_cli.subprocess, "run", side_effect=_fake_run), \
                 patch.object(proj_cli, "_load_migration_result_mapping", return_value=({}, 1.0)), \
                 patch.object(proj_cli, "build_tree_snapshot", return_value={"nodes": {}}), \
                 patch.object(proj_cli, "save_snapshot"), \
                 patch.object(proj_cli, "estimate_notion_mark_targets", return_value={"total": 0, "pages": 0, "databases": 0, "external_ref_rows": 0, "estimated_seconds": 0.0}), \
                 patch.object(proj_cli, "_build_confluence_client_from_env"), \
                 patch.object(proj_cli, "reorder_split_parent_siblings", return_value={"parents": 0, "moved": 0, "failed": 0}), \
                 contextlib.redirect_stdout(buf):
                rc = proj_cli.main([
                    "--base-dir", tmpdir, "run", "p_rpt", "G1",
                    "--env", "prod", "--phase", "pre", "--auto-split", "--apply",
                ])

            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("個別レポートエラーが 3 件記録されています", out)
            prog = load_split_progress(get_split_progress_path(paths["runs_dir"], "prod", "G1", "pre"))
            self.assertEqual(prog["batches"][0]["status"], "completed")
            self.assertEqual(prog["batches"][0]["errors_count"], 3)


if __name__ == "__main__":
    unittest.main()
