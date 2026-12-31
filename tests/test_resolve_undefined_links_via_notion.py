import json
import os
import tempfile
import unittest

from scripts.resolve_undefined_links_via_notion import (
    _apply_notion_fixes_for_space,
    _pick_source_notion_ids,
    _resolve_target_from_notion_candidate,
    extract_adf_createpage_occurrences,
    extract_notion_link_candidates,
    extract_storage_row_anchors_for_titles,
    load_needed_backfill_blocks,
    match_notion_candidates,
    patch_adf_with_notion_fixes,
)


class _DummyResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class _DummySession:
    def __init__(self, adf_doc: dict):
        self.adf_doc = adf_doc
        self.put_calls = []

    def request(self, method, url, params=None, json=None, auth=None, timeout=None):
        if method.upper() == "GET":
            return _DummyResp(
                200,
                {
                    "id": "555",
                    "title": "Src Page",
                    "version": {"number": 3},
                    "body": {"atlas_doc_format": {"value": __import__("json").dumps(self.adf_doc, ensure_ascii=False)}},
                },
            )
        if method.upper() == "PUT":
            self.put_calls.append({"url": url, "json": json})
            return _DummyResp(200, {"id": "555"})
        raise AssertionError(f"Unexpected method: {method}")


class TestResolveUndefinedLinksViaNotion(unittest.TestCase):
    def test_extract_adf_createpage_occurrences_tracks_row_anchor_and_label(self):
        row_nid = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
        adf = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "extension",
                    "attrs": {
                        "extensionType": "com.atlassian.confluence.macro.core",
                        "extensionKey": "anchor",
                        "parameters": {"macroParams": {"": {"value": f"row-{row_nid}"}}},
                    },
                },
                {"type": "heading", "content": [{"type": "text", "text": "📄 対象行タイトル"}]},
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "text",
                            "text": "表示ラベル",
                            "marks": [
                                {
                                    "type": "link",
                                    "attrs": {
                                        "href": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP1&title=%E3%83%AA%E3%83%B3%E3%82%AF%E5%85%88"
                                    },
                                }
                            ],
                        }
                    ],
                },
            ],
        }
        occs = extract_adf_createpage_occurrences(adf, default_space_key="SP1")
        self.assertEqual(len(occs), 1)
        self.assertEqual(occs[0]["row_nid"], row_nid)
        self.assertEqual(occs[0]["link_label"], "表示ラベル")
        self.assertEqual(occs[0]["title"], "リンク先")
        self.assertEqual(occs[0]["section_heading"], "📄 対象行タイトル")

    def test_extract_storage_row_anchors_for_titles(self):
        nid = "11112222333344445555666677778888"
        storage = (
            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">row-'
            + nid
            + "</ac:parameter></ac:structured-macro>"
            '<p><ac:link><ri:page ri:content-title="Target A" /></ac:link></p>'
        )
        mapping = extract_storage_row_anchors_for_titles(storage)
        self.assertEqual(mapping, {"target a": [nid]})

    def test_extract_and_match_notion_candidates_variants(self):
        migrated_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        unmigrated_id = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        db_id = "cccccccccccccccccccccccccccccccc"
        blocks = [
            {
                "type": "paragraph",
                "id": "b1",
                "paragraph": {
                    "rich_text": [
                        {
                            "type": "mention",
                            "plain_text": "Migrated Page",
                            "mention": {"type": "page", "page": {"id": migrated_id}},
                        },
                        {
                            "type": "text",
                            "plain_text": "Lucid Diagram",
                            "text": {
                                "content": "Lucid Diagram",
                                "link": {"url": "https://lucid.app/lucidchart/1234/edit?paramA=1#"},
                            },
                        },
                        {
                            "type": "text",
                            "plain_text": "Out Of Scope",
                            "text": {
                                "content": "Out Of Scope",
                                "link": {"url": f"https://www.notion.so/myws/Out-Of-Scope-{unmigrated_id}"},
                            },
                        },
                    ]
                },
                "children_blocks": [
                    {
                        "type": "link_to_page",
                        "id": "b2",
                        "link_to_page": {"type": "database_id", "database_id": db_id},
                    }
                ],
            }
        ]
        cands = extract_notion_link_candidates(blocks)
        reg = {
            migrated_id: {
                "notion_id": migrated_id,
                "confluence_id": "9001",
                "space_key": "SP2",
                "node_type": "page",
                "title": "Migrated Page",
                "raw_title": "Migrated Page",
                "url": "https://example.atlassian.net/wiki/spaces/SP2/pages/9001",
                "is_agg": False,
            },
            db_id: {
                "notion_id": db_id,
                "confluence_id": "9002",
                "space_key": "SP1",
                "node_type": "database",
                "title": "Shared DB",
                "raw_title": "Shared DB",
                "url": "https://example.atlassian.net/wiki/spaces/SP1/database/9002",
                "wrapper_page_id": "9003",
                "is_agg": False,
            },
        }

        m1, tier1 = match_notion_candidates(cands, target_title="Migrated Page", link_label="", registry_by_nid=reg)
        self.assertEqual(tier1, "exact_target_title")
        self.assertEqual(len(m1), 1)
        r1 = _resolve_target_from_notion_candidate(
            m1[0], reg, web_base_url="https://example.atlassian.net/wiki", source_space_key="SP1", target_title="Migrated Page"
        )
        self.assertEqual(r1["status"], "RESOLVED_MIGRATED_PAGE")
        self.assertEqual(r1["root_cause"], "CROSS_SPACE_LINK")
        self.assertEqual(r1["fix_url"], "https://example.atlassian.net/wiki/spaces/SP2/pages/9001")

        m2, tier2 = match_notion_candidates(cands, target_title="Self Page", link_label="Lucid Diagram", registry_by_nid=reg)
        self.assertEqual(tier2, "exact_link_label")
        r2 = _resolve_target_from_notion_candidate(
            m2[0], reg, web_base_url="https://example.atlassian.net/wiki", source_space_key="SP1", target_title="Self Page"
        )
        self.assertEqual(r2["status"], "RESOLVED_EXTERNAL_URL")
        self.assertEqual(r2["root_cause"], "EXTERNAL_URL_WITH_HASH")

        m3, _ = match_notion_candidates(cands, target_title="Out Of Scope", link_label="Out Of Scope", registry_by_nid=reg)
        r3 = _resolve_target_from_notion_candidate(
            m3[0], reg, web_base_url="https://example.atlassian.net/wiki", source_space_key="SP1", target_title="Out Of Scope"
        )
        self.assertEqual(r3["status"], "RESOLVED_UNMIGRATED")
        self.assertEqual(r3["fix_url"], f"https://www.notion.so/myws/Out-Of-Scope-{unmigrated_id}")

        m4, tier4 = match_notion_candidates(cands, target_title="Shared DB", link_label="", registry_by_nid=reg)
        self.assertEqual(tier4, "exact_registry_title")
        r4 = _resolve_target_from_notion_candidate(
            m4[0], reg, web_base_url="https://example.atlassian.net/wiki", source_space_key="SP1", target_title="Shared DB"
        )
        self.assertEqual(r4["status"], "RESOLVED_MIGRATED_DB")
        self.assertEqual(r4["fix_url"], "https://example.atlassian.net/wiki/spaces/SP1/pages/9003")

    def test_patch_adf_with_notion_fixes_strict_label_and_unmigrated(self):
        adf = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "inlineCard",
                            "attrs": {
                                "url": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP1&title=SameTitle"
                            },
                        },
                        {
                            "type": "text",
                            "text": "UnresolvedLabel",
                            "marks": [
                                {
                                    "type": "link",
                                    "attrs": {
                                        "href": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP1&title=SameTitle"
                                    },
                                }
                            ],
                        },
                        {
                            "type": "text",
                            "text": "OutPage",
                            "marks": [
                                {
                                    "type": "link",
                                    "attrs": {
                                        "href": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP1&title=OutPage"
                                    },
                                }
                            ],
                        },
                    ],
                }
            ],
        }
        fixes = {
            ("sp1", "sametitle", ""): {"url": "https://example.atlassian.net/wiki/spaces/SP2/pages/123", "label": "SameTitle", "mode": "page"},
            ("sp1", "outpage", "outpage"): {"url": "https://www.notion.so/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "label": "OutPage", "mode": "unmigrated"},
        }
        patched, cnt = patch_adf_with_notion_fixes(adf, fixes, default_space_key="SP1")
        self.assertEqual(cnt, 2)
        nodes = patched["content"][0]["content"]
        self.assertEqual(nodes[0]["attrs"]["url"], "https://example.atlassian.net/wiki/spaces/SP2/pages/123")
        self.assertIn("createpage.action", nodes[1]["marks"][0]["attrs"]["href"])
        self.assertEqual(nodes[2]["marks"][0]["attrs"]["href"], "https://www.notion.so/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
        self.assertEqual(nodes[3]["text"], "（⚠️ 移行対象外ページ）")

    def test_load_needed_backfill_blocks_only_loads_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows_dir = os.path.join(tmp, "dbs", "db1", "rows")
            os.makedirs(rows_dir)
            target_id = "1234567890abcdef1234567890abcdef"
            other_id = "fedcba0987654321fedcba0987654321"
            with open(os.path.join(rows_dir, f"{target_id}.json"), "w", encoding="utf-8") as f:
                json.dump({"id": target_id, "blocks": [{"type": "paragraph"}]}, f)
            with open(os.path.join(rows_dir, f"{other_id}.json"), "w", encoding="utf-8") as f:
                f.write("{invalid json should not be read")

            found = load_needed_backfill_blocks(tmp, {target_id})
            self.assertEqual(list(found.keys()), [target_id])

    def test_pick_source_notion_ids_prefers_row_anchor_and_heading(self):
        nid1 = "11111111111111111111111111111111"
        nid2 = "22222222222222222222222222222222"
        entries = [
            {"notion_id": nid1, "is_agg": True, "title": "Alpha", "raw_title": "Alpha"},
            {"notion_id": nid2, "is_agg": True, "title": "Beta", "raw_title": "Beta"},
        ]
        ids, method = _pick_source_notion_ids(entries, nid2, "📄 Alpha", {}, "Target")
        self.assertEqual(ids, [nid2])
        self.assertEqual(method, "adf_row_anchor")

        ids2, method2 = _pick_source_notion_ids(entries, "", "📄 Alpha", {}, "Target")
        self.assertEqual(ids2, [nid1])
        self.assertEqual(method2, "heading_match")

    def test_apply_skips_missing_target_page_and_updates_valid(self):
        adf = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "inlineCard",
                            "attrs": {"url": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP1&title=Valid"},
                        },
                        {
                            "type": "inlineCard",
                            "attrs": {"url": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP1&title=Stale"},
                        },
                    ],
                }
            ],
        }
        sess = _DummySession(adf)
        rows = [
            {
                "source_space_key": "SP1",
                "source_id": "555",
                "target_space_key": "SP1",
                "target_title": "Valid",
                "link_label": "",
                "notion_resolution": "RESOLVED_MIGRATED_PAGE",
                "notion_fix_mode": "page",
                "notion_fix_url": "https://example.atlassian.net/wiki/spaces/SP2/pages/101",
                "notion_fix_cid": "101",
                "applied": "",
            },
            {
                "source_space_key": "SP1",
                "source_id": "555",
                "target_space_key": "SP1",
                "target_title": "Stale",
                "link_label": "",
                "notion_resolution": "RESOLVED_MIGRATED_PAGE",
                "notion_fix_mode": "page",
                "notion_fix_url": "https://example.atlassian.net/wiki/spaces/SP2/pages/999",
                "notion_fix_cid": "999",
                "applied": "",
            },
        ]
        upd, fail = _apply_notion_fixes_for_space(
            sess,
            "https://example.atlassian.net/wiki",
            ("u", "t"),
            "SP1",
            rows,
            verify_page_exists=lambda cid: cid == "101",
            verify_database_exists=lambda cid: True,
        )
        self.assertEqual((upd, fail), (1, 0))
        self.assertEqual(rows[0]["applied"], "updated(v4)")
        self.assertEqual(rows[1]["applied"], "skipped_target_page_missing")
        self.assertEqual(len(sess.put_calls), 1)

    def test_expand_anchor_scoping_and_valid_row_nids_filter(self):
        parent_nid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        sub_nid = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        foreign_nid = "ffffffffffffffffffffffffffffffff"
        adf = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "extension",
                    "attrs": {
                        "extensionKey": "anchor",
                        "parameters": {"macroParams": {"": {"value": f"row-{parent_nid}"}}},
                    },
                },
                {
                    "type": "extension",
                    "attrs": {
                        "extensionKey": "anchor",
                        "parameters": {"macroParams": {"": {"value": f"row-{foreign_nid}"}}},
                    },
                },
                {
                    "type": "expand",
                    "attrs": {"title": "📄 子ページ"},
                    "content": [
                        {
                            "type": "extension",
                            "attrs": {
                                "extensionKey": "anchor",
                                "parameters": {"macroParams": {"": {"value": f"row-{sub_nid}"}}},
                            },
                        },
                        {
                            "type": "paragraph",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "タスク管理",
                                    "marks": [
                                        {
                                            "type": "link",
                                            "attrs": {
                                                "href": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP1&title=%E3%82%BF%E3%82%B9%E3%82%AF%E7%AE%A1%E7%90%86"
                                            },
                                        }
                                    ],
                                }
                            ],
                        },
                    ],
                },
                {
                    "type": "extension",
                    "attrs": {
                        "extensionKey": "other-macro",
                        "parameters": {"macroParams": {"ref": {"value": f"row-{sub_nid}"}}},
                    },
                },
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "text",
                            "text": "タスク管理",
                            "marks": [
                                {
                                    "type": "link",
                                    "attrs": {
                                        "href": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP1&title=%E3%82%BF%E3%82%B9%E3%82%AF%E7%AE%A1%E7%90%86"
                                    },
                                }
                            ],
                        }
                    ],
                },
            ],
        }
        valid = {parent_nid, sub_nid}
        occs = extract_adf_createpage_occurrences(adf, default_space_key="SP1", valid_row_nids=valid)
        self.assertEqual(len(occs), 2)
        self.assertEqual(occs[0]["row_nid"], sub_nid)
        self.assertEqual(occs[1]["row_nid"], parent_nid)

        # Storage fallback also filters out foreign row UUIDs
        storage = (
            f'<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">row-{foreign_nid}</ac:parameter></ac:structured-macro>'
            '<p><ac:link><ri:page ri:content-title="Target A" /></ac:link></p>'
            f'<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">row-{parent_nid}</ac:parameter></ac:structured-macro>'
            '<p><ac:link><ri:page ri:content-title="Target A" /></ac:link></p>'
        )
        self.assertEqual(extract_storage_row_anchors_for_titles(storage, valid_row_nids=valid), {"target a": [parent_nid]})

    def test_row_scoped_patch_prevents_cross_row_overwrite(self):
        row_a = "11111111111111111111111111111111"
        row_b = "22222222222222222222222222222222"
        adf = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "extension",
                    "attrs": {
                        "extensionKey": "anchor",
                        "parameters": {"macroParams": {"": {"value": f"row-{row_a}"}}},
                    },
                },
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "text",
                            "text": "タスク管理",
                            "marks": [
                                {
                                    "type": "link",
                                    "attrs": {
                                        "href": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP1&title=%E3%82%BF%E3%82%B9%E3%82%AF%E7%AE%A1%E7%90%86"
                                    },
                                }
                            ],
                        }
                    ],
                },
                {
                    "type": "extension",
                    "attrs": {
                        "extensionKey": "anchor",
                        "parameters": {"macroParams": {"": {"value": f"row-{row_b}"}}},
                    },
                },
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "text",
                            "text": "タスク管理",
                            "marks": [
                                {
                                    "type": "link",
                                    "attrs": {
                                        "href": "https://example.atlassian.net/wiki/pages/createpage.action?spaceKey=SP1&title=%E3%82%BF%E3%82%B9%E3%82%AF%E7%AE%A1%E7%90%86"
                                    },
                                }
                            ],
                        }
                    ],
                },
            ],
        }
        sess = _DummySession(adf)
        rows = [
            {
                "source_space_key": "SP1",
                "source_id": "555",
                "row_nid": row_a,
                "target_space_key": "SP1",
                "target_title": "タスク管理",
                "link_label": "タスク管理",
                "notion_resolution": "RESOLVED_MIGRATED_PAGE",
                "notion_fix_mode": "page",
                "notion_fix_url": "https://example.atlassian.net/wiki/spaces/SP2/pages/202",
                "notion_fix_cid": "202",
                "applied": "",
            }
        ]
        upd, fail = _apply_notion_fixes_for_space(
            sess,
            "https://example.atlassian.net/wiki",
            ("u", "t"),
            "SP1",
            rows,
            verify_page_exists=lambda cid: True,
            verify_database_exists=lambda cid: True,
            valid_row_nids_by_page={"555": {row_a, row_b}},
        )
        self.assertEqual((upd, fail), (1, 0))
        patched_doc = json.loads(sess.put_calls[0]["json"]["body"]["value"])
        href_a = patched_doc["content"][1]["content"][0]["marks"][0]["attrs"]["href"]
        href_b = patched_doc["content"][3]["content"][0]["marks"][0]["attrs"]["href"]
        self.assertEqual(href_a, "https://example.atlassian.net/wiki/spaces/SP2/pages/202")
        # Row B was unresolved, so it must NOT be overwritten by Row A's fix!
        self.assertIn("createpage.action", href_b)


if __name__ == "__main__":
    unittest.main()
