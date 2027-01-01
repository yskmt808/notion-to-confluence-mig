import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from scripts.repair_cross_space_links import (
    build_registry_space_index,
    main as repair_main,
    repair_cross_space_links_in_storage,
    run_repair,
)
from src.converter import NotionToConfluenceConverter, format_ri_page
from src.extractor import PageNode
from src.importer import ConfluenceImporter
from src.registry import (
    extract_space_key_from_url,
    load_external_registry_maps,
    load_registry_file,
    merge_nodes_into_registry,
    save_registry_file,
)


class TestRegistrySpaceKeyResolution(unittest.TestCase):
    def test_extract_space_key_from_url(self):
        self.assertEqual(
            extract_space_key_from_url("https://example.atlassian.net/wiki/spaces/SPACEA/pages/12345"),
            "SPACEA",
        )
        self.assertEqual(
            extract_space_key_from_url("https://example.atlassian.net/wiki/spaces/~712020abc/database/999"),
            "~712020abc",
        )
        self.assertEqual(
            extract_space_key_from_url("https://example.atlassian.net/wiki/spaces/TEAM%20A/pages/1"),
            "TEAM A",
        )
        self.assertEqual(extract_space_key_from_url(""), "")

    def test_load_registry_preserves_url_space_key_over_default(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            with open(reg_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "nodes": {
                            "aaaa1111222233334444555566667777": {
                                "notion_id": "aaaa1111222233334444555566667777",
                                "title": "Cross Space Page",
                                "confluence_id": "101",
                                "space_key": "",
                                "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/101",
                                "node_type": "page",
                            }
                        }
                    },
                    f,
                )
            reg = load_registry_file(reg_path, default_space_key="SPACEB")
            self.assertEqual(reg["nodes"]["aaaa1111222233334444555566667777"]["space_key"], "SPACEA")
            ext_map, _ = load_external_registry_maps([reg_path], default_space_key="SPACEB")
            self.assertEqual(ext_map["aaaa1111222233334444555566667777"]["space_key"], "SPACEA")

    def test_merge_nodes_infers_space_key_from_url_before_default(self):
        reg_data = {"nodes": {}}
        merge_nodes_into_registry(
            reg_data,
            {
                "bbbb1111222233334444555566667777": {
                    "notion_id": "bbbb1111222233334444555566667777",
                    "title": "From Space C",
                    "confluence_id": "202",
                    "url": "https://example.atlassian.net/wiki/spaces/SPACEC/pages/202",
                    "node_type": "page",
                }
            },
            space_key="SPACEB",
        )
        self.assertEqual(reg_data["nodes"]["bbbb1111222233334444555566667777"]["space_key"], "SPACEC")


class TestConverterCrossSpaceLinks(unittest.TestCase):
    def _make_converter(self) -> NotionToConfluenceConverter:
        conv = NotionToConfluenceConverter()
        conv.space_key = "SPACEB"
        conv.confluence_base_url = "https://example.atlassian.net/wiki"
        conv.migration_map = {
            "11111111222233334444555566667777": {
                "notion_id": "11111111222233334444555566667777",
                "title": "Same Space Page",
                "confluence_id": "10",
                "space_key": "SPACEB",
                "url": "https://example.atlassian.net/wiki/spaces/SPACEB/pages/10",
                "node_type": "page",
            }
        }
        conv.external_migration_map = {
            "aaaa1111222233334444555566667777": {
                "notion_id": "aaaa1111222233334444555566667777",
                "title": "Remote Page",
                "confluence_id": "20",
                "space_key": "SPACEA",
                "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/20",
                "node_type": "page",
            },
            "bbbb1111222233334444555566667777": {
                "notion_id": "bbbb1111222233334444555566667777",
                "title": "Shared Title",
                "confluence_id": "21",
                "space_key": "SPACEA",
                "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/21",
                "node_type": "page",
            },
            "cccc1111222233334444555566667777": {
                "notion_id": "cccc1111222233334444555566667777",
                "title": "Remote DB (DB)",
                "confluence_id": "30",
                "space_key": "SPACEA",
                "url": "https://example.atlassian.net/wiki/spaces/SPACEA/database/30",
                "node_type": "database",
                "wrapper_page_id": "31",
            },
            "cccc1111222233334444555566667777__wrapper": {
                "notion_id": "cccc1111222233334444555566667777__wrapper",
                "title": "Remote DB",
                "confluence_id": "31",
                "space_key": "SPACEA",
                "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/31",
                "node_type": "page",
            },
            "dddd1111222233334444555566667777": {
                "notion_id": "dddd1111222233334444555566667777",
                "title": "Remote Row",
                "confluence_id": "40",
                "space_key": "SPACEA",
                "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/40#row-dddd",
                "node_type": "database_row",
                "aggregated_page_title": "Remote Agg Details",
                "aggregated_anchor": "row-dddd",
            },
            "eeee1111222233334444555566667777": {
                "notion_id": "eeee1111222233334444555566667777",
                "title": "URL Inferred Page",
                "confluence_id": "50",
                "url": "https://example.atlassian.net/wiki/spaces/SPACEC/pages/50",
                "node_type": "page",
            },
        }
        return conv

    def test_format_ri_page_rules(self):
        self.assertEqual(
            format_ri_page("Foo", target_space_key="SPACEA", current_space_key="SPACEB"),
            '<ri:page ri:space-key="SPACEA" ri:content-title="Foo" />',
        )
        self.assertEqual(
            format_ri_page("Foo", target_space_key="SPACEB", current_space_key="SPACEB"),
            '<ri:page ri:content-title="Foo" />',
        )
        self.assertEqual(
            format_ri_page("Foo", target_space_key="SPACEA", current_space_key=""),
            '<ri:page ri:content-title="Foo" />',
        )

    def test_rich_text_links_and_mentions_cross_space(self):
        conv = self._make_converter()
        conv.current_node_id = "99999999888877776666555544443333"
        conv.current_page_title = "Shared Title"

        # 1. Cross-space inline link
        out_remote = conv.convert_rich_text([
            {
                "type": "text",
                "text": {"content": "Go", "link": {"url": "https://www.notion.so/aaaa1111222233334444555566667777"}},
                "plain_text": "Go",
                "annotations": {},
            }
        ])
        self.assertIn('<ri:page ri:space-key="SPACEA" ri:content-title="Remote Page" />', out_remote)

        # 2. Same-space inline link omits ri:space-key
        out_same = conv.convert_rich_text([
            {
                "type": "text",
                "text": {"content": "Local", "link": {"url": "https://www.notion.so/11111111222233334444555566667777"}},
                "plain_text": "Local",
                "annotations": {},
            }
        ])
        self.assertIn('<ri:page ri:content-title="Same Space Page" />', out_same)
        self.assertNotIn("ri:space-key", out_same)

        # 3. Same-title page in another space is NOT treated as self-page; custom label omits inline card
        out_shared = conv.convert_rich_text([
            {
                "type": "text",
                "text": {"content": "Other Shared", "link": {"url": "https://www.notion.so/bbbb1111222233334444555566667777"}},
                "plain_text": "Other Shared",
                "annotations": {},
            }
        ])
        self.assertNotIn('ac:card-appearance="inline"', out_shared)
        self.assertIn('<ri:page ri:space-key="SPACEA" ri:content-title="Shared Title" />', out_shared)

        # 3b. Matching display label == target title gets inline card
        out_shared_exact = conv.convert_rich_text([
            {
                "type": "text",
                "text": {"content": "Shared Title", "link": {"url": "https://www.notion.so/bbbb1111222233334444555566667777"}},
                "plain_text": "Shared Title",
                "annotations": {},
            }
        ])
        self.assertIn('ac:card-appearance="inline"', out_shared_exact)
        self.assertIn('<ri:page ri:space-key="SPACEA" ri:content-title="Shared Title" />', out_shared_exact)

        # 4. Page mention
        out_mention = conv.convert_rich_text([
            {
                "type": "mention",
                "mention": {"type": "page", "page": {"id": "aaaa1111-2222-3333-4444-555566667777"}},
                "plain_text": "@Remote Page",
            }
        ])
        self.assertIn('<ri:page ri:space-key="SPACEA" ri:content-title="Remote Page" />', out_mention)

        # 5. Database mention (wrapper page in SPACEA)
        out_db_mention = conv.convert_rich_text([
            {
                "type": "mention",
                "mention": {"type": "database", "database": {"id": "cccc1111-2222-3333-4444-555566667777"}},
                "plain_text": "@Remote DB",
            }
        ])
        self.assertIn('<ri:page ri:space-key="SPACEA" ri:content-title="Remote DB" />', out_db_mention)

        # 6. Aggregated row link in another space (prefers pageId-based URL + anchor over ri:page)
        out_agg = conv.convert_rich_text([
            {
                "type": "text",
                "text": {"content": "Row Ref", "link": {"url": "https://www.notion.so/dddd1111222233334444555566667777"}},
                "plain_text": "Row Ref",
                "annotations": {},
            }
        ])
        self.assertEqual(
            out_agg,
            '<a href="https://example.atlassian.net/wiki/spaces/SPACEA/pages/40#row-dddd">Row Ref</a>',
        )

    def test_properties_blocks_and_backlinks_cross_space(self):
        conv = self._make_converter()

        # URL property resolves external_migration_map (including URL-inferred space_key)
        prop_url = conv.format_property_for_confluence(
            {"type": "url", "url": "https://www.notion.so/eeee1111222233334444555566667777"}
        )
        self.assertIn('<ri:page ri:space-key="SPACEC" ri:content-title="URL Inferred Page" />', prop_url)

        # Relation property
        prop_rel = conv.format_property_for_confluence(
            {"type": "relation", "relations": [{"id": "aaaa1111222233334444555566667777"}]}
        )
        self.assertIn('<ri:page ri:space-key="SPACEA" ri:content-title="Remote Page" />', prop_rel)

        # child_page and link_to_page blocks (both consult external_migration_map)
        block_html = conv.blocks_to_storage_format([
            {"id": "aaaa1111222233334444555566667777", "type": "child_page", "child_page": {"title": "Remote Page"}},
            {"id": "ltp-1", "type": "link_to_page", "link_to_page": {"page_id": "eeee1111222233334444555566667777"}},
        ])
        self.assertIn('<ri:page ri:space-key="SPACEA" ri:content-title="Remote Page" />', block_html)
        self.assertIn('<ri:page ri:space-key="SPACEC" ri:content-title="URL Inferred Page" />', block_html)

        # Backlinks without explicit URL
        node = PageNode(id="cur-1", title="Current", node_type="page", blocks=[])
        page_html = conv.generate_page_content(
            node,
            incoming_links=[{"title": "Caller Page", "space_key": "SPACEA"}],
        )
        self.assertIn('<ri:page ri:space-key="SPACEA" ri:content-title="Caller Page" />', page_html)


