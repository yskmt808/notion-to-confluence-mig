import json
import unittest

from scripts.list_undefined_links import (
    classify_and_collect_undefined_links,
    extract_adf_undefined_links,
    patch_adf_undefined_links,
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
        # Specs inlineCard stays inlineCard with pageId URL
        self.assertEqual(elems[0]["type"], "inlineCard")
        self.assertEqual(elems[0]["attrs"]["url"], "https://example.atlassian.net/wiki/spaces/SP/pages/20")
        # AggRow inlineCard converts to text link preserving #anchor
        self.assertEqual(elems[1]["type"], "text")
        self.assertEqual(elems[1]["marks"][0]["attrs"]["href"], "https://example.atlassian.net/wiki/spaces/SP/pages/99#row-agg")
        # Ambiguous and Unknown remain untouched
        self.assertIn("createpage.action", elems[2]["marks"][0]["attrs"]["href"])
        self.assertIn("createpage.action", elems[3]["marks"][0]["attrs"]["href"])


if __name__ == "__main__":
    unittest.main()
