"""
プロジェクト横断の重複タイトル事前カウント・閾値ベース ID サフィックス付与
および ConfluenceImporter の競合解決上限テスト。
"""

import json
import os
import tempfile
import unittest
import zipfile
from unittest.mock import MagicMock, patch

from src.checkpoint import MigrationCheckpoint
from src.extractor import PageNode
from src.importer import ConfluenceImporter
from src.project_manager import add_group, build_migrate_cli_args, init_project
from src.step1_cache import default_step1_cache_path, save_step1_cache
from src.title_rules import (
    collect_tree_title_counts,
    format_id_suffixed_title,
    load_title_counts,
    load_title_rules,
)


class TestTitleRulesAndDuplicateResolution(unittest.TestCase):
    def test_format_id_suffixed_title_preserves_env_prefix_and_caps_255(self):
        res = format_id_suffixed_title("[TEST] 無題", "a1b2c3d4-1111-2222-3333-444455556666", existing_prefix="[TEST] ")
        self.assertEqual(res, "[TEST] 無題 (a1b2c3d4)")

        # 二重付与されないこと
        res2 = format_id_suffixed_title(res, "a1b2c3d4-1111-2222-3333-444455556666", existing_prefix="[TEST] ")
        self.assertEqual(res2, res)

        # 255文字制限内に収まること
        long_res = format_id_suffixed_title("[TEST] " + ("X" * 300), "deadbeef000011112222333344445555", existing_prefix="[TEST] ")
        self.assertTrue(long_res.startswith("[TEST] "))
        self.assertTrue(long_res.endswith(" (deadbeef)"))
        self.assertLessEqual(len(long_res), 255)

    def test_collect_tree_title_counts_respects_db_modes_and_empty_rows(self):
        agg_db = PageNode(
            id="db-agg",
            title="[TEST] 集約DB",
            node_type="database",
            children=[
                PageNode(
                    id="row-agg-1",
                    title="[TEST] 無題",
                    node_type="database_row",
                    children=[PageNode(id="sub-under-row", title="[TEST] 無題", node_type="page")],
                ),
                PageNode(id="row-agg-2", title="[TEST] 無題", node_type="database_row"),
            ],
        )
        ind_db = PageNode(
            id="db-ind",
            title="[TEST] 個別DB",
            node_type="database",
            children=[
                PageNode(id="row-ind-empty", title="[TEST] 無題", node_type="database_row"),  # skipped empty row
                PageNode(
                    id="row-ind-valid",
                    title="[TEST] 無題",
                    node_type="database_row",
                    properties={"メモ": "値あり"},
                ),
            ],
        )
        skip_db = PageNode(id="db-skip", title="[TEST] スキップDB", node_type="database")
        root = PageNode(
            id="root-1",
            title="[TEST] ルート",
            node_type="page",
            children=[
                agg_db,
                ind_db,
                skip_db,
                PageNode(id="p-1", title="[TEST] 無題", node_type="page"),
            ],
        )

        stats = collect_tree_title_counts(
            root,
            title_prefix="[TEST] ",
            db_mode_overrides={"db-ind": "individual", "db-skip": "skip"},
        )
        counts = stats["counts"]
        # sub-under-row + row-ind-valid + p-1 = 3 件 (agg_db行本体や空行は除外)
        self.assertEqual(counts.get("無題"), 3)
        self.assertEqual(counts.get("集約DB"), 1)
        self.assertEqual(counts.get("個別DB"), 1)
        self.assertNotIn("スキップDB", counts)

    def test_pre_resolve_duplicate_titles_threshold_and_checkpoint_guard(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cp_path = os.path.join(tmpdir, "cp.json")
            cp = MigrationCheckpoint(cp_path)
            cp.record_pass1("p-ckpt", "conf-999", "[TEST] 無題", "https://example.invalid/pages/conf-999", node_type="page")

            importer = ConfluenceImporter(
                url="https://example.atlassian.net",
                username="user@example.com",
                token="tok",
                space_key="TESTSP",
                title_prefix="[TEST] ",
                checkpoint=cp,
                duplicate_title_threshold=4,
            )
            importer.client.get_page_by_title = MagicMock(return_value=None)
            importer.client.get_database_by_title = MagicMock(return_value=None)

            n1 = PageNode(id="11111111-0000-0000-0000-000000000001", title="[TEST] 無題", node_type="page")
            n2 = PageNode(id="22222222-0000-0000-0000-000000000002", title="[TEST] 無題", node_type="page")
            n3 = PageNode(
                id="33333333-0000-0000-0000-000000000003",
                title="[TEST] 無題",
                node_type="database",
                properties={"_db_description": "desc"},
            )
            n4 = PageNode(id="44444444-0000-0000-0000-000000000004", title="[TEST] 無題", node_type="page")
            n_ckpt = PageNode(id="p-ckpt", title="[TEST] 無題", node_type="page")
            n_uniq = PageNode(id="55555555-0000-0000-0000-000000000005", title="[TEST] 議事録", node_type="page")
            root = PageNode(
                id="00000000-0000-0000-0000-000000000000",
                title="[TEST] Top",
                node_type="page",
                children=[n1, n2, n3, n4, n_ckpt, n_uniq],
            )

            created_pages = []
            created_dbs = []
            importer.client.create_page = MagicMock(
                side_effect=lambda space_key, title, body, parent_id=None: (
                    created_pages.append(title),
                    {"id": f"p_{len(created_pages)}", "_links": {"webui": f"/pages/p_{len(created_pages)}"}},
                )[1]
            )
            importer.client.create_database = MagicMock(
                side_effect=lambda space_id, title, parent_id, csv_body: (
                    created_dbs.append(title),
                    {"id": f"db_{len(created_dbs)}", "_links": {"webui": f"/database/db_{len(created_dbs)}"}},
                )[1]
            )
            importer.client.get_space_id = MagicMock(return_value="sp-1")
            importer.client.get_database_views = MagicMock(return_value=[])
            importer.client.get_database_fields = MagicMock(return_value=[])
            importer.client.update_page = MagicMock(
                side_effect=lambda **kwargs: {"id": kwargs["page_id"], "_links": {"webui": f"/pages/{kwargs['page_id']}"}}
            )
            importer.client.get_page_by_id = MagicMock(
                side_effect=lambda pid, expand=None: {"id": pid, "version": {"number": 1}}
            )

            importer.import_tree(root, parent_id="parent-1", overwrite=False)

            self.assertEqual(n1.title, "[TEST] 無題 (11111111)")
            self.assertEqual(n2.title, "[TEST] 無題 (22222222)")
            # DB with header meta gets wrapper "[TEST] 無題 (33333333)" and DB "[TEST] 無題 (33333333) (DB)"
            self.assertIn("[TEST] 無題 (33333333)", created_pages)
            self.assertIn("[TEST] 無題 (33333333) (DB)", created_dbs)
            # Checkpointed node MUST keep its original title
            self.assertEqual(n_ckpt.title, "[TEST] 無題")
            # Below threshold stays clean
            self.assertEqual(n_uniq.title, "[TEST] 議事録")
            self.assertEqual(importer._raw_titles_by_id["11111111-0000-0000-0000-000000000001"], "[TEST] 無題")
            self.assertEqual(importer.converter.id_to_title_map["11111111-0000-0000-0000-000000000001"], "[TEST] 無題 (11111111)")

    def test_sequential_conflict_limit_switches_to_8hex_after_5_attempts(self):
        importer = ConfluenceImporter(
            url="https://example.atlassian.net",
            username="user@example.com",
            token="tok",
            space_key="TESTSP",
            sequential_conflict_limit=5,
        )
        seen_queries = []

        def fake_get_page(space_key, title):
            seen_queries.append(title)
            if title in ("議事録", "議事録 (2)", "議事録 (3)", "議事録 (4)", "議事録 (5)"):
                return {"id": "existing-other"}
            return None

        importer.client.get_page_by_title = MagicMock(side_effect=fake_get_page)
        importer.client.get_database_by_title = MagicMock(return_value=None)

        assigned, existing = importer._resolve_unique_page_title(
            base_title="議事録",
            notion_node_id="abcd1234-0000-0000-0000-000000000000",
            allow_existing_overwrite=False,
        )
        self.assertIsNone(existing)
        self.assertEqual(assigned, "議事録 (abcd1234)")
        self.assertNotIn("議事録 (6)", seen_queries)

    def test_resolve_unique_title_avoids_double_suffix_and_uuid_fallback_works(self):
        importer = ConfluenceImporter(
            url="https://example.atlassian.net",
            username="user@example.com",
            token="tok",
            space_key="TESTSP",
            sequential_conflict_limit=5,
        )
        # 既に (abcd1234) が付いていて、連番 (2)..(5) も埋まっている場合 -> 二重付与せず (abcd1234-2)
        occupied = {
            "DB名 (abcd1234)",
            "DB名 (abcd1234) (2)",
            "DB名 (abcd1234) (3)",
            "DB名 (abcd1234) (4)",
            "DB名 (abcd1234) (5)",
        }
        importer.client.get_page_by_title = MagicMock(return_value=None)
        importer.client.get_database_by_title = MagicMock(
            side_effect=lambda space_key, title: {"id": "existing-db"} if title in occupied else None
        )

        assigned, existing = importer._resolve_unique_page_title(
            base_title="DB名 (abcd1234)",
            notion_node_id="abcd1234-0000-0000-0000-000000000000",
            allow_existing_overwrite=False,
            is_database=True,
        )
        self.assertIsNone(existing)
        self.assertEqual(assigned, "DB名 (abcd1234-2)")

        # (abcd1234) 〜 (abcd1234-19) がすべて埋まっている場合でも NameError(uuid未定義) にならずランダム8桁へフォールバックすること
        for i in range(2, 20):
            occupied.add(f"DB名 (abcd1234-{i})")
        assigned2, existing2 = importer._resolve_unique_page_title(
            base_title="DB名 (abcd1234)",
            notion_node_id="abcd1234-0000-0000-0000-000000000001",
            allow_existing_overwrite=False,
            is_database=True,
        )
        self.assertIsNone(existing2)
        self.assertRegex(assigned2, r"^DB名 \([0-9a-f]{8}\)$")
        self.assertNotIn("(abcd1234) (", assigned2)

    def test_project_finalize_titles_aggregates_across_groups_and_uses_step1_fallback(self):
        import project as proj_cli

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_tr_rules", base_dir=tmp, test_space_key="TESTSP", prod_space_key="PRODSP")

            z1 = os.path.join(tmp, "g1.zip")
            z2 = os.path.join(tmp, "g2.zip")
            for zp in (z1, z2):
                with zipfile.ZipFile(zp, "w") as zf:
                    zf.writestr("index.html", "<html></html>")

            add_group(proj_dir, "g1", source_type="zip", pre_source_path=z1)
            add_group(proj_dir, "g2", source_type="zip", pre_source_path=z2)

            # g1: 3件の「無題」 (単独では閾値5未満), g2: 3件の「無題」 + 5件の「スキップ対象DB」(triageでskip) -> 合計 6 >= 5
            t1 = PageNode(
                id="g1-root",
                title="G1 Root",
                node_type="page",
                children=[
                    PageNode(id="g1-u1", title="無題", node_type="page"),
                    PageNode(id="g1-u2", title="無題", node_type="page"),
                    PageNode(id="g1-u3", title="無題", node_type="page"),
                ],
            )
            t2 = PageNode(
                id="g2-root",
                title="G2 Root",
                node_type="page",
                children=[
                    PageNode(id="g2-u1", title="無題", node_type="page"),
                    PageNode(id="g2-u2", title="無題", node_type="page"),
                    PageNode(id="g2-u3", title="無題", node_type="page"),
                    PageNode(id="db-skip-1", title="除外DB", node_type="database"),
                    PageNode(id="db-skip-2", title="除外DB", node_type="database"),
                ],
            )
            # g1 は Step1 キャッシュフォールバック経由で集計、g2 は triage で自動出力された _title_counts.json を模擬
            save_step1_cache(default_step1_cache_path([z1], enriched=False), [z1], t1)
            g2_counts = collect_tree_title_counts(t2)
            with open(os.path.join(proj_dir, "triage", "g2_title_counts.json"), "w", encoding="utf-8") as f:
                json.dump(g2_counts, f, ensure_ascii=False)

            # g2 の db_triage.csv で db-skip-1, db-skip-2 を skip にした場合、除外後の集計では閾値未満になることも確認
            triage_csv = os.path.join(proj_dir, "triage", "g2_db_triage.csv")
            with open(triage_csv, "w", encoding="utf-8-sig", newline="") as f:
                f.write("db_id,db_title,migration_mode\ndb-skip-1,除外DB,skip\ndb-skip-2,除外DB,skip\n")

            rc = proj_cli.main(["--base-dir", tmp, "finalize-titles", "p_tr_rules", "--env", "test", "--threshold", "5"])
            self.assertEqual(rc, 0)

            rules_path = os.path.join(proj_dir, "test", "title_rules.json")
            self.assertTrue(os.path.exists(rules_path))
            rules = load_title_rules(rules_path)
            sp_info = rules["spaces"]["TESTSP"]
            self.assertEqual(sp_info["duplicate_titles"].get("無題"), 6)
            self.assertNotIn("除外DB", sp_info["duplicate_titles"])
            # Step1キャッシュフォールバックで g1_title_counts.json も生成されている
            self.assertIsNotNone(load_title_counts(os.path.join(proj_dir, "triage", "g1_title_counts.json")))

            cli_args = build_migrate_cli_args(proj_dir, "g1", env="test", phase="pre")
            self.assertIn("--title-rules-file", cli_args)
            self.assertEqual(cli_args[cli_args.index("--title-rules-file") + 1], rules_path)

            triage_args = build_migrate_cli_args(proj_dir, "g1", env="test", phase="pre", triage_only=True)
            self.assertIn("--export-title-counts", triage_args)

    def test_keep_unsuffixed_selects_shallowest_across_groups_and_skips_untitled(self):
        import project as proj_cli
        from src.title_rules import extract_keep_unsuffixed_ids_for_space

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_tr_top", base_dir=tmp, test_space_key="TESTSP")
            z1 = os.path.join(tmp, "g1.zip")
            z2 = os.path.join(tmp, "g2.zip")
            for zp in (z1, z2):
                with zipfile.ZipFile(zp, "w") as zf:
                    zf.writestr("index.html", "<html></html>")
            add_group(proj_dir, "g1", source_type="zip", pre_source_path=z1)
            add_group(proj_dir, "g2", source_type="zip", pre_source_path=z2)

            # g1: depth=2 に 議事録 x3 + 無題 x3
            g1_deep_notes = [
                PageNode(id=f"aaaa000{i}000000000000000000000000", title="議事録", node_type="page")
                for i in range(1, 4)
            ]
            t1 = PageNode(
                id="00000000000000000000000000000001",
                title="G1 Root",
                node_type="page",
                children=[
                    PageNode(
                        id="00000000000000000000000000000002",
                        title="SubFolder",
                        node_type="page",
                        children=g1_deep_notes,
                    ),
                    PageNode(id="11110000000000000000000000000001", title="無題", node_type="page"),
                    PageNode(id="11110000000000000000000000000002", title="無題", node_type="page"),
                    PageNode(id="11110000000000000000000000000003", title="無題", node_type="page"),
                ],
            )

            # g2: depth=1 に 議事録 (1つは子なしpage, 1つは子2件付きpage, 1つはDBだがskip除外) + 無題 x2
            winner_id = "bbbb0000000000000000000000000002"
            skipped_db_id = "bbbb0000000000000000000000000099"
            t2 = PageNode(
                id="00000000000000000000000000000010",
                title="G2 Root",
                node_type="page",
                children=[
                    PageNode(id="bbbb0000000000000000000000000001", title="議事録", node_type="page"),
                    PageNode(
                        id=winner_id,
                        title="議事録",
                        node_type="page",
                        children=[
                            PageNode(id="c1", title="Child1", node_type="page"),
                            PageNode(id="c2", title="Child2", node_type="page"),
                        ],
                    ),
                    PageNode(id=skipped_db_id, title="議事録", node_type="database"),
                    PageNode(id="11110000000000000000000000000004", title="無題", node_type="page"),
                    PageNode(id="11110000000000000000000000000005", title="無題", node_type="page"),
                ],
            )

            save_step1_cache(default_step1_cache_path([z1], enriched=False), [z1], t1)
            save_step1_cache(default_step1_cache_path([z2], enriched=False), [z2], t2)

            # g1 の _title_counts.json は古い形式 (title_candidates なし) でも Step1 キャッシュから自動補完されること
            legacy_g1_counts = collect_tree_title_counts(t1)
            legacy_g1_counts.pop("title_candidates", None)
            with open(os.path.join(proj_dir, "triage", "g1_title_counts.json"), "w", encoding="utf-8") as f:
                json.dump(legacy_g1_counts, f, ensure_ascii=False)

            # skipped_db_id は triage で skip にする -> 次点の winner_id (depth=1, 子孫2件) が勝つこと
            triage_csv = os.path.join(proj_dir, "triage", "g2_db_triage.csv")
            with open(triage_csv, "w", encoding="utf-8-sig", newline="") as f:
                f.write(f"db_id,db_title,migration_mode\n{skipped_db_id},議事録,skip\n")

            rc = proj_cli.main(["--base-dir", tmp, "finalize-titles", "p_tr_top", "--env", "test", "--threshold", "5"])
            self.assertEqual(rc, 0)

            rules_path = os.path.join(proj_dir, "test", "title_rules.json")
            rules = load_title_rules(rules_path)
            sp_info = rules["spaces"]["TESTSP"]
            self.assertIn("議事録", sp_info["duplicate_titles"])
            self.assertIn("無題", sp_info["duplicate_titles"])
            # 無題は keep_unsuffixed に含まれず全件サフィックス付与
            self.assertNotIn("無題", sp_info["keep_unsuffixed"])
            # 議事録は depth=1 かつ子孫数最大の winner_id が代表に選ばれること
            self.assertEqual(sp_info["keep_unsuffixed"]["議事録"]["notion_id"], winner_id)
            self.assertEqual(sp_info["keep_unsuffixed"]["議事録"]["depth"], 1)
            self.assertEqual(sp_info["keep_unsuffixed"]["議事録"]["group_id"], "g2")

            # 手動書き換えで g1 の特定ページを代表へ差し替えてもそのまま適用されること
            manual_id = "aaaa0001000000000000000000000000"
            sp_info["keep_unsuffixed"]["議事録"]["notion_id"] = manual_id
            with open(rules_path, "w", encoding="utf-8") as f:
                json.dump(rules, f, ensure_ascii=False, indent=2)

            keep_ids = extract_keep_unsuffixed_ids_for_space(load_title_rules(rules_path), space_key="TESTSP")
            self.assertIn(manual_id, keep_ids)

            imp = ConfluenceImporter(
                url="https://example.atlassian.net",
                username="u",
                token="t",
                space_key="TESTSP",
                flagged_duplicate_titles={"議事録", "無題"},
                keep_unsuffixed_ids=keep_ids,
                duplicate_title_threshold=0,
            )
            imp._pre_resolve_duplicate_titles(t1)
            self.assertEqual(g1_deep_notes[0].title, "議事録")
            self.assertEqual(g1_deep_notes[1].title, "議事録 (aaaa0002)")
            self.assertEqual(g1_deep_notes[2].title, "議事録 (aaaa0003)")

    def test_root_collision_below_threshold_is_flagged_and_keeps_root_unsuffixed(self):
        import project as proj_cli
        from src.title_rules import extract_flagged_titles_for_space, extract_keep_unsuffixed_ids_for_space

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = init_project("p_tr_root_col", base_dir=tmp, test_space_key="TESTSP")
            z1 = os.path.join(tmp, "g1.zip")
            z2 = os.path.join(tmp, "g2.zip")
            for zp in (z1, z2):
                with zipfile.ZipFile(zp, "w") as zf:
                    zf.writestr("index.html", "<html></html>")
            add_group(proj_dir, "g1", source_type="zip", pre_source_path=z1)
            add_group(proj_dir, "g2", source_type="zip", pre_source_path=z2)

            deep_abc_id = "aaaa1111000000000000000000000001"
            root_abc_id = "bbbb2222000000000000000000000002"
            d1_xyz_id = "dddd2222000000000000000000000002"
            d2_xyz_id = "dddd1111000000000000000000000001"
            deep_abc = PageNode(id=deep_abc_id, title="ABC", node_type="page")
            d2_xyz = PageNode(id=d2_xyz_id, title="XYZ", node_type="page")
            t1 = PageNode(
                id="00000000000000000000000000000001",
                title="G1 Root",
                node_type="page",
                children=[
                    PageNode(
                        id="00000000000000000000000000000002",
                        title="Folder1",
                        node_type="page",
                        children=[
                            deep_abc,
                            d2_xyz,
                            # depth>=2 同士の少数重複(2件 < 閾値5) は昇格しないこと
                            PageNode(id="cccc1111000000000000000000000001", title="DeepOnly", node_type="page"),
                        ],
                    ),
                ],
            )
            d1_xyz = PageNode(id=d1_xyz_id, title="XYZ", node_type="page")
            root_abc = PageNode(id=root_abc_id, title="ABC", node_type="page")
            t2 = PageNode(
                id=root_abc_id,
                title="ABC",
                node_type="page",
                children=[
                    d1_xyz,
                    PageNode(
                        id="00000000000000000000000000000003",
                        title="Folder2",
                        node_type="page",
                        children=[
                            PageNode(id="cccc2222000000000000000000000002", title="DeepOnly", node_type="page"),
                        ],
                    ),
                ],
            )

            with open(os.path.join(proj_dir, "triage", "g1_title_counts.json"), "w", encoding="utf-8") as f:
                json.dump(collect_tree_title_counts(t1), f, ensure_ascii=False)
            with open(os.path.join(proj_dir, "triage", "g2_title_counts.json"), "w", encoding="utf-8") as f:
                json.dump(collect_tree_title_counts(t2), f, ensure_ascii=False)

            rc = proj_cli.main(["--base-dir", tmp, "finalize-titles", "p_tr_root_col", "--env", "test", "--threshold", "5"])
            self.assertEqual(rc, 0)

            rules_path = os.path.join(proj_dir, "test", "title_rules.json")
            rules = load_title_rules(rules_path)
            sp_info = rules["spaces"]["TESTSP"]

            # 閾値5未満でも depth<=1 と衝突する ABC / XYZ は昇格され、depth>=2 同士の DeepOnly は昇格されない
            self.assertEqual(sp_info["duplicate_titles"].get("ABC"), 2)
            self.assertEqual(sp_info["duplicate_titles"].get("XYZ"), 2)
            self.assertNotIn("DeepOnly", sp_info["duplicate_titles"])
            self.assertEqual(set(sp_info["root_collision_titles"]), {"ABC", "XYZ"})
            self.assertEqual(sp_info["root_collision_count"], 2)
            # 後行グループ(g2)でも depth=0 の root_abc_id / depth=1 の d1_xyz_id がサフィックス無しで保持される
            self.assertEqual(sp_info["keep_unsuffixed"]["ABC"]["notion_id"], root_abc_id)
            self.assertEqual(sp_info["keep_unsuffixed"]["ABC"]["depth"], 0)
            self.assertEqual(sp_info["keep_unsuffixed"]["ABC"]["group_id"], "g2")
            self.assertEqual(sp_info["keep_unsuffixed"]["XYZ"]["notion_id"], d1_xyz_id)
            self.assertEqual(sp_info["keep_unsuffixed"]["XYZ"]["depth"], 1)
            self.assertEqual(sp_info["keep_unsuffixed"]["XYZ"]["group_id"], "g2")

            flagged = extract_flagged_titles_for_space(rules, space_key="TESTSP")
            keep_ids = extract_keep_unsuffixed_ids_for_space(rules, space_key="TESTSP")
            imp = ConfluenceImporter(
                url="https://example.atlassian.net",
                username="u",
                token="t",
                space_key="TESTSP",
                flagged_duplicate_titles=flagged,
                keep_unsuffixed_ids=keep_ids,
                duplicate_title_threshold=0,
            )
            imp._pre_resolve_duplicate_titles(t1)
            imp._pre_resolve_duplicate_titles(t2)
            self.assertEqual(deep_abc.title, "ABC (aaaa1111)")
            self.assertEqual(d2_xyz.title, "XYZ (dddd1111)")
            self.assertEqual(t2.title, "ABC")
            self.assertEqual(d1_xyz.title, "XYZ")
            self.assertEqual(root_abc.title, "ABC")

    def test_pre_resolve_local_threshold_keeps_shallowest_non_untitled_page(self):
        imp = ConfluenceImporter(
            url="https://example.atlassian.net",
            username="u",
            token="t",
            space_key="TESTSP",
            duplicate_title_threshold=3,
        )
        top_page = PageNode(id="11111111000000000000000000000001", title="定例", node_type="page")
        sub_a = PageNode(id="22222222000000000000000000000002", title="定例", node_type="page")
        sub_b = PageNode(id="33333333000000000000000000000003", title="定例", node_type="page")
        folder = PageNode(id="00000000000000000000000000000002", title="Team", node_type="page", children=[sub_a, sub_b])
        root = PageNode(id="00000000000000000000000000000001", title="Root", node_type="page", children=[top_page, folder])

        imp._pre_resolve_duplicate_titles(root)
        self.assertEqual(top_page.title, "定例")
        self.assertEqual(sub_a.title, "定例 (22222222)")
        self.assertEqual(sub_b.title, "定例 (33333333)")


if __name__ == "__main__":
    unittest.main()
