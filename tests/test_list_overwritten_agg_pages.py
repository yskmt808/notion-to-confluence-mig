import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from scripts import list_overwritten_agg_pages as mod


class TestListOverwrittenAggPages(unittest.TestCase):
    def test_collect_and_inspect_detects_overwritten_subpages_and_details(self):
        reg = {
            "version": 1,
            "nodes": {
                "row1__subpages": {
                    "confluence_id": "100",
                    "title": "Row 1 - 子ページ集約 (2)",
                    "space_key": "SP1",
                    "node_type": "page",
                },
                "sub1": {
                    "notion_id": "sub1",
                    "confluence_id": "100",
                    "title": "Child Sub 1",
                    "space_key": "SP1",
                    "node_type": "page",
                    "aggregated_page_title": "Row 1 - 子ページ集約 (2)",
                    "aggregated_anchor": "row-sub1",
                },
                "row2__subpages": {
                    "confluence_id": "101",
                    "title": "Row 2 - 子ページ集約",
                    "space_key": "SP1",
                    "node_type": "page",
                },
                "db1__details__1": {
                    "confluence_id": "200",
                    "title": "DB1 - 詳細",
                    "space_key": "SP1",
                    "node_type": "page",
                },
                "r1": {
                    "notion_id": "r1",
                    "confluence_id": "200",
                    "title": "Rec 1",
                    "space_key": "SP1",
                    "node_type": "database_row",
                    "aggregated_page_title": "DB1 - 詳細",
                    "aggregated_anchor": "row-r1",
                },
                "other__subpages": {
                    "confluence_id": "300",
                    "title": "Other Space",
                    "space_key": "SP2",
                    "node_type": "page",
                },
            },
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "registry.json")
            with open(reg_path, "w", encoding="utf-8") as f:
                json.dump(reg, f)

            targets, members = mod.collect_agg_targets_from_registry([reg_path], space_keys=["SP1"])
            self.assertEqual([t["confluence_id"] for t in targets], ["200", "100", "101"])
            self.assertEqual(len(members["100"]), 1)
            self.assertEqual(len(members["200"]), 1)

            def _fake_fetch(_sess, _base, _auth, pid, version=None):
                if pid == "100" and version is None:
                    return 200, {
                        "status": "current",
                        "title": "Row 1 - 子ページ集約 (2)",
                        "version": {"number": 4},
                        "space": {"key": "SP1"},
                        "body": {"storage": {"value": "<p>single child body</p>"}},
                        "ancestors": [{"id": "50", "title": "Row 1"}],
                    }, ""
                if pid == "100" and version == 3:
                    return 200, {
                        "status": "current",
                        "title": "Row 1 - 子ページ集約 (2)",
                        "version": {"number": 3},
                        "body": {"storage": {"value": '<ac:parameter ac:name="">row-subpages-top</ac:parameter><p>pass2</p>'}},
                    }, ""
                if pid == "100" and version == 2:
                    return 200, {
                        "status": "current",
                        "title": "Row 1 - 子ページ集約 (2)",
                        "version": {"number": 2},
                        "body": {"storage": {"value": '<ac:parameter ac:name="">row-subpages-top</ac:parameter><p>pass1</p>'}},
                    }, ""
                if pid == "100" and version == 1:
                    return 200, {
                        "status": "current",
                        "title": "Row 1 - 子ページ集約 (2)",
                        "version": {"number": 1},
                        "body": {"storage": {"value": "<p>子ページ集約ページを生成中...</p>"}},
                    }, ""
                if pid == "101":
                    return 200, {
                        "status": "current",
                        "title": "Row 2 - 子ページ集約",
                        "version": {"number": 2},
                        "space": {"key": "SP1"},
                        "body": {"storage": {"value": '<ac:parameter ac:name="">row-subpages-top</ac:parameter>'}},
                        "ancestors": [],
                    }, ""
                if pid == "200" and version is None:
                    return 200, {
                        "status": "current",
                        "title": "DB1 - 詳細",
                        "version": {"number": 3},
                        "space": {"key": "SP1"},
                        "body": {"storage": {"value": "<p>single row body</p>"}},
                        "ancestors": [{"id": "99", "title": "DB1"}],
                    }, ""
                if pid == "200" and version == 2:
                    return 200, {
                        "status": "current",
                        "title": "DB1 - 詳細",
                        "version": {"number": 2},
                        "body": {"storage": {"value": "<p><strong>📑 目次（集約レコード一覧）</strong></p>"}},
                    }, ""
                if pid == "200" and version == 1:
                    return 200, {
                        "status": "current",
                        "title": "DB1 - 詳細",
                        "version": {"number": 1},
                        "body": {"storage": {"value": "<p>詳細ページを生成中...</p>"}},
                    }, ""
                return 404, None, "not found"

            with patch.object(mod, "_fetch_page_body", side_effect=_fake_fetch), \
                 patch.object(mod, "_update_page_body_v2", return_value=(200, "")) as mock_upd:
                results = mod.inspect_agg_targets(
                    MagicMock(),
                    "https://example.atlassian.net/wiki",
                    "https://example.atlassian.net/wiki",
                    ("u", "t"),
                    targets,
                    members,
                    workers=2,
                    restore_latest_agg=True,
                    apply_restore=True,
                )

            by_cid = {r["confluence_id"]: r for r in results}
            self.assertEqual(by_cid["100"]["status"], "OVERWRITTEN_SUBPAGES")
            self.assertEqual(by_cid["100"]["latest_agg_version"], 3)
            self.assertEqual(by_cid["100"]["restore_status"], "RESTORED")
            self.assertEqual(by_cid["100"]["parent_id"], "50")
            self.assertEqual(by_cid["200"]["status"], "OVERWRITTEN_DETAILS")
            self.assertEqual(by_cid["200"]["latest_agg_version"], 2)
            self.assertEqual(by_cid["200"]["restore_status"], "RESTORED")
            self.assertEqual(by_cid["101"]["status"], "OK")
            self.assertEqual(mock_upd.call_count, 2)
            self.assertIn("pass2", [c.kwargs["body"] for c in mock_upd.call_args_list][0] + [c.kwargs["body"] for c in mock_upd.call_args_list][1])

    def test_fetch_page_body_uses_v2_endpoint_and_version_param(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"id": "100", "version": {"number": 1}}
        with patch.object(mod, "_http_request_with_retry", return_value=mock_resp) as mock_req:
            code, data, err = mod._fetch_page_body(
                MagicMock(),
                "https://example.atlassian.net/wiki",
                ("u", "t"),
                "100",
                version=1,
            )
        self.assertEqual(code, 200)
        self.assertEqual(err, "")
        self.assertEqual(data["id"], "100")
        args, kwargs = mock_req.call_args
        self.assertEqual(args[2], "https://example.atlassian.net/wiki/api/v2/pages/100")
        self.assertEqual(kwargs["params"], {"body-format": "storage", "version": 1})

    def test_update_page_body_v2_passes_json_body_to_real_helper(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        dummy_session = MagicMock()
        dummy_session.request.return_value = mock_resp

        code, err = mod._update_page_body_v2(
            dummy_session,
            "https://example.atlassian.net/wiki",
            ("u", "t"),
            page_id="100",
            title="Row 1 - 子ページ集約 (2)",
            body='<ac:parameter ac:name="">row-subpages-top</ac:parameter>',
            current_version=3,
            message="Restore aggregated page from v2",
        )
        self.assertEqual(code, 200)
        self.assertEqual(err, "")
        dummy_session.request.assert_called_once()
        req_args, req_kwargs = dummy_session.request.call_args
        self.assertEqual(req_args[0], "PUT")
        self.assertEqual(req_args[1], "https://example.atlassian.net/wiki/api/v2/pages/100")
        self.assertEqual(req_kwargs["json"]["version"]["number"], 4)
        self.assertEqual(req_kwargs["json"]["title"], "Row 1 - 子ページ集約 (2)")


if __name__ == "__main__":
    unittest.main()
