import unittest

from scripts.list_external_page_callouts import (
    classify_snapshot_callouts,
    extract_storage_external_page_callouts,
)


class TestListExternalPageCallouts(unittest.TestCase):
    def test_extract_storage_external_page_callouts_with_markers(self):
        storage = (
            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-start:m1</ac:parameter></ac:structured-macro>'
            '<ac:structured-macro ac:name="note">'
            '<ac:parameter ac:name="title">移行対象外の外部ページ: 子ページA</ac:parameter>'
            '<ac:rich-text-body><p>body</p></ac:rich-text-body>'
            '</ac:structured-macro>'
            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-end:m1</ac:parameter></ac:structured-macro>'
            '<ac:structured-macro ac:name="note">'
            '<ac:parameter ac:name="title">移行対象外の外部ページ: 子ページB</ac:parameter>'
            '<ac:rich-text-body><p>body</p></ac:rich-text-body>'
            '</ac:structured-macro>'
        )
        hits = extract_storage_external_page_callouts(storage)
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["label"], "子ページA")
        self.assertEqual(hits[0]["marker_id"], "m1")
        self.assertEqual(hits[1]["label"], "子ページB")
        self.assertEqual(hits[1]["marker_id"], "")

    def test_classify_snapshot_callouts(self):
        nid_same = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        nid_unmig = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        nid_title = "cccccccccccccccccccccccccccccccc"
        nodes_by_nid = {
            nid_same: {
                "notion_id": nid_same,
                "confluence_id": "201",
                "title": "子ページA",
                "raw_title": "子ページA",
                "space_key": "SP1",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP1/pages/201",
                "is_agg": False,
            },
            nid_title: {
                "notion_id": nid_title,
                "confluence_id": "202",
                "title": "子ページB",
                "raw_title": "子ページB",
                "space_key": "SP1",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP1/pages/202",
                "is_agg": False,
            },
        }
        nodes_by_title_cf = {
            "子ページa": [nodes_by_nid[nid_same]],
            "子ページb": [nodes_by_nid[nid_title]],
        }
        refs_by_marker = {
            "m1": {"target_notion_id": nid_same, "_ref_list": "unresolved"},
            "m2": {"target_notion_id": nid_unmig, "_ref_list": "unresolved"},
            "m3": {"target_notion_id": "el_12345", "_ref_list": "unresolved"},
        }
        snap = {
            "pages_with_callouts": [
                {
                    "id": "101",
                    "title": "Parent",
                    "webui": "/spaces/SP1/pages/101",
                    "callouts": [
                        {"callout_title": "移行対象外の外部ページ: 子ページA", "label": "子ページA", "marker_id": "m1"},
                        {"callout_title": "移行対象外の外部ページ: 未移行C", "label": "未移行C", "marker_id": "m2"},
                        {"callout_title": "移行対象外の外部ページ: 子ページB", "label": "子ページB", "marker_id": "m3"},
                    ],
                }
            ]
        }
        findings = classify_snapshot_callouts(
            snap,
            space_key="SP1",
            web_base_url="https://example.atlassian.net/wiki",
            nodes_by_nid=nodes_by_nid,
            nodes_by_title_cf=nodes_by_title_cf,
            refs_by_marker=refs_by_marker,
        )
        by_lbl = {f["label"]: f for f in findings}
        self.assertEqual(by_lbl["子ページA"]["classification"], "MIGRATED_MARKER_STUCK_SAME_SPACE")
        self.assertEqual(by_lbl["子ページA"]["ref_list"], "unresolved")
        self.assertEqual(by_lbl["未移行C"]["classification"], "UNMIGRATED_CONFIRMED_MARKER")
        self.assertEqual(by_lbl["子ページB"]["classification"], "MIGRATED_TITLE_MATCH_SAME_SPACE")
        self.assertEqual(by_lbl["子ページB"]["target_id_kind"], "non_uuid")


if __name__ == "__main__":
    unittest.main()