class TestImporterBackwardResolveCrossSpace(unittest.TestCase):
    def test_backward_resolve_emits_ri_space_key_using_source_page_space(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            target_nid = "aaaa1111222233334444555566667777"
            save_registry_file(
                reg_path,
                {
                    "nodes": {
                        target_nid: {
                            "notion_id": target_nid,
                            "title": "Target In SpaceA",
                            "confluence_id": "200",
                            "space_key": "SPACEA",
                            "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/200",
                            "node_type": "page",
                        }
                    },
                    "unresolved_references": [
                        {
                            "id": "u-cross1",
                            "marker_id": "u-cross1",
                            "ref_type": "page_link",
                            "source_confluence_id": "900",
                            "source_notion_id": "src-1",
                            "target_notion_id": target_nid,
                            "link_label": "See Target",
                        }
                    ],
                    "resolved_references": [],
                },
            )
            with patch("src.importer.ConfluenceClient") as mock_cls:
                client = mock_cls.return_value
                client.base_url = "https://example.atlassian.net/wiki"
                client.web_url = "https://example.atlassian.net/wiki"
                client.get_page_by_id.return_value = {
                    "id": "900",
                    "title": "Old Page In SpaceB",
                    "version": {"number": 3},
                    "space": {"key": "SPACEB"},
                    "body": {
                        "storage": {
                            "value": (
                                '<p><ac:structured-macro ac:name="anchor">'
                                '<ac:parameter ac:name="">unresolved-start:u-cross1</ac:parameter>'
                                '</ac:structured-macro><span>placeholder</span>'
                                '<ac:structured-macro ac:name="anchor">'
                                '<ac:parameter ac:name="">unresolved-end:u-cross1</ac:parameter>'
                                '</ac:structured-macro></p>'
                            )
                        }
                    },
                }

                imp = ConfluenceImporter(
                    url="https://example.atlassian.net/wiki",
                    username="u",
                    token="t",
                    space_key="SPACEA",  # Current run is SPACEA, but old page is in SPACEB!
                    page_workers=1,
                    registry_path=reg_path,
                )
                count = imp.resolve_pending_external_references(scope="all")
                self.assertEqual(count, 1)
                updated_body = client.update_page.call_args.kwargs["body"]
                self.assertIn(
                    '<ri:page ri:space-key="SPACEA" ri:content-title="Target In SpaceA" />',
                    updated_body,
                )
                self.assertIn("<ac:link-body>See Target</ac:link-body>", updated_body)

    def test_render_resolved_reference_db_fallback_url_and_wrapper(self):
        with patch("src.importer.ConfluenceClient") as mock_cls:
            client = mock_cls.return_value
            client.base_url = "https://example.atlassian.net/wiki"
            client.web_url = "https://example.atlassian.net/wiki"
            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SPACEB",
                page_workers=1,
            )
            db_id = "cccc1111222233334444555566667777"
            imp.external_migration_map = {
                db_id: {
                    "notion_id": db_id,
                    "title": "OtherDB (DB)",
                    "confluence_id": "300",
                    "space_key": "SPACEA",
                    "node_type": "database",
                    "wrapper_page_id": "301",
                },
                f"{db_id}__wrapper": {
                    "notion_id": f"{db_id}__wrapper",
                    "title": "OtherDB",
                    "confluence_id": "301",
                    "space_key": "SPACEA",
                    "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/301",
                    "node_type": "page",
                },
            }
            imp.converter.external_migration_map = imp.external_migration_map

            html_view = imp._render_resolved_reference_html(
                {"ref_type": "db_view", "target_notion_id": db_id},
                imp.external_migration_map[db_id],
                source_space_key="SPACEB",
            )
            self.assertIn("/spaces/SPACEA/database/300", html_view)

            html_simple = imp._render_resolved_reference_html(
                {
                    "ref_type": "link_to_page_db",
                    "target_notion_id": db_id,
                    "link_label": "OtherDB",
                    "is_simple_link": True,
                },
                imp.external_migration_map[db_id],
                source_space_key="SPACEB",
            )
            self.assertIn('<ri:page ri:space-key="SPACEA" ri:content-title="OtherDB" />', html_simple)

            # Same space omits ri:space-key
            html_same = imp._render_resolved_reference_html(
                {
                    "ref_type": "page_link",
                    "target_notion_id": "x",
                    "link_label": "Same",
                },
                {"title": "Same", "space_key": "SPACEB", "confluence_id": "1"},
                source_space_key="SPACEB",
            )
            self.assertIn('<ri:page ri:content-title="Same" />', html_same)
            self.assertNotIn("ri:space-key", html_same)

    def test_cross_space_aggregated_db_row_link_resolution(self):
        row_id = "dddd1111222233334444555566667777"
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            save_registry_file(
                reg_path,
                {
                    "nodes": {
                        row_id: {
                            "notion_id": row_id,
                            "title": "Agg Record A",
                            "confluence_id": "500",
                            "space_key": "SPACEA",
                            "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/500#row-dddd1111222233334444555566667777",
                            "node_type": "database_row",
                            "aggregated_page_title": "DB A - 詳細ページ一覧",
                            "aggregated_anchor": f"row-{row_id}",
                        }
                    },
                    "unresolved_references": [],
                    "resolved_references": [],
                },
            )
            with patch("src.importer.ConfluenceClient") as mock_cls:
                client = mock_cls.return_value
                client.base_url = "https://example.atlassian.net/wiki"
                client.web_url = "https://example.atlassian.net/wiki"
                client.get_page_by_title.return_value = None
                imp = ConfluenceImporter(
                    url="https://example.atlassian.net/wiki",
                    username="u",
                    token="t",
                    space_key="SPACEB",
                    page_workers=1,
                    registry_path=reg_path,
                )

                # 1. _resolve_remote_page finds database_row in external_migration_map
                resolved = imp._resolve_remote_page(candidate_ids=[row_id], candidate_title="Agg Record A")
                self.assertIsNotNone(resolved)
                self.assertEqual(resolved["aggregated_page_title"], "DB A - 詳細ページ一覧")
                self.assertEqual(resolved["space_key"], "SPACEA")
                client.get_page_by_title.assert_not_called()

                # 2. resolve_external_references clears _is_unresolved_external_page on inline link to aggregated DB row
                page = PageNode(
                    id="src-b-1",
                    title="Page In B",
                    node_type="page",
                    blocks=[
                        {
                            "id": "blk-1",
                            "type": "paragraph",
                            "paragraph": {
                                "rich_text": [
                                    {
                                        "type": "text",
                                        "text": {"content": "Open Record", "link": {"url": f"https://www.notion.so/{row_id}"}},
                                        "plain_text": "Open Record",
                                        "_is_unresolved_external_page": True,
                                    }
                                ]
                            },
                        }
                    ],
                )
                imp._resolve_external_and_remote_references(page)
                rt = page.blocks[0]["paragraph"]["rich_text"][0]
                self.assertNotIn("_is_unresolved_external_page", rt)

                # 3. Converter renders cross-space anchor link (NOT raw Notion URL)
                out_html = imp.converter.convert_rich_text([rt])
                self.assertEqual(
                    out_html,
                    f'<a href="https://example.atlassian.net/wiki/spaces/SPACEA/pages/500#row-{row_id}">Open Record</a>',
                )
                self.assertNotIn("notion.so", out_html)

                # 4. Even if stale _is_unresolved_external_page=True remains, resolved target_info still renders cross-space link
                out_stale = imp.converter.convert_rich_text([
                    {
                        "type": "text",
                        "text": {"content": "Stale Flag Record", "link": {"url": f"https://www.notion.so/{row_id}"}},
                        "plain_text": "Stale Flag Record",
                        "_is_unresolved_external_page": True,
                    }
                ])
                self.assertEqual(
                    out_stale,
                    f'<a href="https://example.atlassian.net/wiki/spaces/SPACEA/pages/500#row-{row_id}">Stale Flag Record</a>',
                )
                self.assertNotIn("notion.so", out_stale)

    def test_unmigrated_cross_group_refs_emit_unresolved_markers_and_resolve_inline_db(self):
        conv = NotionToConfluenceConverter()
        conv.emit_unresolved_markers = True
        conv.space_key = "SPACEA"
        conv.current_node_id = "11111111111111111111111111111111"
        conv.current_page_title = "Source Page"
        conv.id_to_title_map = {
            "22222222222222222222222222222222": "Future Agg Row",
            "33333333333333333333333333333333": "Future DB",
            "44444444444444444444444444444444": "Future Inline Link",
            "55555555555555555555555555555555": "Future LTP Target",
        }
        # 1. mention page (unmigrated)
        m_page = conv.convert_rich_text([{
            "type": "mention",
            "mention": {"type": "page", "page": {"id": "22222222-2222-2222-2222-222222222222"}},
            "plain_text": "@Future Agg Row",
        }])
        self.assertIn("unresolved-start:", m_page)
        self.assertIn("（⚠️ 移行対象外ページ）", m_page)
        self.assertIn("https://www.notion.so/22222222222222222222222222222222", m_page)
        self.assertNotIn("<ri:page", m_page)
        # 2. mention database (unmigrated)
        m_db = conv.convert_rich_text([{
            "type": "mention",
            "mention": {"type": "database", "database": {"id": "33333333-3333-3333-3333-333333333333"}},
            "plain_text": "@Future DB",
        }])
        self.assertIn("unresolved-start:", m_db)
        self.assertIn("（⚠️ 移行対象外ページ）", m_db)
        self.assertIn("https://www.notion.so/33333333333333333333333333333333", m_db)
        self.assertNotIn("<ri:page", m_db)
        # 3. inline page link (unmigrated)
        p_link = conv.convert_rich_text([{
            "type": "text",
            "text": {"content": "Future Inline Link", "link": {"url": "https://www.notion.so/44444444444444444444444444444444"}},
            "plain_text": "Future Inline Link",
        }])
        self.assertIn("unresolved-start:", p_link)
        self.assertIn("（⚠️ 移行対象外ページ）", p_link)
        self.assertIn("https://www.notion.so/44444444444444444444444444444444", p_link)
        self.assertNotIn("<ri:page", p_link)
        # 4. link_to_page block (unmigrated)
        ltp_html = conv.blocks_to_storage_format([{
            "id": "ltp-u1",
            "type": "link_to_page",
            "link_to_page": {"page_id": "55555555-5555-5555-5555-555555555555"},
        }])
        self.assertIn("unresolved-start:", ltp_html)
        self.assertIn("（⚠️ 移行対象外ページ）", ltp_html)
        self.assertIn("https://www.notion.so/55555555555555555555555555555555", ltp_html)
        self.assertNotIn("<ri:page", ltp_html)

        # 4b. Unmigrated child_database block titled "Untitled" (e.g. linked DB view from api_backfill)
        # must NOT emit bare <ri:page ri:content-title="Untitled" /> or match unrelated "Untitled" entries
        conv.migration_map = {
            "99999999999999999999999999999999": {
                "confluence_id": "999",
                "title": "Untitled",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/999",
            }
        }
        cdb_html = conv.blocks_to_storage_format([{
            "id": "66666666-6666-6666-6666-666666666666",
            "type": "child_database",
            "child_database": {"title": "Untitled"},
        }])
        self.assertIn("unresolved-start:", cdb_html)
        self.assertIn("未展開の外部データベース: 66666666666666666666666666666666", cdb_html)
        self.assertNotIn("<ri:page", cdb_html)
        self.assertNotIn("pages/999", cdb_html)

        # 5. _render_resolved_reference_html for inline mention pointing to DB omits <p> wrapper
        with patch("src.importer.ConfluenceClient") as mock_cls:
            client = mock_cls.return_value
            client.base_url = "https://example.atlassian.net/wiki"
            client.web_url = "https://example.atlassian.net/wiki"
            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SPACEA",
            )
            rendered = imp._render_resolved_reference_html(
                {"ref_type": "mention", "target_notion_id": "33333333333333333333333333333333", "link_label": "Future DB"},
                {
                    "confluence_id": "901",
                    "title": "Future DB",
                    "node_type": "database",
                    "space_key": "SPACEB",
                    "url": "https://example.atlassian.net/wiki/spaces/SPACEB/database/901",
                },
                source_space_key="SPACEA",
            )
            self.assertNotIn("<p>", rendered)
            self.assertIn("https://example.atlassian.net/wiki/spaces/SPACEB/database/901", rendered)

    def test_external_urls_with_hash_fragment_stay_external_links_not_ri_page(self):
        conv = NotionToConfluenceConverter()
        conv.space_key = "SPACEA"
        conv.current_node_id = "11111111111111111111111111111111"
        conv.current_page_title = "Row With Same Title"

        out_lw = conv.convert_rich_text([{
            "type": "text",
            "text": {"content": "LINE WORKS", "link": {"url": "https://talk.worksmobile.com/#"}},
            "plain_text": "LINE WORKS",
        }])
        self.assertEqual(out_lw, '<a href="https://talk.worksmobile.com/#">LINE WORKS</a>')
        self.assertNotIn("<ri:page", out_lw)

        out_doc = conv.convert_rich_text([{
            "type": "text",
            "text": {"content": "Docs Sec", "link": {"url": "https://example.com/docs#section-1"}},
            "plain_text": "Docs Sec",
        }])
        self.assertEqual(out_doc, '<a href="https://example.com/docs#section-1">Docs Sec</a>')
        self.assertNotIn("<ri:page", out_doc)

        out_self = conv.convert_rich_text([{
            "type": "text",
            "text": {"content": "Jump", "link": {"url": "#heading-1"}},
            "plain_text": "Jump",
        }])
        self.assertEqual(out_self, '<ac:link ac:anchor="heading-1"><ac:link-body>Jump</ac:link-body></ac:link>')

        # Lucidchart URL with UUID + query (even containing notion.so) + trailing '#'
        lucid_url = "https://lucid.app/lucidchart/11111111-1111-1111-1111-111111111111/edit?from=notion.so&paramB=moge#"
        out_lucid = conv.convert_rich_text([{
            "type": "text",
            "text": {"content": "Lucid", "link": {"url": lucid_url}},
            "plain_text": "Lucid",
        }])
        self.assertEqual(
            out_lucid,
            '<a href="https://lucid.app/lucidchart/11111111-1111-1111-1111-111111111111/edit?from=notion.so&amp;paramB=moge#">Lucid</a>',
        )
        self.assertNotIn("<ri:page", out_lucid)
        self.assertEqual(conv.inpage_repair_candidates, [])

        # Even if stale item page_id == current_node_id or text.link.url == "#" with external item["href"]
        out_lucid_pid = conv.convert_rich_text([{
            "type": "text",
            "text": {"content": "Lucid PID", "link": {"url": lucid_url}},
            "plain_text": "Lucid PID",
            "page_id": conv.current_node_id,
        }])
        self.assertIn('<a href="https://lucid.app/lucidchart/', out_lucid_pid)
        self.assertNotIn("<ri:page", out_lucid_pid)

        out_lucid_href = conv.convert_rich_text([{
            "type": "text",
            "text": {"content": "Lucid Href", "link": {"url": "#"}},
            "plain_text": "Lucid Href",
            "href": lucid_url,
        }])
        self.assertIn('<a href="https://lucid.app/lucidchart/', out_lucid_href)
        self.assertNotIn("<ri:page", out_lucid_href)
        self.assertEqual(conv.inpage_repair_candidates, [])

    def test_load_external_mapping_preserves_space_and_aggregated_fields(self):
        row_id = "eeee2222333344445555666677778888"
        with tempfile.TemporaryDirectory() as tmpdir:
            ext_path = os.path.join(tmpdir, "ext.json")
            with open(ext_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "mapping": {
                            row_id: {
                                "title": "Mapped Agg Row",
                                "confluence_id": "600",
                                "url": f"https://example.atlassian.net/wiki/spaces/SPACEA/pages/600#row-{row_id}",
                                "node_type": "database_row",
                                "aggregated_page_title": "Mapped DB - 詳細ページ一覧",
                                "aggregated_anchor": f"row-{row_id}",
                            }
                        }
                    },
                    f,
                )
            with patch("src.importer.ConfluenceClient") as mock_cls:
                client = mock_cls.return_value
                client.base_url = "https://example.atlassian.net/wiki"
                client.web_url = "https://example.atlassian.net/wiki"
                imp = ConfluenceImporter(
                    url="https://example.atlassian.net/wiki",
                    username="u",
                    token="t",
                    space_key="SPACEB",
                    page_workers=1,
                    external_mapping=[ext_path],
                )
                entry = imp.migration_map[row_id]
                self.assertEqual(entry["space_key"], "SPACEA")
                self.assertEqual(entry["aggregated_page_title"], "Mapped DB - 詳細ページ一覧")
                self.assertEqual(entry["aggregated_anchor"], f"row-{row_id}")


