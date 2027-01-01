import unittest

from scripts.list_notion_links import (
    classify_snapshot_notion_links,
    convert_applied_csv_links_to_ri_page,
    extract_adf_notion_links,
    extract_notion_page_uuid_from_url,
    is_notion_web_url,
    patch_adf_migrated_notion_links,
    patch_storage_migrated_notion_links,
)


class TestListNotionLinks(unittest.TestCase):
    def test_url_and_uuid_helpers(self):
        nid = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
        self.assertTrue(is_notion_web_url(f"https://www.notion.so/ws/Page-{nid}"))
        self.assertTrue(is_notion_web_url(f"https://my.notion.site/{nid}?pvs=4"))
        self.assertFalse(is_notion_web_url("https://api.notion.com/v1/pages/123"))
        self.assertFalse(is_notion_web_url("https://example.com/page"))

        self.assertEqual(extract_notion_page_uuid_from_url(f"https://www.notion.so/ws/Page-{nid}"), nid)
        other = "11112222333344445555666677778888"
        self.assertEqual(
            extract_notion_page_uuid_from_url(f"https://www.notion.so/ws/DB-{other}?v=99999999999999999999999999999999&p={nid}"),
            nid,
        )
        self.assertEqual(extract_notion_page_uuid_from_url("https://www.notion.so/"), "")

    def test_extract_and_classify_adf_notion_links(self):
        cross_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        same_id = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        agg_id = "cccccccccccccccccccccccccccccccc"
        unmig_id = "dddddddddddddddddddddddddddddddd"
        adf = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "text",
                            "text": "別スペース移行済み",
                            "marks": [{"type": "link", "attrs": {"href": f"https://www.notion.so/ws/Cross-{cross_id}"}}],
                        },
                        {"type": "text", "text": " "},
                        {
                            "type": "text",
                            "text": "移行対象外",
                            "marks": [{"type": "link", "attrs": {"href": f"https://www.notion.so/ws/Out-{unmig_id}"}}],
                        },
                        {"type": "text", "text": "（⚠️ 移行対象外ページ）"},
                        {
                            "type": "text",
                            "text": "残留マーカー",
                            "marks": [{"type": "link", "attrs": {"href": f"https://www.notion.so/ws/Same-{same_id}"}}],
                        },
                        {"type": "text", "text": "（⚠️ 移行対象外ページ）"},
                    ],
                },
                {
                    "type": "blockCard",
                    "attrs": {"url": f"https://www.notion.so/ws/Agg-{agg_id}"},
                },
                {
                    "type": "inlineCard",
                    "attrs": {"url": f"https://www.notion.so/ws/UnmigNoMark-{unmig_id}"},
                },
            ],
        }
        refs = extract_adf_notion_links(adf)
        self.assertEqual(len(refs), 5)
        reg = {
            cross_id: {
                "notion_id": cross_id,
                "confluence_id": "201",
                "title": "Cross Page",
                "space_key": "SP2",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP2/pages/201",
                "is_agg": False,
            },
            same_id: {
                "notion_id": same_id,
                "confluence_id": "102",
                "title": "Same Page",
                "space_key": "SP1",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP1/pages/102",
                "is_agg": False,
            },
            agg_id: {
                "notion_id": agg_id,
                "confluence_id": "301",
                "title": "Agg Row",
                "space_key": "SP2",
                "node_type": "database_row",
                "url": "https://example.atlassian.net/wiki/spaces/SP2/pages/301#row-" + agg_id,
                "is_agg": True,
            },
        }
        snap = {
            "pages_with_notion_links": [
                {"id": "101", "title": "Src Page", "webui": "/spaces/SP1/pages/101", "refs": refs}
            ]
        }
        findings = classify_snapshot_notion_links(
            snap, space_key="SP1", web_base_url="https://example.atlassian.net/wiki", registry_by_nid=reg
        )
        cls_map = {(f["adf_node_type"], f["target_notion_id"], f["has_marker"]): f["classification"] for f in findings}
        self.assertEqual(cls_map[("text_link", cross_id, "no")], "MIGRATED_CROSS_SPACE")
        self.assertEqual(cls_map[("text_link", unmig_id, "yes")], "UNMIGRATED_WITH_MARKER")
        self.assertEqual(cls_map[("text_link", same_id, "yes")], "MIGRATED_WITH_MARKER")
        self.assertEqual(cls_map[("blockCard", agg_id, "no")], "MIGRATED_AGG_ROW")
        self.assertEqual(cls_map[("inlineCard", unmig_id, "no")], "UNMIGRATED_NO_MARKER")

    def test_patch_adf_migrated_notion_links(self):
        cross_url = "https://www.notion.so/ws/Cross-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        marked_url = "https://www.notion.so/ws/Marked-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        unmig_url = "https://www.notion.so/ws/Out-dddddddddddddddddddddddddddddddd"
        adf = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "text",
                            "text": cross_url,
                            "marks": [{"type": "link", "attrs": {"href": cross_url}}],
                        },
                        {"type": "text", "text": " "},
                        {
                            "type": "text",
                            "text": "元ラベル",
                            "marks": [{"type": "link", "attrs": {"href": marked_url}}],
                        },
                        {"type": "text", "text": "（⚠️ 移行対象外ページ）"},
                        {
                            "type": "text",
                            "text": "未移行",
                            "marks": [{"type": "link", "attrs": {"href": unmig_url}}],
                        },
                        {"type": "text", "text": "（⚠️ 移行対象外ページ）"},
                    ],
                }
            ],
        }
        patched, cnt = patch_adf_migrated_notion_links(
            adf,
            {
                cross_url: {"url": "https://example.atlassian.net/wiki/spaces/SP2/pages/201", "title": "Cross Title", "strip_marker": ""},
                marked_url: {"url": "https://example.atlassian.net/wiki/spaces/SP1/pages/102", "title": "Marked Title", "strip_marker": "1"},
            },
        )
        self.assertEqual(cnt, 2)
        nodes = patched["content"][0]["content"]
        # Raw URL label updated to Confluence page title
        self.assertEqual(nodes[0]["text"], "Cross Title")
        self.assertEqual(nodes[0]["marks"][0]["attrs"]["href"], "https://example.atlassian.net/wiki/spaces/SP2/pages/201")
        # Marked migrated link keeps custom label and strips trailing marker
        self.assertEqual(nodes[2]["text"], "元ラベル")
        self.assertEqual(nodes[2]["marks"][0]["attrs"]["href"], "https://example.atlassian.net/wiki/spaces/SP1/pages/102")
        # Unmigrated link and its marker remain untouched
        self.assertEqual(nodes[3]["marks"][0]["attrs"]["href"], unmig_url)
        self.assertEqual(nodes[4]["text"], "（⚠️ 移行対象外ページ）")

    def test_patch_storage_migrated_notion_links_uses_ri_page(self):
        cross_url = "https://www.notion.so/ws/Cross?a=1&b=2"
        same_url = "https://www.notion.so/ws/Same-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        unmig_url = "https://www.notion.so/ws/Out-dddddddddddddddddddddddddddddddd"
        storage = (
            f'<p><a href="https://www.notion.so/ws/Cross?a=1&amp;b=2">{cross_url.replace("&", "&amp;")}</a> '
            f'<a href="{same_url}">元ラベル</a>（⚠️ 移行対象外ページ） '
            f'<a href="{unmig_url}">未移行</a>（⚠️ 移行対象外ページ）</p>'
        )
        fixes = {
            cross_url: {
                "entry": {"confluence_id": "201", "title": "Cross Title", "space_key": "SP2", "node_type": "page", "is_agg": False, "url": ""},
                "strip_marker": "",
            },
            same_url: {
                "entry": {"confluence_id": "102", "title": "Same Title", "space_key": "SP1", "node_type": "page", "is_agg": False, "url": ""},
                "strip_marker": "1",
            },
        }
        out, cnt = patch_storage_migrated_notion_links(
            storage,
            fixes,
            source_space_key="SP1",
            web_base_url="https://example.atlassian.net/wiki",
        )
        self.assertEqual(cnt, 2)
        self.assertIn(
            '<ac:link ac:card-appearance="inline"><ri:page ri:space-key="SP2" ri:content-title="Cross Title" /><ac:link-body>Cross Title</ac:link-body></ac:link>',
            out,
        )
        # Custom label keeps plain <ac:link> without card-appearance
        self.assertIn(
            '<ac:link><ri:page ri:content-title="Same Title" /><ac:link-body>元ラベル</ac:link-body></ac:link>',
            out,
        )
        self.assertNotIn('Same Title</ac:link-body></ac:link>（⚠️ 移行対象外ページ）', out)
        self.assertIn(f'<a href="{unmig_url}">未移行</a>（⚠️ 移行対象外ページ）', out)

    def test_convert_applied_csv_links_to_ri_page(self):
        import csv
        import json
        import os
        import tempfile

        nid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        conf_url = "https://example.atlassian.net/wiki/spaces/SP2/pages/201"
        storage = f'<p><a href="{conf_url}">Cross Title</a></p>'
        puts = []

        class _Resp:
            def __init__(self, code, payload):
                self.status_code = code
                self._payload = payload
                self.text = json.dumps(payload, ensure_ascii=False)

            def json(self):
                return self._payload

        class _Sess:
            def request(self, method, url, params=None, json=None, auth=None, timeout=None):
                if method.upper() == "GET":
                    return _Resp(200, {"id": "101", "title": "Src", "version": {"number": 4}, "body": {"storage": {"value": storage}}})
                puts.append(json)
                return _Resp(200, {"id": "101"})

        reg = {
            nid: {
                "notion_id": nid,
                "confluence_id": "201",
                "title": "Cross Title",
                "space_key": "SP2",
                "node_type": "page",
                "url": conf_url,
                "is_agg": False,
                "wrapper_page_id": "",
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            csv_p = os.path.join(tmp, "applied.csv")
            with open(csv_p, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["source_space_key", "source_id", "classification", "target_notion_id", "applied"])
                w.writeheader()
                w.writerow({
                    "source_space_key": "SP1",
                    "source_id": "101",
                    "classification": "MIGRATED_CROSS_SPACE",
                    "target_notion_id": nid,
                    "applied": "updated(v4)",
                })
            cands, upd, fail = convert_applied_csv_links_to_ri_page(
                _Sess(),
                "https://example.atlassian.net/wiki",
                "https://example.atlassian.net/wiki",
                ("u", "t"),
                csv_p,
                reg,
                apply=True,
            )
            self.assertEqual((cands, upd, fail), (1, 1, 0))
            self.assertIn(
                '<ac:link ac:card-appearance="inline"><ri:page ri:space-key="SP2" ri:content-title="Cross Title" /><ac:link-body>Cross Title</ac:link-body></ac:link>',
                puts[0]["body"]["value"],
            )

    def test_convert_applied_matches_slug_query_and_skips_anchor(self):
        entry = {
            "confluence_id": "201",
            "title": "Cross Title",
            "space_key": "SP2",
            "node_type": "page",
            "is_agg": False,
            "url": "",
        }
        storage = (
            '<p><a href="/wiki/spaces/SP2/pages/201/Cross+Title?atlOrigin=abc">表示ラベル</a> '
            '<a href="https://example.atlassian.net/wiki/pages/viewpage.action?pageId=201">Cross Title</a> '
            '<a href="https://example.atlassian.net/wiki/spaces/SP2/pages/201#row-abc">アンカー維持</a> '
            '<ac:link><ri:page ri:space-key="SP2" ri:content-title="Cross Title" ri:version-at-save="4" /><ac:link-body>Cross Title</ac:link-body></ac:link> '
            '<ac:link><ri:page ri:space-key="SP2" ri:content-title="Cross Title" ri:version-at-save="4" /><ac:link-body>カスタム表示</ac:link-body></ac:link></p>'
        )
        out, cnt = patch_storage_migrated_notion_links(
            storage,
            {},
            source_space_key="SP1",
            web_base_url="https://example.atlassian.net/wiki",
            fix_by_cid={"201": {"entry": entry, "strip_marker": ""}},
        )
        self.assertEqual(cnt, 3)
        self.assertIn(
            '<ac:link><ri:page ri:space-key="SP2" ri:content-title="Cross Title" /><ac:link-body>表示ラベル</ac:link-body></ac:link>',
            out,
        )
        self.assertIn(
            '<ac:link ac:card-appearance="inline"><ri:page ri:space-key="SP2" ri:content-title="Cross Title" /><ac:link-body>Cross Title</ac:link-body></ac:link>',
            out,
        )
        self.assertIn(
            '<ac:link ac:card-appearance="inline"><ri:page ri:space-key="SP2" ri:content-title="Cross Title" ri:version-at-save="4" /><ac:link-body>Cross Title</ac:link-body></ac:link>',
            out,
        )
        self.assertIn(
            '<ac:link><ri:page ri:space-key="SP2" ri:content-title="Cross Title" ri:version-at-save="4" /><ac:link-body>カスタム表示</ac:link-body></ac:link>',
            out,
        )
        self.assertIn('#row-abc">アンカー維持</a>', out)


if __name__ == "__main__":
    unittest.main()
