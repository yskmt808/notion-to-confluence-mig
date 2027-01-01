import json
import os
import tempfile
import unittest

from scripts.list_external_page_callouts import (
    apply_stuck_marker_fixes,
    classify_snapshot_callouts,
    extract_storage_external_page_callouts,
)


class _DummyResp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class _DummySession:
    def __init__(self, storage_body):
        self.storage_body = storage_body
        self.put_calls = []

    def request(self, method, url, params=None, json=None, auth=None, timeout=None):
        if method.upper() == "GET":
            if params and params.get("body-format") == "storage":
                return _DummyResp(
                    200,
                    {
                        "id": "101",
                        "title": "Parent",
                        "version": {"number": 2},
                        "body": {"storage": {"value": self.storage_body}},
                    },
                )
            return _DummyResp(200, {"id": "201", "status": "current"})
        if method.upper() == "PUT":
            self.put_calls.append(json)
            return _DummyResp(200, {"id": "101"})
        raise AssertionError(method)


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

    def test_extract_does_not_bridge_preceding_note_macro(self):
        storage = (
            '<ac:structured-macro ac:name="note">'
            '<ac:parameter ac:name="title">通常の注記</ac:parameter>'
            '<ac:rich-text-body><p>unrelated</p></ac:rich-text-body>'
            '</ac:structured-macro>'
            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-start:m99</ac:parameter></ac:structured-macro>'
            '<ac:structured-macro ac:name="note">'
            '<ac:parameter ac:name="title">移行対象外の外部ページ: 子ページX</ac:parameter>'
            '<ac:rich-text-body><p>body</p></ac:rich-text-body>'
            '</ac:structured-macro>'
            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-end:m99</ac:parameter></ac:structured-macro>'
        )
        hits = extract_storage_external_page_callouts(storage)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["label"], "子ページX")
        self.assertEqual(hits[0]["marker_id"], "m99")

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

    def test_apply_stuck_marker_fixes_updates_page_and_registry(self):
        nid_same = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        nid_unmig = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        storage = (
            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-start:m1</ac:parameter></ac:structured-macro>'
            '<ac:structured-macro ac:name="note"><ac:parameter ac:name="title">移行対象外の外部ページ: 子ページA</ac:parameter>'
            '<ac:rich-text-body><p>body</p></ac:rich-text-body></ac:structured-macro>'
            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-end:m1</ac:parameter></ac:structured-macro>'
            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-start:m2</ac:parameter></ac:structured-macro>'
            '<ac:structured-macro ac:name="note"><ac:parameter ac:name="title">移行対象外の外部ページ: 未移行C</ac:parameter>'
            '<ac:rich-text-body><p>body</p></ac:rich-text-body></ac:structured-macro>'
            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-end:m2</ac:parameter></ac:structured-macro>'
        )
        sess = _DummySession(storage)
        nodes = {
            nid_same: {
                "notion_id": nid_same,
                "confluence_id": "201",
                "title": "子ページA",
                "space_key": "SP1",
                "node_type": "page",
                "url": "https://example.atlassian.net/wiki/spaces/SP1/pages/201",
                "is_agg": False,
            }
        }
        findings = [
            {
                "classification": "MIGRATED_MARKER_STUCK_SAME_SPACE",
                "source_space_key": "SP1",
                "source_id": "101",
                "marker_id": "m1",
                "target_notion_id": nid_same,
                "label": "子ページA",
                "applied": "",
            },
            {
                "classification": "UNMIGRATED_CONFIRMED_MARKER",
                "source_space_key": "SP1",
                "source_id": "101",
                "marker_id": "m2",
                "target_notion_id": nid_unmig,
                "label": "未移行C",
                "applied": "",
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = os.path.join(tmp, "registry.json")
            with open(reg_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "nodes": nodes,
                        "unresolved_references": [
                            {"marker_id": "m1", "target_notion_id": nid_same, "source_confluence_id": "101"},
                            {"marker_id": "m2", "target_notion_id": nid_unmig, "source_confluence_id": "101"},
                        ],
                        "resolved_references": [],
                    },
                    f,
                )
            upd, fail, res = apply_stuck_marker_fixes(
                sess,
                "https://example.atlassian.net/wiki",
                "https://example.atlassian.net/wiki",
                ("u", "t"),
                findings,
                nodes,
                registry_path=reg_path,
            )
            self.assertEqual((upd, fail, res), (1, 0, 1))
            body_out = sess.put_calls[0]["body"]["value"]
            self.assertIn('<ri:page ri:content-title="子ページA" />', body_out)
            self.assertNotIn("unresolved-start:m1", body_out)
            self.assertIn("unresolved-start:m2", body_out)
            with open(reg_path, "r", encoding="utf-8") as f:
                reg_after = json.load(f)
            self.assertEqual([r["marker_id"] for r in reg_after["unresolved_references"]], ["m2"])
            self.assertEqual([r["marker_id"] for r in reg_after["resolved_references"]], ["m1"])

    def test_extract_and_apply_external_db_callout(self):
        db_nid = "cccccccccccccccccccccccccccccccc"
        storage = (
            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-start:db1</ac:parameter></ac:structured-macro>'
            '<ac:structured-macro ac:name="note">'
            '<ac:parameter ac:name="title">未展開の外部データベース: タスクDB</ac:parameter>'
            '<ac:rich-text-body><p>body</p></ac:rich-text-body>'
            '</ac:structured-macro>'
            '<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-end:db1</ac:parameter></ac:structured-macro>'
        )
        hits = extract_storage_external_page_callouts(storage)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["callout_kind"], "external_db")
        self.assertEqual(hits[0]["label"], "タスクDB")
        self.assertEqual(hits[0]["marker_id"], "db1")

        sess = _DummySession(storage)
        nodes = {
            db_nid: {
                "notion_id": db_nid,
                "confluence_id": "777",
                "title": "タスクDB",
                "space_key": "SP1",
                "node_type": "database",
                "url": "https://example.atlassian.net/wiki/spaces/SP1/database/777",
                "is_agg": False,
                "views": {"すべてのデータ": "v-default", "ボード": "v-board"},
                "views_info": [{"id": "v-board", "type": "board"}],
            }
        }
        findings = [
            {
                "callout_kind": "external_db",
                "classification": "MIGRATED_MARKER_STUCK_SAME_SPACE",
                "source_space_key": "SP1",
                "source_id": "101",
                "marker_id": "db1",
                "ref_type": "db_view",
                "is_simple_link": "",
                "view_spec": {"type": "board", "name": "ボード"},
                "target_notion_id": db_nid,
                "label": "タスクDB",
                "applied": "",
            }
        ]
        upd, fail, res = apply_stuck_marker_fixes(
            sess,
            "https://example.atlassian.net/wiki",
            "https://example.atlassian.net/wiki",
            ("u", "t"),
            findings,
            nodes,
        )
        self.assertEqual((upd, fail, res), (1, 0, 1))
        out_body = sess.put_calls[0]["body"]["value"]
        self.assertIn("https://example.atlassian.net/wiki/spaces/SP1/database/777", out_body)
        self.assertIn("v-board", out_body)
        self.assertNotIn("unresolved-start:db1", out_body)


if __name__ == "__main__":
    unittest.main()
