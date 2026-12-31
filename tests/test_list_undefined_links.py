import json
import os
import tempfile
import unittest

from scripts.list_undefined_links import (
    build_scan_snapshot,
    classify_and_collect_undefined_links,
    classify_snapshot_undefined_links,
    extract_adf_undefined_links,
    extract_view_createlinks,
    load_scan_cache,
    patch_adf_undefined_links,
    save_scan_cache,
)


class TestListUndefinedLinks(unittest.TestCase):
    def test_extract_classify_and_patch_adf_undefined_links(self):
        adf_src = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "inlineCard",
                            "attrs": {
                                "url": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP&title=Specs&linkCreation=true&fromPageId=10&unresolvedPageRef=relative"
                            },
                        },
                        {
                            "type": "inlineCard",
                            "attrs": {
                                "url": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP&title=AggRow&linkCreation=true&fromPageId=10&unresolvedPageRef=relative"
                            },
                        },
                        {
                            "type": "text",
                            "text": "DupTitle",
                            "marks": [
                                {
                                    "type": "link",
                                    "attrs": {
                                        "href": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP&title=DupTitle&linkCreation=true&fromPageId=10&unresolvedPageRef=relative"
                                    },
                                }
                            ],
                        },
                        {
                            "type": "text",
                            "text": "Unknown",
                            "marks": [
                                {
                                    "type": "link",
                                    "attrs": {
                                        "href": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP&title=Unknown&linkCreation=true&fromPageId=10&unresolvedPageRef=relative"
                                    },
                                }
                            ],
                        },
                        {
                            "type": "inlineCard",
                            "attrs": {
                                "url": "https://example.atlassian.net/wiki/spaces/SP/pages/20"
                            },
                        },
                    ],
                }
            ],
        }
        pages = [
            {
                "id": "10",
                "title": "Source Page",
                "_links": {"webui": "/spaces/SP/pages/10"},
                "body": {"atlas_doc_format": {"value": json.dumps(adf_src)}},
            },
            {
                "id": "20",
                "title": "Specs (2)",
                "_links": {"webui": "/spaces/SP/pages/20"},
                "body": {"atlas_doc_format": {"value": json.dumps({"type": "doc", "version": 1, "content": []})}},
            },
            {
                "id": "30",
                "title": "DupTitle (2)",
                "_links": {"webui": "/spaces/SP/pages/30"},
                "body": {"atlas_doc_format": {"value": json.dumps({"type": "doc", "version": 1, "content": []})}},
            },
            {
                "id": "31",
                "title": "DupTitle (3)",
                "_links": {"webui": "/spaces/SP/pages/31"},
                "body": {"atlas_doc_format": {"value": json.dumps({"type": "doc", "version": 1, "content": []})}},
            },
        ]

        refs = extract_adf_undefined_links(adf_src, default_space_key="SP")
        self.assertEqual([r["title"] for r in refs], ["Specs", "AggRow", "DupTitle", "Unknown"])

        registry_entries = [
            {
                "notion_id": "n-specs",
                "confluence_id": "20",
                "title": "Specs (2)",
                "raw_title": "Specs",
                "space_key": "SP",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP/pages/20",
                "is_agg": False,
                "aggregated_page_title": "",
            },
            {
                "notion_id": "n-agg",
                "confluence_id": "99",
                "title": "AggRow",
                "raw_title": "AggRow",
                "space_key": "SP",
                "node_type": "database_row",
                "url": "https://example.atlassian.net/wiki/spaces/SP/pages/99#row-agg",
                "is_agg": True,
                "aggregated_page_title": "MyDB - 詳細ページ一覧",
            },
            {
                "notion_id": "n-dup-1",
                "confluence_id": "30",
                "title": "DupTitle (2)",
                "raw_title": "DupTitle",
                "space_key": "SP",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP/pages/30",
                "is_agg": False,
                "aggregated_page_title": "",
            },
            {
                "notion_id": "n-dup-2",
                "confluence_id": "31",
                "title": "DupTitle (3)",
                "raw_title": "DupTitle",
                "space_key": "SP",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP/pages/31",
                "is_agg": False,
                "aggregated_page_title": "",
            },
        ]

        findings = classify_and_collect_undefined_links(
            pages,
            space_key="SP",
            web_base_url="https://example.atlassian.net/wiki",
            registry_entries=registry_entries,
        )
        by_target = {r["target_title"]: r for r in findings}
        self.assertEqual(by_target["Specs"]["classification"], "AUTO_FIX_PAGE")
        self.assertEqual(by_target["Specs"]["fix_url"], "https://example.atlassian.net/wiki/spaces/SP/pages/20")
        self.assertEqual(by_target["AggRow"]["classification"], "AUTO_FIX_AGG_ROW")
        self.assertEqual(by_target["AggRow"]["fix_url"], "https://example.atlassian.net/wiki/spaces/SP/pages/99#row-agg")
        self.assertEqual(by_target["DupTitle"]["classification"], "AMBIGUOUS")
        self.assertEqual(by_target["Unknown"]["classification"], "NOT_FOUND")

        fix_map = {
            ("sp", "specs"): {"url": by_target["Specs"]["fix_url"], "label": "Specs", "mode": "page"},
            ("sp", "aggrow"): {"url": by_target["AggRow"]["fix_url"], "label": "AggRow", "mode": "agg_row"},
        }
        patched, cnt = patch_adf_undefined_links(adf_src, fix_map, default_space_key="SP")
        self.assertEqual(cnt, 2)
        elems = patched["content"][0]["content"]
        self.assertEqual(elems[0]["type"], "inlineCard")
        self.assertEqual(elems[0]["attrs"]["url"], "https://example.atlassian.net/wiki/spaces/SP/pages/20")
        self.assertEqual(elems[1]["type"], "text")
        self.assertEqual(elems[1]["marks"][0]["attrs"]["href"], "https://example.atlassian.net/wiki/spaces/SP/pages/99#row-agg")
        self.assertIn("createpage.action", elems[2]["marks"][0]["attrs"]["href"])
        self.assertIn("createpage.action", elems[3]["marks"][0]["attrs"]["href"])

    def test_cross_space_fallback_resolves_unique_and_flags_ambiguous(self):
        adf_src = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "text",
                            "text": "CrossAgg",
                            "marks": [{"type": "link", "attrs": {"href": "/wiki/pages/createpage.action?spaceKey=SP_A&title=CrossAgg"}}],
                        },
                        {
                            "type": "text",
                            "text": "CrossDB",
                            "marks": [{"type": "link", "attrs": {"href": "/wiki/pages/createpage.action?spaceKey=SP_A&title=CrossDB"}}],
                        },
                        {
                            "type": "text",
                            "text": "CrossDup",
                            "marks": [{"type": "link", "attrs": {"href": "/wiki/pages/createpage.action?spaceKey=SP_A&title=CrossDup"}}],
                        },
                    ],
                }
            ],
        }
        pages = [{"id": "10", "title": "Agg Source", "body": {"atlas_doc_format": {"value": json.dumps(adf_src)}}}]
        registry_entries = [
            {
                "notion_id": "n-cagg",
                "confluence_id": "201",
                "title": "CrossAgg",
                "raw_title": "CrossAgg",
                "space_key": "SP_B",
                "node_type": "database_row",
                "url": "https://example.atlassian.net/wiki/spaces/SP_B/pages/201#row-cagg",
                "is_agg": True,
                "aggregated_page_title": "DB B - 詳細ページ一覧",
            },
            {
                "notion_id": "n-cdb",
                "confluence_id": "301",
                "title": "CrossDB",
                "raw_title": "CrossDB",
                "space_key": "SP_C",
                "node_type": "database",
                "url": "https://example.atlassian.net/wiki/spaces/SP_C/database/301",
                "is_agg": False,
                "aggregated_page_title": "",
            },
            {
                "notion_id": "n-dup-b",
                "confluence_id": "401",
                "title": "CrossDup",
                "raw_title": "CrossDup",
                "space_key": "SP_B",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP_B/pages/401",
                "is_agg": False,
                "aggregated_page_title": "",
            },
            {
                "notion_id": "n-dup-c",
                "confluence_id": "402",
                "title": "CrossDup",
                "raw_title": "CrossDup",
                "space_key": "SP_C",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP_C/pages/402",
                "is_agg": False,
                "aggregated_page_title": "",
            },
        ]
        findings = classify_and_collect_undefined_links(
            pages,
            space_key="SP_A",
            web_base_url="https://example.atlassian.net/wiki",
            registry_entries=registry_entries,
            verify_page_exists=lambda _cid: True,
            verify_database_exists=lambda _cid: True,
        )
        by_t = {r["target_title"]: r for r in findings}
        self.assertEqual(by_t["CrossAgg"]["classification"], "AUTO_FIX_AGG_ROW")
        self.assertEqual(by_t["CrossAgg"]["fix_url"], "https://example.atlassian.net/wiki/spaces/SP_B/pages/201#row-cagg")
        self.assertIn("CROSS_SPACE:SP_B", by_t["CrossAgg"]["note"])
        self.assertEqual(by_t["CrossDB"]["classification"], "AUTO_FIX_DATABASE")
        self.assertEqual(by_t["CrossDB"]["fix_url"], "https://example.atlassian.net/wiki/spaces/SP_C/database/301")
        self.assertIn("CROSS_SPACE:SP_C", by_t["CrossDB"]["note"])
        self.assertEqual(by_t["CrossDup"]["classification"], "AMBIGUOUS")

    def test_cache_roundtrip_and_false_positive_guards(self):
        adf_src = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "inlineCard",
                            "attrs": {
                                "url": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP&title=LivePage&linkCreation=true&fromPageId=10&unresolvedPageRef=relative"
                            },
                        },
                        {
                            "type": "inlineCard",
                            "attrs": {
                                "url": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP&title=ViewOk&linkCreation=true&fromPageId=10&unresolvedPageRef=relative"
                            },
                        },
                        {
                            "type": "inlineCard",
                            "attrs": {
                                "url": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP&title=TrueBroken&linkCreation=true&fromPageId=10&unresolvedPageRef=relative"
                            },
                        },
                    ],
                }
            ],
        }
        pages = [
            {"id": "10", "title": "Src", "_links": {"webui": "/spaces/SP/pages/10"}, "body": {"atlas_doc_format": {"value": json.dumps(adf_src)}}},
            {"id": "20", "title": "LivePage", "_links": {"webui": "/spaces/SP/pages/20"}, "body": {"atlas_doc_format": {"value": "{}"}}},
            {"id": "30", "title": "ViewOk (2)", "_links": {"webui": "/spaces/SP/pages/30"}, "body": {"atlas_doc_format": {"value": "{}"}}},
            {"id": "40", "title": "TrueBroken (2)", "_links": {"webui": "/spaces/SP/pages/40"}, "body": {"atlas_doc_format": {"value": "{}"}}},
        ]
        snap = build_scan_snapshot(pages, space_key="SP", space_id="sp-1")
        with tempfile.TemporaryDirectory() as tmp:
            cp = os.path.join(tmp, "cache.json")
            save_scan_cache(cp, snap)
            loaded = load_scan_cache(cp, expected_space_key="SP")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["page_count"], 4)
        self.assertEqual(len(loaded["pages_with_createpage"]), 1)

        reg = [
            {"notion_id": "n-v", "confluence_id": "30", "title": "ViewOk (2)", "raw_title": "ViewOk", "space_key": "SP", "node_type": "page", "url": "", "is_agg": False, "aggregated_page_title": ""},
            {"notion_id": "n-t", "confluence_id": "40", "title": "TrueBroken (2)", "raw_title": "TrueBroken", "space_key": "SP", "node_type": "page", "url": "", "is_agg": False, "aggregated_page_title": ""},
        ]
        view_html = (
            '<p><a href="/wiki/spaces/SP/pages/30">ViewOk</a> '
            '<a class="createlink" href="/wiki/pages/createpage.action?spaceKey=SP&amp;title=TrueBroken&amp;linkCreation=true&amp;fromPageId=10">TrueBroken</a></p>'
        )
        self.assertEqual(extract_view_createlinks(view_html, "SP"), {("sp", "truebroken")})

        findings = classify_snapshot_undefined_links(
            loaded,
            space_key="SP",
            web_base_url="https://example.atlassian.net/wiki",
            registry_entries=reg,
            fetch_view_html=lambda pid: view_html if pid == "10" else "",
        )
        by_t = {r["target_title"]: r for r in findings}
        self.assertEqual(by_t["LivePage"]["classification"], "FALSE_POSITIVE_EXISTS_LIVE")
        self.assertEqual(by_t["ViewOk"]["classification"], "FALSE_POSITIVE_VIEW_OK")
        self.assertEqual(by_t["TrueBroken"]["classification"], "AUTO_FIX_PAGE")

    def test_database_and_registry_base_classification(self):
        adf_src = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "inlineCard",
                            "attrs": {"url": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP&title=TaskDB&linkCreation=true&fromPageId=10&unresolvedPageRef=relative"},
                        },
                        {
                            "type": "inlineCard",
                            "attrs": {"url": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP&title=WrappedDB&linkCreation=true&fromPageId=10&unresolvedPageRef=relative"},
                        },
                        {
                            "type": "inlineCard",
                            "attrs": {"url": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP&title=RowBase&linkCreation=true&fromPageId=10&unresolvedPageRef=relative"},
                        },
                    ],
                }
            ],
        }
        pages = [
            {"id": "10", "title": "Src", "_links": {"webui": "/spaces/SP/pages/10"}, "body": {"atlas_doc_format": {"value": json.dumps(adf_src)}}},
            {"id": "500", "title": "WrappedDB", "_links": {"webui": "/spaces/SP/pages/500"}, "body": {"atlas_doc_format": {"value": "{}"}}},
        ]
        # Note: WrappedDB live page title is intentionally different so it doesn't hit FALSE_POSITIVE_EXISTS_LIVE
        pages[1]["title"] = "WrappedDB Wrapper"
        reg = [
            {
                "notion_id": "db-1",
                "confluence_id": "901",
                "title": "TaskDB (2)",
                "raw_title": "TaskDB",
                "space_key": "SP",
                "node_type": "database",
                "url": "https://example.atlassian.net/wiki/spaces/SP/database/901",
                "is_agg": False,
                "aggregated_page_title": "",
                "wrapper_page_id": "",
            },
            {
                "notion_id": "db-2",
                "confluence_id": "902",
                "title": "WrappedDB (DB)",
                "raw_title": "WrappedDB",
                "space_key": "SP",
                "node_type": "database",
                "url": "https://example.atlassian.net/wiki/spaces/SP/database/902",
                "is_agg": False,
                "aggregated_page_title": "",
                "wrapper_page_id": "500",
            },
            {
                "notion_id": "row-1",
                "confluence_id": "601",
                "title": "RowBase (2)",
                "raw_title": "RowBase (2)",
                "space_key": "SP",
                "node_type": "database_row",
                "url": "https://example.atlassian.net/wiki/spaces/SP/pages/601",
                "is_agg": False,
                "aggregated_page_title": "",
                "wrapper_page_id": "",
            },
        ]
        findings = classify_and_collect_undefined_links(
            pages,
            space_key="SP",
            web_base_url="https://example.atlassian.net/wiki",
            registry_entries=reg,
            verify_database_exists=lambda cid: cid in ("901", "902"),
        )
        by_t = {r["target_title"]: r for r in findings}
        self.assertEqual(by_t["TaskDB"]["classification"], "AUTO_FIX_DATABASE")
        self.assertEqual(by_t["TaskDB"]["fix_url"], "https://example.atlassian.net/wiki/spaces/SP/database/901")
        self.assertEqual(by_t["WrappedDB"]["classification"], "AUTO_FIX_DATABASE")
        self.assertEqual(by_t["WrappedDB"]["fix_url"], "https://example.atlassian.net/wiki/spaces/SP/pages/500")
        self.assertEqual(by_t["RowBase"]["classification"], "CANDIDATE_REGISTRY_BASE")

    def test_group_by_parent_db_aggregates_detail_chunks_and_skips_false_positives(self):
        import json
        import os
        import tempfile
        from scripts.list_undefined_links import (
            aggregate_findings_by_parent_db,
            build_detail_page_to_parent_db_map,
            build_node_to_group_map,
        )

        with tempfile.TemporaryDirectory() as tmp:
            reg_path = os.path.join(tmp, "registry.json")
            run_dir = os.path.join(tmp, "test", "runs", "20261229_G1_pre")
            os.makedirs(run_dir, exist_ok=True)
            with open(os.path.join(run_dir, "run_manifest.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "group_id": "G1",
                        # auto-split再開で G1 の run_manifest に G2 の DB が混入したケースを再現
                        "created_nodes": [
                            {"confluence_id": "1001", "notion_id": "db-aaa"},
                            {"confluence_id": "950", "notion_id": "db-legacy"},
                        ],
                    },
                    f,
                )
            snap_dir = os.path.join(tmp, "test", "snapshots")
            os.makedirs(snap_dir, exist_ok=True)
            with open(os.path.join(snap_dir, "G2_pre_snapshot.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {"nodes": {"db-legacy": {"notion_id": "db-legacy", "confluence_id": "950", "node_type": "database"}}},
                    f,
                )
            triage_dir = os.path.join(tmp, "triage")
            os.makedirs(triage_dir, exist_ok=True)
            with open(os.path.join(triage_dir, "G1_db_triage.csv"), "w", encoding="utf-8") as f:
                f.write("db_id,migration_mode\ndb-legacy,skip\n")
            with open(os.path.join(triage_dir, "G2_db_triage.csv"), "w", encoding="utf-8") as f:
                f.write("db_id,migration_mode\ndb-legacy,native\n")
            with open(os.path.join(triage_dir, "G9_OTHER_db_triage.csv"), "w", encoding="utf-8") as f:
                f.write("db_id,migration_mode\ndb-legacy,native\n")
            with open(os.path.join(tmp, "groups.csv"), "w", encoding="utf-8") as f:
                f.write(
                    "group_id,test_confluence_space_key\n"
                    "G1,SP\n"
                    "G2,SP\n"
                    "G9_OTHER,OTHER_SP\n"
                )
            with open(reg_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "nodes": {
                            "db-aaa": {
                                "notion_id": "db-aaa",
                                "confluence_id": "900",
                                "title": "Tasks",
                                "node_type": "database",
                                "space_key": "SP",
                                "aggregated_detail_page_id": "1001",
                                "aggregated_detail_page_title": "Tasks - 詳細ページ一覧 (1/2)",
                                "aggregated_detail_pages": [
                                    {"confluence_id": "1001", "title": "Tasks - 詳細ページ一覧 (1/2)"},
                                    {"confluence_id": "1002", "title": "Tasks - 詳細ページ一覧 (2/2)"},
                                ],
                            },
                            "db-legacy": {
                                "notion_id": "db-legacy",
                                "confluence_id": "950",
                                "title": "LegacyDB (DB)",
                                "raw_title": "LegacyDB",
                                "node_type": "database",
                                "space_key": "SP",
                            },
                        }
                    },
                    f,
                )
            dmap = build_detail_page_to_parent_db_map([reg_path], default_space_key="SP")
            gmap = build_node_to_group_map(tmp, env="test", space_key="SP")
            findings = [
                {"classification": "NOT_FOUND", "source_id": "1001", "source_title": "Tasks - 詳細ページ一覧 (1/2)", "target_title": "Ext A", "count": 2},
                {"classification": "AUTO_FIX_AGG_ROW", "source_id": "1002", "source_title": "Tasks - 詳細ページ一覧 (2/2)", "target_title": "Row 1", "count": 1},
                {"classification": "NOT_FOUND", "source_id": "2001", "source_title": "[TEST] LegacyDB - 詳細ページ一覧 (1/3)", "target_title": "Untitled", "count": 3},
                {"classification": "NOT_FOUND", "source_id": "3001", "source_title": "Standalone Page", "target_title": "Ext B", "count": 1},
                {"classification": "FALSE_POSITIVE_VIEW_OK", "source_id": "1001", "source_title": "Tasks - 詳細ページ一覧 (1/2)", "target_title": "Ignored", "count": 5},
            ]
            grouped = aggregate_findings_by_parent_db(findings, dmap, node_to_group_map=gmap)
            self.assertEqual(len(grouped), 3)
            self.assertEqual(grouped[0]["db_title"], "Tasks")
            self.assertEqual(grouped[0]["group_ids"], ["G1"])
            self.assertEqual(grouped[0]["db_notion_id"], "db-aaa")
            self.assertEqual(grouped[0]["total_links"], 2)
            self.assertEqual(grouped[0]["total_occurrences"], 3)
            self.assertEqual(grouped[0]["source_page_count"], 2)
            self.assertEqual(grouped[0]["counts_by_cls"], {"NOT_FOUND": 1, "AUTO_FIX_AGG_ROW": 1})
            self.assertEqual(grouped[1]["db_title"], "LegacyDB (DB)")
            self.assertEqual(grouped[1]["group_ids"], ["G2"])
            self.assertEqual(grouped[1]["db_notion_id"], "db-legacy")
            self.assertEqual(grouped[1]["db_confluence_id"], "950")
            self.assertEqual(grouped[2]["is_other"], True)
            self.assertEqual(grouped[2]["db_title"], "(非詳細ページ / その他)")

    def test_apply_is_blocked_and_redirects_to_notion_resolver(self):
        import io
        from contextlib import redirect_stderr
        from scripts.list_undefined_links import main

        buf = io.StringIO()
        with redirect_stderr(buf):
            rc = main(["my_proj", "--env", "prod", "--space-key", "SP1", "--apply"])
        self.assertEqual(rc, 2)
        err = buf.getvalue()
        self.assertIn("resolve_undefined_links_via_notion.py my_proj --env prod --space-key SP1 --apply", err)

    def test_get_project_space_keys_returns_unique_env_spaces(self):
        from src.project_manager import get_project_space_keys, save_groups, save_project_config

        with tempfile.TemporaryDirectory() as tmp:
            save_project_config(
                tmp,
                {
                    "project_id": "demo",
                    "environments": {
                        "test": {"confluence_space_key": "TESTDEF"},
                        "prod": {"confluence_space_key": "PRODDEF"},
                    },
                },
            )
            save_groups(
                tmp,
                [
                    {"group_id": "g1", "confluence_space_key": "", "test_confluence_space_key": ""},
                    {"group_id": "g2", "confluence_space_key": "PRODA", "test_confluence_space_key": "TESTA"},
                    {"group_id": "g3", "confluence_space_key": "PRODA", "test_confluence_space_key": ""},
                    {"group_id": "g4", "confluence_space_key": "PRODB", "test_confluence_space_key": "TESTB"},
                ],
            )
            self.assertEqual(get_project_space_keys(tmp, env="prod"), ["PRODDEF", "PRODA", "PRODB"])
            self.assertEqual(get_project_space_keys(tmp, env="test"), ["TESTDEF", "TESTA", "TESTB"])


if __name__ == "__main__":
    unittest.main()