class TestRepairCrossSpaceLinksScript(unittest.TestCase):
    def _sample_registry(self, path: str) -> None:
        save_registry_file(
            path,
            {
                "nodes": {
                    "n1": {
                        "notion_id": "n1",
                        "title": "Unique In A & B",
                        "confluence_id": "101",
                        "space_key": "SPACEA",
                        "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/101",
                        "node_type": "page",
                    },
                    "n2": {
                        "notion_id": "n2",
                        "title": "Local Only",
                        "confluence_id": "201",
                        "space_key": "SPACEB",
                        "url": "https://example.atlassian.net/wiki/spaces/SPACEB/pages/201",
                        "node_type": "page",
                    },
                    "n3": {
                        "notion_id": "n3",
                        "title": "Both A And B",
                        "confluence_id": "102",
                        "space_key": "SPACEA",
                        "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/102",
                        "node_type": "page",
                    },
                    "n4": {
                        "notion_id": "n4",
                        "title": "Both A And B",
                        "confluence_id": "202",
                        "space_key": "SPACEB",
                        "url": "https://example.atlassian.net/wiki/spaces/SPACEB/pages/202",
                        "node_type": "page",
                    },
                    "n5": {
                        "notion_id": "n5",
                        "title": "Multi Target",
                        "confluence_id": "103",
                        "space_key": "SPACEA",
                        "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/103",
                        "node_type": "page",
                    },
                    "n6": {
                        "notion_id": "n6",
                        "title": "Multi Target",
                        "confluence_id": "303",
                        "space_key": "SPACEC",
                        "url": "https://example.atlassian.net/wiki/spaces/SPACEC/pages/303",
                        "node_type": "page",
                    },
                    "db1": {
                        "notion_id": "db1",
                        "title": "Pure DB",
                        "confluence_id": "900",
                        "space_key": "SPACEA",
                        "url": "https://example.atlassian.net/wiki/spaces/SPACEA/database/900",
                        "node_type": "database",
                    },
                    "db1__wrapper": {
                        "notion_id": "db1__wrapper",
                        "title": "Wrapped DB Page",
                        "confluence_id": "901",
                        "space_key": "SPACEA",
                        "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/901",
                        "node_type": "page",
                    },
                    "agg_row": {
                        "notion_id": "agg_row",
                        "title": "Agg Row Title",
                        "confluence_id": "902",
                        "space_key": "SPACEA",
                        "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/902#row-1",
                        "node_type": "database_row",
                        "aggregated_page_title": "Agg Page",
                    },
                },
                "resolved_references": [
                    {"id": "r1", "source_confluence_id": "201"},
                ],
            },
        )

    def test_build_index_filters_non_pages(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            self._sample_registry(reg_path)
            idx = build_registry_space_index([reg_path])
            # DB body and aggregated anchor rows are excluded from real pages
            self.assertNotIn("900", idx["pages_by_conf_id"])
            self.assertNotIn("902", idx["pages_by_conf_id"])
            # Wrapper page IS included
            self.assertIn("901", idx["pages_by_conf_id"])
            self.assertIn("Wrapped DB Page", idx["titles_by_space"]["SPACEA"])
            self.assertEqual(idx["resolved_ref_page_ids"], {"201"})

    def test_repair_storage_handles_entities_cdata_and_ambiguity(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            self._sample_registry(reg_path)
            idx = build_registry_space_index([reg_path])

            body = (
                '<p><ac:link ac:card-appearance="inline">'
                '<ri:page ri:content-title="Unique In A &amp; B" />'
                '<ac:link-body>Unique</ac:link-body></ac:link></p>'
                '<p><ac:link><ri:page ri:content-title="Wrapped DB Page" /></ac:link></p>'
                '<p><ac:link><ri:page ri:content-title="Local Only" /></ac:link></p>'
                '<p><ac:link><ri:page ri:space-key="SPACEA" ri:content-title="Unique In A &amp; B" /></ac:link></p>'
                '<p><ac:link><ri:page ri:content-title="Both A And B" /></ac:link></p>'
                '<p><ac:link><ri:page ri:content-title="Multi Target" /></ac:link></p>'
                '<ac:plain-text-body><![CDATA[<ri:page ri:content-title="Unique In A &amp; B" />]]></ac:plain-text-body>'
            )
            updated, stats = repair_cross_space_links_in_storage(
                storage_body=body,
                current_space_key="SPACEB",
                titles_by_space=idx["titles_by_space"],
                spaces_by_title=idx["spaces_by_title"],
            )
            self.assertTrue(stats["changed"])
            self.assertEqual(len(stats["repaired"]), 2)
            self.assertIn('<ri:page ri:space-key="SPACEA" ri:content-title="Unique In A &amp; B" />', updated)
            self.assertIn('<ri:page ri:space-key="SPACEA" ri:content-title="Wrapped DB Page" />', updated)
            self.assertIn('<ri:page ri:content-title="Local Only" />', updated)
            self.assertIn('<ri:page ri:content-title="Both A And B" />', updated)
            self.assertIn('<ri:page ri:content-title="Multi Target" />', updated)
            # CDATA content untouched
            self.assertIn(
                '<![CDATA[<ri:page ri:content-title="Unique In A &amp; B" />]]>',
                updated,
            )
            self.assertEqual(len(stats["ambiguous_same_and_other"]), 1)
            self.assertEqual(len(stats["ambiguous_multi_target"]), 1)

    def test_run_repair_dry_run_apply_and_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            cp_path = os.path.join(tmpdir, "cp.json")
            self._sample_registry(reg_path)
            idx = build_registry_space_index([reg_path])

            client = MagicMock()
            client.get_page_by_id.return_value = {
                "id": "201",
                "title": "Local Only",
                "version": {"number": 5},
                "space": {"key": "SPACEB"},
                "body": {
                    "storage": {
                        "value": '<p><ac:link><ri:page ri:content-title="Wrapped DB Page" /></ac:link></p>'
                    }
                },
            }

            # DRY-RUN
            dry = run_repair(
                client=client,
                index=idx,
                apply=False,
                source_spaces={"SPACEB"},
                only_from_resolved=True,
                workers=1,
            )
            self.assertEqual(dry["target_pages"], 1)
            self.assertEqual(dry["pages_with_repairs"], 1)
            self.assertEqual(dry["updated_pages"], 0)
            client.update_page.assert_not_called()

            # APPLY
            applied = run_repair(
                client=client,
                index=idx,
                apply=True,
                source_spaces={"SPACEB"},
                only_from_resolved=True,
                workers=1,
                checkpoint_path=cp_path,
            )
            self.assertEqual(applied["updated_pages"], 1)
            client.update_page.assert_called_once()
            self.assertEqual(client.update_page.call_args.kwargs["current_version"], 5)
            self.assertIn(
                '<ri:page ri:space-key="SPACEA" ri:content-title="Wrapped DB Page" />',
                client.update_page.call_args.kwargs["body"],
            )

            # Re-run skips via checkpoint
            resumed = run_repair(
                client=client,
                index=idx,
                apply=True,
                source_spaces={"SPACEB"},
                only_from_resolved=True,
                workers=1,
                checkpoint_path=cp_path,
            )
            self.assertEqual(resumed["checkpoint_skipped"], 1)
            self.assertEqual(resumed["scanned_pages"], 0)

    def test_cli_smoke_dry_run_reports(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            out_json = os.path.join(tmpdir, "out.json")
            out_md = os.path.join(tmpdir, "out.md")
            self._sample_registry(reg_path)

            env = {
                "CONFLUENCE_URL": "https://example.atlassian.net/wiki",
                "CONFLUENCE_USERNAME": "u",
                "CONFLUENCE_API_TOKEN": "t",
            }
            with patch.dict(os.environ, env, clear=False), patch(
                "scripts.repair_cross_space_links.ConfluenceClient"
            ) as mock_cls:
                client = mock_cls.return_value
                client.get_page_by_id.return_value = {
                    "id": "201",
                    "title": "Local Only",
                    "version": {"number": 1},
                    "space": {"key": "SPACEB"},
                    "body": {
                        "storage": {
                            "value": '<p><ac:link><ri:page ri:content-title="Wrapped DB Page" /></ac:link></p>'
                        }
                    },
                }
                rc = repair_main([
                    "--registry", reg_path,
                    "--page-id", "201",
                    "--output-json", out_json,
                    "--output-md", out_md,
                ])
                self.assertEqual(rc, 0)
                self.assertTrue(os.path.exists(out_json))
                self.assertTrue(os.path.exists(out_md))
                with open(out_json, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.assertEqual(data["repaired_links"], 1)
                client.update_page.assert_not_called()

    def test_resolved_references_disambiguates_ambiguous_links(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            save_registry_file(
                reg_path,
                {
                    "nodes": {
                        "n_src": {
                            "notion_id": "n_src",
                            "title": "Source Page",
                            "confluence_id": "201",
                            "space_key": "SPACEB",
                            "url": "https://example.atlassian.net/wiki/spaces/SPACEB/pages/201",
                            "node_type": "page",
                        },
                        "n_both_a": {
                            "notion_id": "aaaabbbbccccddddeeeeffff00000001",
                            "title": "Both A And B",
                            "confluence_id": "102",
                            "space_key": "SPACEA",
                            "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/102",
                            "node_type": "page",
                        },
                        "n_both_b": {
                            "notion_id": "aaaabbbbccccddddeeeeffff00000002",
                            "title": "Both A And B",
                            "confluence_id": "202",
                            "space_key": "SPACEB",
                            "url": "https://example.atlassian.net/wiki/spaces/SPACEB/pages/202",
                            "node_type": "page",
                        },
                        "n_multi_a": {
                            "notion_id": "aaaabbbbccccddddeeeeffff00000003",
                            "title": "Multi Target",
                            "confluence_id": "103",
                            "space_key": "SPACEA",
                            "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/103",
                            "node_type": "page",
                        },
                        "n_multi_c": {
                            "notion_id": "aaaabbbbccccddddeeeeffff00000004",
                            "title": "Multi Target",
                            "confluence_id": "303",
                            "space_key": "SPACEC",
                            "url": "https://example.atlassian.net/wiki/spaces/SPACEC/pages/303",
                            "node_type": "page",
                        },
                        "n_conflict_a": {
                            "notion_id": "aaaabbbbccccddddeeeeffff00000005",
                            "title": "Conflict Target",
                            "confluence_id": "104",
                            "space_key": "SPACEA",
                            "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/104",
                            "node_type": "page",
                        },
                        "n_conflict_c": {
                            "notion_id": "aaaabbbbccccddddeeeeffff00000006",
                            "title": "Conflict Target",
                            "confluence_id": "304",
                            "space_key": "SPACEC",
                            "url": "https://example.atlassian.net/wiki/spaces/SPACEC/pages/304",
                            "node_type": "page",
                        },
                        "db_amb": {
                            "notion_id": "ddddbbbbccccddddeeeeffff00000007",
                            "title": "Wrapped Ambig DB (DB)",
                            "confluence_id": "700",
                            "space_key": "SPACEA",
                            "url": "https://example.atlassian.net/wiki/spaces/SPACEA/database/700",
                            "node_type": "database",
                            "wrapper_page_id": "701",
                        },
                        "db_amb__wrapper": {
                            "notion_id": "ddddbbbbccccddddeeeeffff00000007__wrapper",
                            "title": "Wrapped Ambig DB",
                            "confluence_id": "701",
                            "space_key": "SPACEA",
                            "url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/701",
                            "node_type": "page",
                        },
                        "db_amb_c": {
                            "notion_id": "ddddbbbbccccddddeeeeffff00000008",
                            "title": "Wrapped Ambig DB",
                            "confluence_id": "801",
                            "space_key": "SPACEC",
                            "url": "https://example.atlassian.net/wiki/spaces/SPACEC/pages/801",
                            "node_type": "page",
                        },
                    },
                    "resolved_references": [
                        # 1. same_and_other -> SPACEA (title + label match)
                        {
                            "id": "r1",
                            "ref_type": "page_link",
                            "source_confluence_id": "201",
                            "target_notion_id": "aaaabbbbccccddddeeeeffff00000001",
                            "link_label": "Go To A",
                            "resolved_confluence_id": "102",
                            "resolved_url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/102",
                        },
                        # 2. same_and_other -> SPACEB (same space confirmed)
                        {
                            "id": "r2",
                            "ref_type": "page_link",
                            "source_confluence_id": "201",
                            "target_notion_id": "aaaabbbbccccddddeeeeffff00000002",
                            "link_label": "Stay In B",
                            "resolved_confluence_id": "202",
                            "resolved_url": "https://example.atlassian.net/wiki/spaces/SPACEB/pages/202",
                        },
                        # 3. multiple_target_spaces -> SPACEC (title-only fallback when no label)
                        {
                            "id": "r3",
                            "ref_type": "page_link",
                            "source_confluence_id": "201",
                            "target_notion_id": "aaaabbbbccccddddeeeeffff00000004",
                            "link_label": "Multi Target",
                            "resolved_confluence_id": "303",
                            "resolved_url": "https://example.atlassian.net/wiki/spaces/SPACEC/pages/303",
                        },
                        # 4. conflicting resolved_references (both A and C for same title & label) -> stay ambiguous
                        {
                            "id": "r4a",
                            "ref_type": "page_link",
                            "source_confluence_id": "201",
                            "target_notion_id": "aaaabbbbccccddddeeeeffff00000005",
                            "link_label": "Same Label",
                            "resolved_confluence_id": "104",
                            "resolved_url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/104",
                        },
                        {
                            "id": "r4c",
                            "ref_type": "page_link",
                            "source_confluence_id": "201",
                            "target_notion_id": "aaaabbbbccccddddeeeeffff00000006",
                            "link_label": "Same Label",
                            "resolved_confluence_id": "304",
                            "resolved_url": "https://example.atlassian.net/wiki/spaces/SPACEC/pages/304",
                        },
                        # 5. simple DB link resolves via __wrapper node
                        {
                            "id": "r5",
                            "ref_type": "link_to_page_db",
                            "is_simple_link": True,
                            "source_confluence_id": "201",
                            "target_notion_id": "ddddbbbbccccddddeeeeffff00000007",
                            "link_label": "Wrapped Ambig DB",
                            "resolved_confluence_id": "700",
                            "resolved_url": "https://example.atlassian.net/wiki/spaces/SPACEA/database/700",
                        },
                        # 6. non-ri:page types ignored
                        {
                            "id": "r6",
                            "ref_type": "db_view",
                            "source_confluence_id": "201",
                            "target_notion_id": "ddddbbbbccccddddeeeeffff00000007",
                            "resolved_confluence_id": "700",
                            "resolved_url": "https://example.atlassian.net/wiki/spaces/SPACEA/database/700",
                        },
                        {
                            "id": "r7",
                            "ref_type": "link_to_page_db",
                            "is_simple_link": False,
                            "source_confluence_id": "201",
                            "target_notion_id": "ddddbbbbccccddddeeeeffff00000007",
                            "resolved_confluence_id": "700",
                            "resolved_url": "https://example.atlassian.net/wiki/spaces/SPACEA/database/700",
                        },
                    ],
                },
            )
            idx = build_registry_space_index([reg_path])
            body = (
                '<p><ac:link ac:card-appearance="inline"><ri:page ri:content-title="Both A And B" />'
                '<ac:link-body>Go To A</ac:link-body></ac:link></p>'
                '<p><ac:link ac:card-appearance="inline"><ri:page ri:content-title="Both A And B" />'
                '<ac:link-body>Stay In B</ac:link-body></ac:link></p>'
                '<p><ac:link ac:card-appearance="inline"><ri:page ri:content-title="Both A And B" />'
                '<ac:link-body>Unmatched Label</ac:link-body></ac:link></p>'
                '<p><ac:link ac:card-appearance="inline"><ri:page ri:content-title="Multi Target" /></ac:link></p>'
                '<p><ac:link ac:card-appearance="inline"><ri:page ri:content-title="Conflict Target" />'
                '<ac:link-body>Same Label</ac:link-body></ac:link></p>'
                '<p><ac:link ac:card-appearance="inline"><ri:page ri:content-title="Wrapped Ambig DB" />'
                '<ac:link-body>Wrapped Ambig DB</ac:link-body></ac:link></p>'
            )
            client = MagicMock()
            client.get_page_by_id.return_value = {
                "id": "201",
                "title": "Source Page",
                "version": {"number": 2},
                "space": {"key": "SPACEB"},
                "body": {"storage": {"value": body}},
            }
            summary = run_repair(
                client=client,
                index=idx,
                apply=True,
                page_ids={"201"},
                workers=1,
            )
            self.assertEqual(summary["repaired_links"], 3)
            self.assertEqual(summary["resolved_ref_repaired_links"], 3)
            self.assertEqual(summary["resolved_ref_confirmed_same_space"], 1)
            self.assertEqual(summary["ambiguous_same_and_other_count"], 1)
            self.assertEqual(summary["ambiguous_multi_target_count"], 1)

            updated = client.update_page.call_args.kwargs["body"]
            self.assertIn(
                '<ri:page ri:space-key="SPACEA" ri:content-title="Both A And B" /><ac:link-body>Go To A</ac:link-body>',
                updated,
            )
            self.assertIn(
                '<ri:page ri:content-title="Both A And B" /><ac:link-body>Stay In B</ac:link-body>',
                updated,
            )
            self.assertIn(
                '<ri:page ri:content-title="Both A And B" /><ac:link-body>Unmatched Label</ac:link-body>',
                updated,
            )
            self.assertIn(
                '<ri:page ri:space-key="SPACEC" ri:content-title="Multi Target" />',
                updated,
            )
            self.assertIn(
                '<ri:page ri:content-title="Conflict Target" /><ac:link-body>Same Label</ac:link-body>',
                updated,
            )
            self.assertIn(
                '<ri:page ri:space-key="SPACEA" ri:content-title="Wrapped Ambig DB" />',
                updated,
            )

    def test_repair_cross_space_aggregated_db_rows_and_anchors(self):
        row_a = "aaaa1111222233334444555566660001"
        row_b = "bbbb1111222233334444555566660002"
        row_direct = "cccc1111222233334444555566660003"
        row_dup_a = "dddd1111222233334444555566660004"
        row_dup_c = "eeee1111222233334444555566660005"
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            save_registry_file(
                reg_path,
                {
                    "nodes": {
                        "src_page": {
                            "notion_id": "src_page",
                            "title": "Source Page In B",
                            "confluence_id": "201",
                            "space_key": "SPACEB",
                            "url": "https://example.atlassian.net/wiki/spaces/SPACEB/pages/201",
                            "node_type": "page",
                        },
                        # __details ノード自体が無くても database / database_row のメタデータから解決できること
                        "db_only_meta": {
                            "notion_id": "db_only_meta",
                            "title": "Meta DB",
                            "confluence_id": "900",
                            "space_key": "SPACEA",
                            "url": "https://example.atlassian.net/wiki/spaces/SPACEA/database/900",
                            "node_type": "database",
                            "aggregated_detail_page_title": "Meta DB - 詳細ページ一覧",
                            "aggregated_detail_page_url": "https://example.atlassian.net/wiki/spaces/SPACEA/pages/901",
                        },
                        row_a: {
                            "notion_id": row_a,
                            "title": "Record A",
                            "confluence_id": "501",
                            "space_key": "SPACEA",
                            "url": f"https://example.atlassian.net/wiki/spaces/SPACEA/pages/501#row-{row_a}",
                            "node_type": "database_row",
                            "aggregated_page_title": "Shared Details Page",
                            "aggregated_anchor": f"row-{row_a}",
                        },
                        row_b: {
                            "notion_id": row_b,
                            "title": "Record B",
                            "confluence_id": "502",
                            "space_key": "SPACEB",
                            "url": f"https://example.atlassian.net/wiki/spaces/SPACEB/pages/502#row-{row_b}",
                            "node_type": "database_row",
                            "aggregated_page_title": "Shared Details Page",
                            "aggregated_anchor": f"row-{row_b}",
                        },
                        row_direct: {
                            "notion_id": row_direct,
                            "title": "Direct Agg Record Title",
                            "confluence_id": "503",
                            "space_key": "SPACEA",
                            "url": f"https://example.atlassian.net/wiki/spaces/SPACEA/pages/503#row-{row_direct}",
                            "node_type": "database_row",
                            "aggregated_page_title": "Agg DB - 詳細ページ一覧",
                            "aggregated_anchor": f"row-{row_direct}",
                        },
                        row_dup_a: {
                            "notion_id": row_dup_a,
                            "title": "Dup Agg Record",
                            "confluence_id": "504",
                            "space_key": "SPACEA",
                            "url": f"https://example.atlassian.net/wiki/spaces/SPACEA/pages/504#row-{row_dup_a}",
                            "node_type": "database_row",
                            "aggregated_page_title": "Dup A Details",
                            "aggregated_anchor": f"row-{row_dup_a}",
                        },
                        row_dup_c: {
                            "notion_id": row_dup_c,
                            "title": "Dup Agg Record",
                            "confluence_id": "505",
                            "space_key": "SPACEC",
                            "url": f"https://example.atlassian.net/wiki/spaces/SPACEC/pages/505#row-{row_dup_c}",
                            "node_type": "database_row",
                            "aggregated_page_title": "Dup C Details",
                            "aggregated_anchor": f"row-{row_dup_c}",
                        },
                    },
                    "resolved_references": [],
                },
            )
            idx = build_registry_space_index([reg_path])
            # DB本体の aggregated_detail_page_title が索引に入っていること
            self.assertIn("Meta DB - 詳細ページ一覧", idx["titles_by_space"]["SPACEA"])
            # 集約行の aggregated_page_title も索引に入っていること
            self.assertIn("Agg DB - 詳細ページ一覧", idx["titles_by_space"]["SPACEA"])

            body = (
                # 1. __details 未登録でも database の aggregated_detail_page_title から SPACEA 付与
                '<p><ac:link><ri:page ri:content-title="Meta DB - 詳細ページ一覧" />'
                '<ac:link-body>Meta DB</ac:link-body></ac:link></p>'
                # 2. 同名 Shared Details Page でも ac:anchor="row-<row_a>" から SPACEA 確定
                f'<p><ac:link ac:anchor="row-{row_a}"><ri:page ri:content-title="Shared Details Page" />'
                '<ac:link-body>Record A</ac:link-body></ac:link></p>'
                # 3. 同名 Shared Details Page でも ac:anchor="row-<row_b>" は自スペースなので変更しない
                f'<p><ac:link ac:anchor="row-{row_b}"><ri:page ri:content-title="Shared Details Page" />'
                '<ac:link-body>Record B</ac:link-body></ac:link></p>'
                # 4. 集約行タイトル直接参照（card-appearance="inline" 付き）を集約ページ＋ac:anchorへ昇格
                '<p><ac:link ac:card-appearance="inline"><ri:page ri:content-title="Direct Agg Record Title" />'
                '<ac:link-body>Open Direct</ac:link-body></ac:link></p>'
                # 5. 複数スペースに存在する集約行タイトル直接参照は曖昧スキップ
                '<p><ac:link ac:card-appearance="inline"><ri:page ri:content-title="Dup Agg Record" />'
                '<ac:link-body>Dup</ac:link-body></ac:link></p>'
                # 6. 完全に未登録のタイトルは unknown_title_samples に記録
                '<p><ac:link><ri:page ri:content-title="Truly Missing Page" /></ac:link></p>'
            )
            client = MagicMock()
            client.get_page_by_id.return_value = {
                "id": "201",
                "title": "Source Page In B",
                "version": {"number": 4},
                "space": {"key": "SPACEB"},
                "body": {"storage": {"value": body}},
            }
            summary = run_repair(
                client=client,
                index=idx,
                apply=True,
                page_ids={"201"},
                workers=1,
            )
            self.assertEqual(summary["repaired_links"], 3)
            self.assertEqual(summary["anchor_repaired_links"], 1)
            self.assertEqual(summary["agg_row_promoted_links"], 1)
            self.assertEqual(summary["ambiguous_multi_target_count"], 1)
            self.assertEqual(summary["unknown_title_count"], 1)
            self.assertEqual(summary["unknown_title_samples"][0]["title"], "Truly Missing Page")

            updated = client.update_page.call_args.kwargs["body"]
            self.assertIn(
                '<ri:page ri:space-key="SPACEA" ri:content-title="Meta DB - 詳細ページ一覧" />',
                updated,
            )
            self.assertIn(
                f'<ac:link ac:anchor="row-{row_a}"><ri:page ri:space-key="SPACEA" ri:content-title="Shared Details Page" />',
                updated,
            )
            self.assertIn(
                f'<ac:link ac:anchor="row-{row_b}"><ri:page ri:content-title="Shared Details Page" />',
                updated,
            )
            self.assertIn(
                f'<ac:link ac:anchor="row-{row_direct}"><ri:page ri:space-key="SPACEA" ri:content-title="Agg DB - 詳細ページ一覧" />'
                '<ac:link-body>Open Direct</ac:link-body></ac:link>',
                updated,
            )
            self.assertIn(
                '<ac:link ac:card-appearance="inline"><ri:page ri:content-title="Dup Agg Record" />',
                updated,
            )

    def test_v2_page_response_populates_space_key_for_cross_space_resolution(self):
        from src.importer import ConfluenceClient, ConfluenceImporter

        # 1. _normalize_v2_page_response extracts space.key from _links.webui without extra HTTP call
        norm = ConfluenceClient._normalize_v2_page_response(
            {
                "id": "101",
                "title": "Source Page",
                "spaceId": "999",
                "version": {"number": 2},
                "body": {"storage": {"value": "<p>ok</p>"}},
                "_links": {"webui": "/spaces/SP1/pages/101/Source+Page"},
            }
        )
        self.assertEqual(norm["space"]["id"], "999")
        self.assertEqual(norm["space"]["key"], "SP1")

        # 2. _get_page_by_id_v2 falls back to /api/v2/spaces/{spaceId} when _links.webui is missing
        client = ConfluenceClient("https://example.atlassian.net/wiki", "u", "t")
        client._prefer_v2_content_read = True
        calls = []

        def _fake_req(method, url, **kwargs):
            calls.append(url)
            resp = MagicMock()
            resp.status_code = 200
            if url.endswith("/api/v2/pages/102"):
                resp.json.return_value = {
                    "id": "102",
                    "title": "No WebUI Page",
                    "spaceId": "888",
                    "version": {"number": 1},
                    "body": {"storage": {"value": "<p>hi</p>"}},
                }
            elif url.endswith("/api/v2/spaces/888"):
                resp.json.return_value = {"id": "888", "key": "SP1"}
            else:
                resp.status_code = 404
            return resp

        with patch.object(client, "_request_with_retry", side_effect=_fake_req), patch.object(
            client, "_get_with_transient_retry", side_effect=lambda url, **kw: _fake_req("get", url, **kw)
        ):
            p1 = client.get_page_by_id("102", expand="body.storage,version")
            p2 = client.get_page_by_id("102", expand="body.storage,version")
        self.assertEqual(p1["space"]["key"], "SP1")
        self.assertEqual(p2["space"]["key"], "SP1")
        # /api/v2/spaces/888 is cached and only fetched once
        self.assertEqual(sum(1 for u in calls if u.endswith("/api/v2/spaces/888")), 1)

        # 3. resolve_pending_external_references emits ri:space-key using _links.webui when space.key is absent
        with patch("src.importer.ConfluenceClient") as mock_cls:
            fake_client = mock_cls.return_value
            fake_client.base_url = "https://example.atlassian.net/wiki"
            fake_client.web_url = "https://example.atlassian.net/wiki"
            fake_client.get_page_by_id.return_value = {
                "id": "101",
                "title": "Source In SP1",
                "version": {"number": 2},
                "space": {"id": "999"},
                "_links": {"webui": "/spaces/SP1/pages/101/Source+In+SP1"},
                "body": {
                    "storage": {
                        "value": (
                            '<p>'
                            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-start:m1</ac:parameter></ac:structured-macro>'
                            '<span>Target（⚠️ 移行対象外ページ）</span>'
                            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-end:m1</ac:parameter></ac:structured-macro>'
                            '</p>'
                        )
                    }
                },
            }
            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SP2",  # current job is target space SP2, NOT source space SP1!
                page_workers=1,
            )
            imp.migration_map["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"] = {
                "notion_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "confluence_id": "202",
                "title": "Target Page",
                "space_key": "SP2",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP2/pages/202",
            }
            imp._registry_data = {
                "unresolved_references": [
                    {
                        "id": "m1",
                        "marker_id": "m1",
                        "ref_type": "page_link",
                        "source_confluence_id": "101",
                        "source_notion_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                        "target_notion_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                        "target_raw_title": "Target Page",
                        "link_label": "Target Page",
                    }
                ],
                "resolved_references": [],
            }
            resolved_cnt = imp.resolve_pending_external_references()
            self.assertEqual(resolved_cnt, 1)
            upd_kwargs = fake_client.update_page.call_args.kwargs
            self.assertEqual(upd_kwargs["space_key"], "SP1")
            self.assertIn(
                '<ri:page ri:space-key="SP2" ri:content-title="Target Page" />',
                upd_kwargs["body"],
            )

    def test_unmigrated_targets_emit_markers_for_child_page_relation_and_url_prop(self):
        from src.converter import NotionToConfluenceConverter

        conv = NotionToConfluenceConverter()
        conv.space_key = "SP1"
        conv.emit_unresolved_markers = True
        existing_id = "11111111111111111111111111111111"
        missing_child_id = "22222222222222222222222222222222"
        missing_rel_id = "33333333333333333333333333333333"
        missing_url_id = "44444444444444444444444444444444"
        conv.migration_map = {
            existing_id: {
                "notion_id": existing_id,
                "confluence_id": "900",
                "title": "タスク管理",
                "space_key": "SP1",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP1/pages/900",
            }
        }
        conv.id_to_title_map = {
            missing_rel_id: "未移行リレーション",
            missing_url_id: "未移行URL先",
        }

        # 1. child_page with exact UUID must NOT fuzzy-match "タスク管理" and must NOT emit <ri:page>
        out_child = conv.blocks_to_storage_format([
            {"id": missing_child_id, "type": "child_page", "child_page": {"title": "タスク"}},
        ])
        self.assertNotIn("<ri:page", out_child)
        self.assertIn("unresolved-start:", out_child)
        self.assertIn(f"https://www.notion.so/{missing_child_id}", out_child)
        self.assertIn("移行対象外ページ", out_child)

        # 2. relation property pointing to unmigrated UUID
        out_rel = conv.format_property_for_confluence({"type": "relation", "relations": [{"id": missing_rel_id}]})
        self.assertNotIn("<ri:page", out_rel)
        self.assertIn("unresolved-start:", out_rel)
        self.assertIn(f"https://www.notion.so/{missing_rel_id}", out_rel)

        # 3. url property pointing to unmigrated Notion URL with UUID
        out_url = conv.format_property_for_confluence({
            "type": "url",
            "url": f"https://www.notion.so/ws/Page-{missing_url_id}",
        })
        self.assertNotIn("<ri:page", out_url)
        self.assertIn("unresolved-start:", out_url)
        self.assertIn(missing_url_id, out_url)

    def test_residual_notion_text_link_and_url_prop_emit_unresolved_markers(self):
        from src.converter import NotionToConfluenceConverter

        conv = NotionToConfluenceConverter()
        conv.space_key = "SP1"
        conv.emit_unresolved_markers = True
        db_id = "11111111111111111111111111111111"
        target_id = "55555555555555555555555555555555"
        conv.migration_map = {
            db_id: {
                "notion_id": db_id,
                "confluence_id": "100",
                "title": "Some DB",
                "space_key": "SP1",
                "node_type": "database",
                "url": "https://example.atlassian.net/wiki/spaces/SP1/database/100",
            },
            target_id: {
                "notion_id": target_id,
                "confluence_id": "200",
                "title": "Peek Target",
                "space_key": "SP2",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP2/pages/200",
            },
        }

        # 1. _resolve_notion_url_target prefers ?p=<uuid> over DB path UUID
        uid, info, _ = conv._resolve_notion_url_target(
            f"https://www.notion.so/ws/DB-{db_id}?v=99999999999999999999999999999999&p={target_id}"
        )
        self.assertEqual(uid, target_id)
        self.assertEqual(info["confluence_id"], "200")

        # 2. rich_text plain Notion URL without _is_unresolved_external_page emits unresolved marker
        unknown_id = "66666666666666666666666666666666"
        out_rt = conv.convert_rich_text([
            {
                "type": "text",
                "plain_text": "未解決リンク",
                "text": {"content": "未解決リンク", "link": {"url": f"https://www.notion.so/ws/X-{unknown_id}"}},
            }
        ])
        self.assertIn("unresolved-start:", out_rt)
        self.assertIn("移行対象外ページ", out_rt)
        self.assertIn(unknown_id, out_rt)

        # 3. url property pointing to completely unknown Notion URL emits unresolved marker
        out_url = conv.format_property_for_confluence({
            "type": "url",
            "url": f"https://www.notion.so/ws/Unknown-{unknown_id}",
        })
        self.assertIn("unresolved-start:", out_url)
        self.assertIn("移行対象外ページ", out_url)
        self.assertIn(unknown_id, out_url)

    def test_backward_resolve_remaps_stale_source_confluence_id_via_source_notion_id(self):
        from src.importer import ConfluenceImporter

        src_nid = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        tgt_nid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        with patch("src.importer.ConfluenceClient") as mock_cls:
            fake_client = mock_cls.return_value
            fake_client.base_url = "https://example.atlassian.net/wiki"
            fake_client.web_url = "https://example.atlassian.net/wiki"
            fake_client.get_page_by_id.return_value = {
                "id": "999",  # new live confluence_id (old stale id was "111")
                "title": "Recreated Source",
                "version": {"number": 2},
                "space": {"key": "SP1"},
                "body": {
                    "storage": {
                        "value": (
                            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-start:m99</ac:parameter></ac:structured-macro>'
                            '<ac:structured-macro ac:name="note"><ac:parameter ac:name="title">移行対象外の外部ページ: Target Page</ac:parameter></ac:structured-macro>'
                            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-end:m99</ac:parameter></ac:structured-macro>'
                        )
                    }
                },
            }
            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="SP1",
                page_workers=1,
            )
            imp.migration_map[src_nid] = {
                "notion_id": src_nid,
                "confluence_id": "999",
                "title": "Recreated Source",
                "space_key": "SP1",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP1/pages/999",
            }
            imp.migration_map[tgt_nid] = {
                "notion_id": tgt_nid,
                "confluence_id": "202",
                "title": "Target Page",
                "space_key": "SP1",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP1/pages/202",
            }
            imp._registry_data = {
                "unresolved_references": [
                    {
                        "id": "m99",
                        "marker_id": "m99",
                        "ref_type": "link_to_page",
                        "source_confluence_id": "111",  # stale old ID!
                        "source_notion_id": src_nid,
                        "target_notion_id": tgt_nid,
                        "target_raw_title": "Target Page",
                        "link_label": "Target Page",
                    }
                ],
                "resolved_references": [],
            }
            resolved_cnt = imp.resolve_pending_external_references()
            self.assertEqual(resolved_cnt, 1)
            fake_client.get_page_by_id.assert_called_with("999", expand="body.storage,version,title,space")
            upd_body = fake_client.update_page.call_args.kwargs["body"]
            self.assertIn(
                '<ac:link ac:card-appearance="inline"><ri:page ri:content-title="Target Page" /><ac:link-body>Target Page</ac:link-body></ac:link>',
                upd_body,
            )


if __name__ == "__main__":
    unittest.main()
