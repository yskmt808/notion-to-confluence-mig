"""ConfluenceClient の HTTP 層（requests モック）単体テスト (TCK_00003)。

上位ロジックのテストは `importer.client` を MagicMock で丸ごと差し替えているため、
実際のリクエスト URL・ペイロード・ページネーション・リトライ・エラー処理が未検証だった。
ここでは `src.importer.requests` をモックし、クライアント自身の挙動を検証する。
"""

import unittest
from unittest.mock import MagicMock, patch

from src.importer import ConfluenceClient

BASE = "https://example.atlassian.net/wiki"


def R(status=200, data=None, text=""):
    """requests.Response 互換のモック。"""
    r = MagicMock()
    r.status_code = status
    r.ok = status < 400
    r.text = text
    r.json.return_value = data if data is not None else {}
    return r


class ClientTestCase(unittest.TestCase):
    def setUp(self):
        self.client = ConfluenceClient("https://example.atlassian.net", "user@example.com", "tok")
        p = patch("src.importer.requests")
        self.req = p.start()
        self.addCleanup(p.stop)
        s = patch("src.importer.time.sleep")
        self.sleep = s.start()
        self.addCleanup(s.stop)


class TestBaseUrlNormalization(unittest.TestCase):
    def test_wiki_suffix_and_whitespace(self):
        for raw in (
            "https://example.atlassian.net",
            "https://example.atlassian.net/",
            "  https://example.atlassian.net/wiki  ",
            "https://example.atlassian.net/wiki/",
        ):
            with self.subTest(raw=raw):
                c = ConfluenceClient(raw, "u", "t")
                self.assertEqual(c.base_url, BASE)
                self.assertEqual(c.auth, ("u", "t"))


class TestPageLookup(ClientTestCase):
    def test_get_page_by_title_returns_first_result_and_sends_params(self):
        self.req.get.return_value = R(200, {"results": [{"id": "1"}, {"id": "2"}]})
        self.assertEqual(self.client.get_page_by_title("SP", "Title"), {"id": "1"})
        args, kwargs = self.req.get.call_args
        self.assertEqual(args[0], f"{BASE}/rest/api/content")
        self.assertEqual(kwargs["params"], {"spaceKey": "SP", "title": "Title", "expand": "version,ancestors"})
        self.assertEqual(kwargs["auth"], ("user@example.com", "tok"))

    def test_get_page_by_title_none_on_empty_or_error(self):
        self.req.get.return_value = R(200, {"results": []})
        self.assertIsNone(self.client.get_page_by_title("SP", "T"))
        self.req.get.return_value = R(500)
        self.assertIsNone(self.client.get_page_by_title("SP", "T"))

    def test_get_page_by_title_truncates_long_title(self):
        self.req.get.return_value = R(200, {"results": []})
        self.client.get_page_by_title("SP", "A" * 300)
        sent = self.req.get.call_args.kwargs["params"]["title"]
        self.assertEqual(len(sent), 255)
        self.assertTrue(sent.endswith("..."))

    def test_get_page_by_title_caps_cql_url_length_and_retries_ssl_error(self):
        import urllib.parse
        import requests as _req

        long_jp = ("あいうえお\nかきくけこ" * 40)
        self.req.get.side_effect = [
            _req.exceptions.SSLError("EOF occurred in violation of protocol"),
            R(200, {"results": []}),  # title lookup retry succeeds (empty)
            R(200, {"results": []}),  # CQL fallback
        ]
        with patch("src.importer.time.sleep"):
            res = self.client.get_page_by_title("SP", long_jp, cql_fallback=True)
        self.assertIsNone(res)
        # 2回目(title)は改行が除去されていること、3回目(cql)はURLエンコード長が抑制されていること
        title_sent = self.req.get.call_args_list[1].kwargs["params"]["title"]
        self.assertNotIn("\n", title_sent)
        cql_sent = self.req.get.call_args_list[2].kwargs["params"]["cql"]
        self.assertLessEqual(len(urllib.parse.quote(cql_sent, safe="")), 750)

        # 恒久的な SSLError でも例外で落ちずに None を返すこと
        self.req.get.side_effect = _req.exceptions.SSLError("bad ssl")
        with patch("src.importer.time.sleep"):
            self.assertIsNone(self.client.get_page_by_title("SP", "Title"))
            self.assertIsNone(self.client.get_database_by_title("SP", "DB"))

    def test_get_page_by_id(self):
        self.req.get.return_value = R(200, {"id": "9"})
        self.assertEqual(self.client.get_page_by_id("9"), {"id": "9"})
        args, kwargs = self.req.get.call_args
        self.assertEqual(args[0], f"{BASE}/rest/api/content/9")
        self.assertEqual(kwargs["params"], {"expand": "version,ancestors"})
        self.req.get.return_value = R(404)
        self.assertIsNone(self.client.get_page_by_id("9"))

    def test_get_space_id(self):
        self.req.get.return_value = R(200, {"id": 12345})
        self.assertEqual(self.client.get_space_id("SP"), "12345")
        self.assertEqual(self.req.get.call_args.args[0], f"{BASE}/rest/api/space/SP")
        self.req.get.return_value = R(200, {})
        self.assertIsNone(self.client.get_space_id("SP"))
        self.req.get.return_value = R(404)
        self.assertIsNone(self.client.get_space_id("SP"))

    def test_get_page_attachments(self):
        self.req.get.return_value = R(200, {"results": [{"title": "a.png"}]})
        self.assertEqual(self.client.get_page_attachments("5"), [{"title": "a.png"}])
        self.assertEqual(self.req.get.call_args.args[0], f"{BASE}/rest/api/content/5/child/attachment")
        self.req.get.return_value = R(403)
        self.assertEqual(self.client.get_page_attachments("5"), [])
        self.req.get.side_effect = RuntimeError("boom")
        self.assertEqual(self.client.get_page_attachments("5"), [])

    def test_get_page_attachments_follows_pagination(self):
        self.req.get.side_effect = [
            R(200, {
                "results": [{"title": "a.png"}],
                "_links": {"next": "/rest/api/content/5/child/attachment?start=1&limit=100"},
            }),
            R(200, {
                "results": [{"title": "b.png"}],
                "_links": {},
            }),
        ]
        atts = self.client.get_page_attachments("5")
        self.assertEqual(atts, [{"title": "a.png"}, {"title": "b.png"}])
        self.assertEqual(self.req.get.call_count, 2)
        self.assertEqual(
            self.req.get.call_args_list[1].args[0],
            f"{BASE}/rest/api/content/5/child/attachment?start=1&limit=100",
        )

    def test_get_database_by_id_v2_then_v1_fallback(self):
        self.req.get.return_value = R(200, {"id": "d1", "v": 2})
        self.assertEqual(self.client.get_database_by_id("d1"), {"id": "d1", "v": 2})
        self.assertEqual(self.req.get.call_count, 1)
        self.assertEqual(self.req.get.call_args.args[0], f"{BASE}/api/v2/databases/d1")

        self.req.get.reset_mock()
        self.req.get.side_effect = [R(404), R(200, {"id": "d1", "v": 1})]
        self.assertEqual(self.client.get_database_by_id("d1"), {"id": "d1", "v": 1})
        self.assertEqual(self.req.get.call_args.args[0], f"{BASE}/rest/api/content/d1")

        self.req.get.side_effect = [R(404), R(404)]
        self.assertIsNone(self.client.get_database_by_id("d1"))
        self.req.get.side_effect = RuntimeError("network")
        self.assertIsNone(self.client.get_database_by_id("d1"))

    def test_get_database_by_title_escapes_cql_and_matches_exactly(self):
        self.req.get.return_value = R(200, {"results": [{"id": "x", "title": 'A"B\\C'}]})
        found = self.client.get_database_by_title("TEST", 'A"B\\C')
        self.assertEqual(found, {"id": "x", "title": 'A"B\\C'})
        cql = self.req.get.call_args.kwargs["params"]["cql"]
        self.assertEqual(cql, 'type = database AND space = "TEST" AND title ~ "A\\"B\\\\C"')

    def test_get_database_by_title_matches_truncated_title_only(self):
        long_title = "D" * 300
        truncated = long_title[:252] + "..."
        self.req.get.return_value = R(200, {"results": [{"id": "t", "title": truncated}]})
        self.assertEqual(self.client.get_database_by_title("SP", long_title), {"id": "t", "title": truncated})
        self.req.get.return_value = R(200, {"results": [{"id": "z", "title": "other"}]})
        self.assertIsNone(self.client.get_database_by_title("SP", long_title))


class TestPageMutations(ClientTestCase):
    def test_move_page_position(self):
        self.req.put.return_value = R(200)
        self.assertTrue(self.client.move_page_position("10", "after", "20"))
        self.assertEqual(self.req.put.call_args.args[0], f"{BASE}/rest/api/content/10/move/after/20")
        self.req.put.return_value = R(400)
        self.assertFalse(self.client.move_page_position("10", "after", "20"))
        self.req.put.side_effect = RuntimeError("x")
        self.assertFalse(self.client.move_page_position("10", "after", "20"))

    def test_create_comment(self):
        self.req.post.return_value = R(200, {"id": "c1"})
        self.assertEqual(self.client.create_comment("7", "<p>hi</p>"), {"id": "c1"})
        payload = self.req.post.call_args.kwargs["json"]
        self.assertEqual(payload["type"], "comment")
        self.assertEqual(payload["container"], {"id": "7", "type": "page"})
        self.assertEqual(payload["body"]["storage"], {"value": "<p>hi</p>", "representation": "storage"})
        self.req.post.return_value = R(400, text="bad")
        self.assertEqual(self.client.create_comment("7", "<p>hi</p>"), {})

    def test_delete_page_and_database_status_codes(self):
        for status, expected in ((200, True), (204, True), (404, False), (500, False)):
            with self.subTest(status=status):
                self.req.delete.return_value = R(status)
                self.assertEqual(self.client.delete_page("1"), expected)
                self.assertEqual(self.client.delete_database("2"), expected)
        called_urls = [c.args[0] for c in self.req.delete.call_args_list]
        self.assertIn(f"{BASE}/api/v2/pages/1", called_urls)
        self.assertEqual(called_urls[-1], f"{BASE}/api/v2/databases/2")

    def test_add_labels_sanitizes_names(self):
        self.req.post.return_value = R(200)
        self.client.add_labels("5", ["Hello World!", "Q&A", "v1.2", "tag_1-x"])
        self.assertEqual(self.req.post.call_args.args[0], f"{BASE}/rest/api/content/5/label")
        names = [p["name"] for p in self.req.post.call_args.kwargs["json"]]
        self.assertEqual(names, ["hello-world", "qa", "v12", "tag_1-x"])
        self.assertTrue(all(p["prefix"] == "global" for p in self.req.post.call_args.kwargs["json"]))

    def test_add_labels_noop_and_never_raises(self):
        self.client.add_labels("5", [])
        self.req.post.assert_not_called()
        self.req.post.return_value = R(500)
        self.client.add_labels("5", ["a"])
        self.req.post.side_effect = RuntimeError("net")
        self.client.add_labels("5", ["a"])


class TestUploadAttachment(ClientTestCase):
    URL = f"{BASE}/rest/api/content/12/child/attachment"

    def test_new_attachment_posts_with_headers_and_file_tuple(self):
        self.req.get.return_value = R(200, {"results": []})
        self.req.post.return_value = R(200, {"results": [{"id": "att1"}]})
        out = self.client.upload_attachment("12", "photo.jpg", b"BYTES", "image/jpeg")
        self.assertEqual(out, {"results": [{"id": "att1"}]})
        self.assertEqual(self.req.get.call_args.kwargs["params"], {"filename": "photo.jpg"})
        args, kwargs = self.req.post.call_args
        self.assertEqual(args[0], self.URL)
        self.assertEqual(kwargs["headers"], {"X-Atlassian-Token": "nocheck"})
        self.assertEqual(kwargs["files"], {"file": ("photo.jpg", b"BYTES", "image/jpeg")})

    def test_mime_type_is_detected_when_missing_or_octet_stream(self):
        self.req.get.return_value = R(200, {"results": []})
        self.req.post.return_value = R(200, {})
        for given in (None, "application/octet-stream"):
            with self.subTest(given=given):
                self.client.upload_attachment("12", "doc.pdf", b"x", given)
                self.assertEqual(self.req.post.call_args.kwargs["files"]["file"][2], "application/pdf")

    def test_existing_attachment_is_updated_via_data_endpoint(self):
        self.req.get.return_value = R(200, {"results": [{"id": "att9"}]})
        self.req.post.return_value = R(200, {"id": "att9", "updated": True})
        out = self.client.upload_attachment("12", "a.png", b"x", "image/png")
        self.assertEqual(out, {"id": "att9", "updated": True})
        self.assertEqual(self.req.post.call_count, 1)
        self.assertEqual(self.req.post.call_args.args[0], f"{self.URL}/att9/data")

    def test_failed_update_falls_back_to_create(self):
        self.req.get.return_value = R(200, {"results": [{"id": "att9"}]})
        self.req.post.side_effect = [R(500), R(200, {"created": True})]
        out = self.client.upload_attachment("12", "a.png", b"x", "image/png")
        self.assertEqual(out, {"created": True})
        self.assertEqual(self.req.post.call_args_list[0].args[0], f"{self.URL}/att9/data")
        self.assertEqual(self.req.post.call_args_list[1].args[0], self.URL)

    def test_lookup_exception_does_not_block_create(self):
        self.req.get.side_effect = RuntimeError("lookup failed")
        self.req.post.return_value = R(201, {"created": True})
        self.assertEqual(self.client.upload_attachment("12", "a.png", b"x", "image/png"), {"created": True})

    def test_create_failure_returns_none(self):
        self.req.get.return_value = R(200, {"results": []})
        self.req.post.return_value = R(413, text="too large")
        self.assertIsNone(self.client.upload_attachment("12", "a.png", b"x", "image/png"))

    def test_mark_page_attachments_empty_skips_lookup_gets(self):
        self.client.mark_page_attachments_empty("12")
        self.req.post.return_value = R(200, {"results": [{"id": "att-new"}]})
        out1 = self.client.upload_attachment("12", "a.png", b"1", "image/png")
        out2 = self.client.upload_attachment("12", "b.png", b"2", "image/png")
        self.assertEqual(out1, {"results": [{"id": "att-new"}]})
        self.assertEqual(out2, {"results": [{"id": "att-new"}]})
        self.req.get.assert_not_called()
        self.assertEqual(self.req.post.call_count, 2)

    def test_prefetch_page_attachments_map_uses_single_get_for_multiple_uploads(self):
        self.req.get.return_value = R(200, {"results": [{"id": "att-1", "title": "a.png"}]})
        self.req.post.return_value = R(200, {"results": [{"id": "att-2"}]})
        att_map = self.client.prefetch_page_attachments_map("12")
        self.assertEqual(att_map, {"a.png": "att-1"})
        self.client.upload_attachment("12", "a.png", b"1", "image/png")
        self.client.upload_attachment("12", "b.png", b"2", "image/png")
        # 事前取得の1回のみ GET が呼ばれること
        self.assertEqual(self.req.get.call_count, 1)
        self.assertEqual(self.req.post.call_args_list[0].args[0], f"{self.URL}/att-1/data")
        self.assertEqual(self.req.post.call_args_list[1].args[0], self.URL)
        self.client.clear_page_attachments_cache("12")

    def test_cached_empty_attachment_falls_back_to_data_update_on_400(self):
        self.client.mark_page_attachments_empty("12")
        self.req.post.side_effect = [
            R(400, text="duplicate attachment"),
            R(200, {"id": "att-dup", "updated": True}),
        ]
        self.req.get.return_value = R(200, {"results": [{"id": "att-dup", "title": "a.png"}]})
        out = self.client.upload_attachment("12", "a.png", b"x", "image/png")
        self.assertEqual(out, {"id": "att-dup", "updated": True})
        self.assertEqual(self.req.get.call_count, 1)
        self.assertEqual(self.req.post.call_args_list[1].args[0], f"{self.URL}/att-dup/data")
        self.assertEqual(self.client._page_attachments_cache["12"].get("a.png"), "att-dup")

    def test_upload_attachment_retries_on_503_for_create_and_update(self):
        self.req.get.return_value = R(200, {"results": []})
        self.req.post.side_effect = [R(503, text="unavailable"), R(503, text="unavailable"), R(200, {"results": [{"id": "att-503"}]})]
        out = self.client.upload_attachment("12", "a.png", b"BYTES", "image/png")
        self.assertEqual(out, {"results": [{"id": "att-503"}]})
        self.assertEqual(self.req.post.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)

        self.req.post.reset_mock()
        self.sleep.reset_mock()
        self.req.get.return_value = R(200, {"results": [{"id": "att-upd"}]})
        self.req.post.side_effect = [R(503, text="unavailable"), R(200, {"id": "att-upd", "updated": True})]
        out_upd = self.client.upload_attachment("12", "b.png", b"BYTES", "image/png")
        self.assertEqual(out_upd, {"id": "att-upd", "updated": True})
        self.assertEqual(self.req.post.call_count, 2)
        self.assertEqual(self.req.post.call_args_list[-1].args[0], f"{self.URL}/att-upd/data")
        self.assertEqual(self.sleep.call_count, 1)

    def test_http_reuses_thread_local_session_when_real_requests_used(self):
        import requests as real_requests
        from src.importer import ConfluenceClient

        c = ConfluenceClient("https://example.atlassian.net", "u", "t")
        with patch("src.importer.requests", real_requests):
            s1 = c._http()
            s2 = c._http()
            self.assertIsInstance(s1, real_requests.Session)
            self.assertIs(s1, s2)


class TestSetPageEmoji(ClientTestCase):
    def _props(self):
        return ["emoji-title-published", "emoji-title-draft"]

    def test_noop_for_empty_or_non_emoji(self):
        for value in ("", "abc", "not-an-emoji"):
            with self.subTest(value=value):
                self.client.set_page_emoji("5", value)
        self.req.get.assert_not_called()
        self.req.put.assert_not_called()
        self.req.post.assert_not_called()

    def test_existing_property_is_updated_with_incremented_version(self):
        self.req.get.return_value = R(200, {"version": {"number": 4}})
        self.req.put.return_value = R(200)
        self.client.set_page_emoji("5", "🚀")
        self.assertEqual(self.req.put.call_count, 2)
        for call, key in zip(self.req.put.call_args_list, self._props()):
            self.assertEqual(call.args[0], f"{BASE}/rest/api/content/5/property/{key}")
            self.assertEqual(call.kwargs["json"], {"key": key, "value": "1f680", "version": {"number": 5}})
        self.req.post.assert_not_called()

    def test_missing_property_is_created(self):
        self.req.get.return_value = R(404)
        self.req.post.return_value = R(200)
        self.client.set_page_emoji("5", "🚀")
        self.assertEqual(self.req.post.call_count, 2)
        for call, key in zip(self.req.post.call_args_list, self._props()):
            self.assertEqual(call.args[0], f"{BASE}/rest/api/content/5/property")
            self.assertEqual(call.kwargs["json"], {"key": key, "value": "1f680"})
        self.req.put.assert_not_called()

    def test_codepoint_encoding_drops_variation_selector_and_keeps_zwj(self):
        self.req.get.return_value = R(404)
        self.req.post.return_value = R(200)
        self.client.set_page_emoji("5", "❤️")
        self.assertEqual(self.req.post.call_args.kwargs["json"]["value"], "2764")
        self.client.set_page_emoji("5", "👨\u200d💻")
        self.assertEqual(self.req.post.call_args.kwargs["json"]["value"], "1f468-200d-1f4bb")

    def test_rate_limit_is_retried(self):
        self.req.get.return_value = R(200, {"version": {"number": 1}})
        self.req.put.side_effect = [R(429), R(200), R(200)]
        self.client.set_page_emoji("5", "🚀")
        self.assertEqual(self.req.put.call_count, 3)
        self.assertTrue(self.sleep.called)

    def test_other_http_errors_are_not_retried(self):
        self.req.get.return_value = R(200, {"version": {"number": 1}})
        self.req.put.return_value = R(500)
        self.client.set_page_emoji("5", "🚀")
        self.assertEqual(self.req.put.call_count, 2)  # プロパティごとに 1 回のみ

    def test_transient_503_is_retried(self):
        self.req.get.return_value = R(200, {"version": {"number": 1}})
        self.req.put.side_effect = [R(503), R(200), R(503), R(200)]
        self.client.set_page_emoji("5", "🚀")
        self.assertEqual(self.req.put.call_count, 4)
        self.assertEqual(self.sleep.call_count, 2)


class TestDatabaseCreateAndFieldOptions(ClientTestCase):
    def test_create_database_payload(self):
        self.req.post.return_value = R(200, {"id": "db1"})
        out = self.client.create_database("sp-1", "My DB", "parent-9", "csv-body")
        self.assertEqual(out, {"id": "db1"})
        args, kwargs = self.req.post.call_args
        self.assertEqual(args[0], f"{BASE}/api/v2/databases")
        self.assertEqual(
            kwargs["json"],
            {"spaceId": "sp-1", "title": "My DB", "body": {"representation": "csv", "value": "csv-body"}, "parentId": "parent-9"},
        )

    def test_create_database_without_parent_and_with_long_title(self):
        self.req.post.return_value = R(201, {"id": "db1"})
        self.client.create_database("sp-1", "T" * 300, None, "csv")
        payload = self.req.post.call_args.kwargs["json"]
        self.assertNotIn("parentId", payload)
        self.assertEqual(len(payload["title"]), 59)
        self.assertTrue(payload["title"].endswith("..."))

        # ちょうど60文字のタイトルも HTTP 400 回避のため59文字へ切り詰めること
        self.client.create_database("sp-1", "A" * 60, None, "csv")
        payload_60 = self.req.post.call_args.kwargs["json"]
        self.assertEqual(len(payload_60["title"]), 59)
        self.assertTrue(payload_60["title"].endswith("..."))

        # 59文字のタイトルはそのまま維持されること
        self.client.create_database("sp-1", "B" * 59, None, "csv")
        payload_59 = self.req.post.call_args.kwargs["json"]
        self.assertEqual(payload_59["title"], "B" * 59)

    def test_create_database_raises_with_status_on_failure(self):
        self.req.post.return_value = R(400, text="invalid csv")
        with self.assertRaises(RuntimeError) as ctx:
            self.client.create_database("sp-1", "My DB", None, "csv")
        self.assertIn("400", str(ctx.exception))
        self.assertIn("invalid csv", str(ctx.exception))

    def test_create_database_logs_diagnostics_on_500_empty_body(self):
        csv_body = "<fields>\nfield_name,type,configuration\n名前,text,\n</fields>\n<views>\nview_name,layout,filters,sorts,hidden_fields\n</views>\n<data>\n名前\nA\n</data>"
        resp = R(500, text="")
        resp.headers = {"atl-traceid": "trace-xyz"}
        self.req.post.return_value = resp
        with self.assertLogs("src.importer", level="ERROR") as cm:
            with self.assertRaises(RuntimeError):
                self.client.create_database("sp-1", "Err DB", "p-1", csv_body)
        log_out = "\n".join(cm.output)
        self.assertIn("[DB-CREATE-ERROR]", log_out)
        self.assertIn("trace_id='trace-xyz'", log_out)
        self.assertIn("data_lines=1", log_out)
        self.assertIn("名前,text,", log_out)

    def test_create_database_retries_on_500_and_succeeds(self):
        self.req.post.side_effect = [
            R(500, text="temporary internal error"),
            R(500, text="temporary internal error"),
            R(201, {"id": "db-retry-ok"}),
        ]
        out = self.client.create_database("sp-1", "Retry DB", "p-1", "csv-body")
        self.assertEqual(out, {"id": "db-retry-ok"})
        self.assertEqual(self.req.post.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)

    def test_update_field_options_noop_when_nothing_to_set(self):
        self.assertTrue(self.client.update_database_field_options("d1", [], []))
        self.req.get.assert_not_called()
        self.req.put.assert_not_called()

    def test_update_field_options_builds_csv_and_bumps_version(self):
        self.req.get.return_value = R(200, {"version": {"number": 7}})
        self.req.put.return_value = R(200)
        self.assertTrue(self.client.update_database_field_options("d1", ["状態"], ["タグ"]))
        args, kwargs = self.req.put.call_args
        self.assertEqual(args[0], f"{BASE}/api/v2/databases/d1")
        payload = kwargs["json"]
        self.assertEqual(payload["id"], "d1")
        self.assertEqual(payload["version"], {"number": 8})
        csv_body = payload["body"]["value"]
        self.assertEqual(payload["body"]["representation"], "csv")
        self.assertIn("edit_field,状態,allow_multiple_values,false", csv_body)
        self.assertIn("edit_field,タグ,allow_multiple_values,true", csv_body)
        self.assertIn("operation_type,entry_index,状態,タグ", csv_body)

    def test_update_field_options_failure_paths(self):
        self.req.get.return_value = R(404)
        self.assertFalse(self.client.update_database_field_options("d1", ["a"], []))
        self.req.put.assert_not_called()
        self.req.get.return_value = R(200, {"version": {"number": 1}})
        self.req.put.return_value = R(500, text="err")
        self.assertFalse(self.client.update_database_field_options("d1", ["a"], []))


class TestDatabaseEntries(ClientTestCase):
    def test_single_page_returns_when_expected_count_reached(self):
        self.req.get.return_value = R(200, {"results": [{"id": "e1"}, {"id": "e2"}]})
        out = self.client.get_database_entries("d1", expected_count=2, timeout_sec=2)
        self.assertEqual([e["id"] for e in out], ["e1", "e2"])
        args, kwargs = self.req.get.call_args
        self.assertEqual(args[0], f"{BASE}/api/v2/databases/d1/entries")
        self.assertEqual(kwargs["params"], {"limit": 100})

    def test_pagination_follows_relative_and_absolute_next_links(self):
        self.req.get.side_effect = [
            R(200, {"results": [{"id": "e1"}], "_links": {"next": "/api/v2/databases/d1/entries?cursor=abc"}}),
            R(200, {"results": [{"id": "e2"}], "_links": {"next": "https://other.example/api/next?c=2"}}),
            R(200, {"results": [{"id": "e3"}]}),
        ]
        out = self.client.get_database_entries("d1", expected_count=3, timeout_sec=2)
        self.assertEqual([e["id"] for e in out], ["e1", "e2", "e3"])
        urls = [c.args[0] for c in self.req.get.call_args_list]
        self.assertEqual(
            urls,
            [
                f"{BASE}/api/v2/databases/d1/entries",
                f"{BASE}/api/v2/databases/d1/entries?cursor=abc",
                "https://other.example/api/next?c=2",
            ],
        )
        # 2 ページ目以降は params を付けない（next リンクに含まれるため）
        self.assertNotIn("params", self.req.get.call_args_list[1].kwargs)

    def test_polls_until_index_is_ready(self):
        self.req.get.side_effect = [R(200, {"results": []}), R(200, {"results": [{"id": "e1"}]})]
        out = self.client.get_database_entries("d1", expected_count=1, timeout_sec=2)
        self.assertEqual([e["id"] for e in out], ["e1"])
        self.assertEqual(self.req.get.call_count, 2)
        self.sleep.assert_called_with(2)

    def test_zero_timeout_returns_empty_without_requests(self):
        self.assertEqual(self.client.get_database_entries("d1", timeout_sec=0), [])
        self.req.get.assert_not_called()

    def test_http_error_stops_pagination_and_swallows_exceptions(self):
        self.req.get.return_value = R(500)
        self.assertEqual(self.client.get_database_entries("d1", timeout_sec=0), [])
        self.req.get.side_effect = RuntimeError("net")
        self.assertEqual(self.client.get_database_entries("d1", timeout_sec=0), [])


class TestDatabaseViews(ClientTestCase):
    VIEWS = f"{BASE}/api/v2/databases/d1/views"

    def test_get_database_views_success(self):
        self.req.get.return_value = R(200, {"results": [{"id": "v1", "name": "All"}]})
        self.assertEqual(self.client.get_database_views("d1"), [{"id": "v1", "name": "All"}])
        self.assertEqual(self.req.get.call_args.args[0], self.VIEWS)
        self.assertEqual(self.req.get.call_count, 1)

    def test_empty_results_are_retried_then_returned(self):
        self.req.get.return_value = R(200, {"results": []})
        self.assertEqual(self.client.get_database_views("d1"), [])
        self.assertEqual(self.req.get.call_count, 3)

    def test_404_is_retried_with_delay_until_available(self):
        self.req.get.side_effect = [R(404), R(404), R(200, {"results": [{"id": "v1"}]})]
        self.assertEqual(self.client.get_database_views("d1", delay=0.5), [{"id": "v1"}])
        self.assertEqual(self.sleep.call_count, 2)
        self.sleep.assert_called_with(0.5)

    def test_404_uses_extended_exponential_backoff_for_slow_db_provisioning(self):
        self.req.get.side_effect = [R(404), R(404), R(404), R(404), R(404), R(200, {"results": [{"id": "v1"}]})]
        self.assertEqual(self.client.get_database_views("d1", delay=2.0), [{"id": "v1"}])
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [2.0, 2.0, 4.0, 8.0, 16.0])

    def test_429_and_503_are_retried_with_delay_until_available(self):
        self.req.get.side_effect = [R(429), R(503), R(200, {"results": [{"id": "v1"}]})]
        self.assertEqual(self.client.get_database_views("d1", delay=0.5), [{"id": "v1"}])
        self.assertEqual(self.sleep.call_count, 2)
        self.sleep.assert_called_with(0.5)

    def test_429_retries_beyond_3_attempts_with_backoff_and_retry_after(self):
        r1 = R(429)
        r1.headers = {"Retry-After": "3"}
        self.req.get.side_effect = [
            r1,
            R(429),
            R(429),
            R(200, {"results": [{"id": "v1"}]}),
        ]
        self.assertEqual(self.client.get_database_views("d1", delay=0.5), [{"id": "v1"}])
        self.assertEqual(self.req.get.call_count, 4)
        self.assertEqual(self.sleep.call_count, 3)
        self.assertEqual(self.sleep.call_args_list[0].args[0], 3.0)

    def test_413_does_not_retry_and_verifier_warns_instead_of_fail(self):
        from src.extractor import PageNode
        from src.verifier import MigrationVerifier

        self.req.get.return_value = R(413)
        self.assertEqual(self.client.get_database_views("d1", delay=0.5), [])
        self.assertEqual(self.req.get.call_count, 1)
        self.assertEqual(self.sleep.call_count, 0)
        self.assertEqual(self.client._last_views_error_status.get("d1"), 413)

        db_node = PageNode(id="db-1", title="BigDB", node_type="database", properties={"title_column": "名前", "schema": {"名前": {"type": "title"}}}, children=[])
        with (
            patch.object(self.client, "get_database_entries", return_value=[]),
            patch.object(self.client, "get_database_fields", return_value=[{"name": "名前", "type": "text"}]),
            patch("src.verifier.requests.get", return_value=R(200, {"id": "d1", "title": "BigDB"})),
        ):
            res = MigrationVerifier(self.client).verify_database_node(db_node, "d1")
        self.assertEqual(res["status"], "WARN")
        self.assertEqual(res["issues"], [])
        self.assertTrue(any("HTTP 413" in w for w in res["warnings"]))

    def test_get_page_by_id_retries_429_and_503(self):
        self.req.get.side_effect = [R(429), R(503), R(200, {"id": "99", "title": "Page"})]
        res = self.client.get_page_by_id("99")
        self.assertEqual(res, {"id": "99", "title": "Page"})
        self.assertEqual(self.req.get.call_count, 3)

    def test_get_page_by_id_falls_back_to_v2_on_401(self):
        self.req.get.side_effect = [
            R(401),
            R(
                200,
                {
                    "id": "99",
                    "title": "Page",
                    "parentId": "10",
                    "spaceId": "s1",
                    "version": {"number": 2},
                    "body": {"storage": {"value": "<p>ok</p>"}},
                },
            ),
        ]
        res = self.client.get_page_by_id("99", expand="body.storage,version")
        self.assertEqual(res["id"], "99")
        self.assertEqual(res["title"], "Page")
        self.assertEqual(res["body"]["storage"]["value"], "<p>ok</p>")
        self.assertEqual(res["ancestors"], [{"id": "10"}])
        self.assertEqual(res["space"]["id"], "s1")
        self.assertIn("/api/v2/pages/99", self.req.get.call_args_list[1].args[0])

    def test_get_page_attachments_falls_back_to_v2_on_401(self):
        self.req.get.side_effect = [
            R(401),
            R(200, {"results": [{"id": "a1", "title": "img.png"}], "_links": {"next": "/wiki/api/v2/pages/5/attachments?cursor=c2"}}),
            R(200, {"results": [{"id": "a2", "title": "doc.pdf"}], "_links": {}}),
        ]
        res = self.client.get_page_attachments("5")
        self.assertEqual([a["id"] for a in res], ["a1", "a2"])
        self.assertIn("/api/v2/pages/5/attachments", self.req.get.call_args_list[1].args[0])
        self.assertEqual(self.req.get.call_args_list[2].args[0], "https://example.atlassian.net/wiki/api/v2/pages/5/attachments?cursor=c2")

    def test_get_page_property_falls_back_to_v2_on_401(self):
        self.req.get.side_effect = [
            R(401),
            R(
                200,
                {
                    "results": [
                        {"id": "p1", "key": "cover-picture-id-published", "value": {"id": "att-1"}},
                    ]
                },
            ),
        ]
        res = self.client.get_page_property("99", "cover-picture-id-published")
        self.assertEqual(res, {"id": "p1", "key": "cover-picture-id-published", "value": {"id": "att-1"}})
        self.assertIn("/api/v2/pages/99/properties", self.req.get.call_args_list[1].args[0])
        self.assertEqual(self.req.get.call_args_list[1].kwargs["params"], {"key": "cover-picture-id-published"})

    def test_v2_fallback_state_is_cached_across_content_reads(self):
        self.req.get.side_effect = [
            R(401),
            R(200, {"id": "99", "title": "Page", "version": {"number": 1}, "body": {"storage": {"value": "<p>ok</p>"}}}),
            R(200, {"id": "100", "title": "Page2", "version": {"number": 1}, "body": {"storage": {"value": "<p>2</p>"}}}),
            R(200, {"results": [{"id": "a1"}], "_links": {}}),
            R(200, {"results": [{"id": "p1", "key": "cover-picture-id-published", "value": {"id": "a1"}}]}),
        ]
        self.client.get_page_by_id("99", expand="body.storage")
        self.assertTrue(self.client._prefer_v2_content_read)
        p2 = self.client.get_page_by_id("100", expand="body.storage")
        atts = self.client.get_page_attachments("100")
        prop = self.client.get_page_property("100", "cover-picture-id-published")
        self.assertEqual(p2["id"], "100")
        self.assertEqual([a["id"] for a in atts], ["a1"])
        self.assertEqual(prop["value"]["id"], "a1")
        # 初回の /rest/api/content/99 以降はすべて /api/v2/ のみ呼ばれること
        self.assertEqual(self.req.get.call_count, 5)
        for call in self.req.get.call_args_list[1:]:
            self.assertIn("/api/v2/", call.args[0])

    def test_get_database_entries_pagination_preserves_scoped_gateway_prefix(self):
        from src.importer import ConfluenceClient

        scoped_client = ConfluenceClient(
            "https://api.atlassian.com/ex/confluence/cloud-123/wiki",
            "u",
            "t",
        )
        page1 = [{"id": f"e{i}"} for i in range(100)]
        page2 = [{"id": f"e{i}"} for i in range(100, 150)]
        self.req.get.side_effect = [
            R(200, {"results": page1, "_links": {"next": "/wiki/api/v2/databases/d1/entries?cursor=c2"}}),
            R(200, {"results": page2, "_links": {}}),
        ]
        entries = scoped_client.get_database_entries("d1", expected_count=150, timeout_sec=5)
        self.assertEqual(len(entries), 150)
        self.assertEqual(
            self.req.get.call_args_list[1].args[0],
            "https://api.atlassian.com/ex/confluence/cloud-123/wiki/api/v2/databases/d1/entries?cursor=c2",
        )

    def test_set_page_emoji_falls_back_to_v2_and_caches(self):
        self.req.get.side_effect = [
            R(401),  # v1 GET emoji-title-published -> 401
            R(200, {"results": []}),  # v2 GET emoji-title-published
            R(200, {"results": [{"id": "p-draft", "key": "emoji-title-draft", "version": {"number": 1}}]}),  # v2 GET draft (直接v2)
        ]
        self.req.post.return_value = R(201, {"id": "p-pub"})
        self.req.put.return_value = R(200, {"id": "p-draft"})

        self.client.set_page_emoji("99", "🚀")

        self.assertTrue(self.client._prefer_v2_content_read)
        self.req.post.assert_called_once()
        self.assertIn("/api/v2/pages/99/properties", self.req.post.call_args.args[0])
        self.req.put.assert_called_once()
        self.assertIn("/api/v2/pages/99/properties/p-draft", self.req.put.call_args.args[0])

    def test_hybrid_db_put_auth_uses_non_scoped_credentials_for_put_database(self):
        from src.importer import ConfluenceClient

        hybrid = ConfluenceClient(
            "https://api.atlassian.com/ex/confluence/cloud-1/wiki",
            "svc-user",
            "scoped-tok",
            web_url="https://example.atlassian.net",
            db_put_base_url="https://example.atlassian.net",
            db_put_auth=("human-user", "classic-tok"),
        )
        self.req.post.return_value = R(201, {"id": "db-1"})
        hybrid.create_database("sp-1", "DB", "p-1", "<data>\na\n</data>")
        self.assertEqual(self.req.post.call_args.kwargs["auth"], ("svc-user", "scoped-tok"))
        self.assertIn("api.atlassian.com/ex/confluence/cloud-1/wiki/api/v2/databases", self.req.post.call_args.args[0])

        self.req.get.return_value = R(200, {"version": {"number": 1}})
        self.req.put.return_value = R(200, {"id": "db-1"})
        ok = hybrid.update_database_field_options("db-1", ["状態"], [])
        self.assertTrue(ok)
        self.assertEqual(self.req.get.call_args.kwargs["auth"], ("human-user", "classic-tok"))
        self.assertEqual(self.req.put.call_args.kwargs["auth"], ("human-user", "classic-tok"))
        self.assertEqual(self.req.put.call_args.args[0], "https://example.atlassian.net/wiki/api/v2/databases/db-1")

    def test_database_put_401_is_cached_and_skips_subsequent_puts(self):
        self.req.get.return_value = R(200, {"version": {"number": 1}})
        self.req.put.return_value = R(401, text="Unauthorized")

        self.assertFalse(self.client.update_database_field_options("d1", ["状態"], []))
        self.assertTrue(self.client._database_put_unsupported)
        self.assertEqual(self.req.put.call_count, 1)

        # 2回目以降の update_database_field_options と create_database_view は HTTP を叩かず即スキップされる
        self.assertFalse(self.client.update_database_field_options("d2", ["状態"], []))
        self.assertIsNone(self.client.create_database_view("d2", "Board", layout="board"))
        self.assertEqual(self.req.put.call_count, 1)
        self.assertEqual(self.req.get.call_count, 1)

    def test_api_url_and_web_url_separation(self):
        from src.importer import ConfluenceImporter

        imp = ConfluenceImporter(
            url="https://example.atlassian.net",
            username="u",
            token="t",
            space_key="S",
            api_url="https://api.atlassian.com/ex/confluence/cloud-123/wiki",
        )
        self.assertEqual(imp.client.base_url, "https://api.atlassian.com/ex/confluence/cloud-123/wiki")
        self.assertEqual(imp.client.web_url, "https://example.atlassian.net/wiki")
        self.assertEqual(imp.converter.confluence_base_url, "https://example.atlassian.net/wiki")
        self.assertEqual(imp._web_base_url(), "https://example.atlassian.net/wiki")

    def test_exceptions_exhaust_retries_and_return_empty(self):
        self.req.get.side_effect = RuntimeError("net")
        self.assertEqual(self.client.get_database_views("d1"), [])
        self.assertEqual(self.req.get.call_count, 3)

    def test_create_view_returns_existing_without_calling_api(self):
        existing = {"id": "v9", "name": "Board"}
        with patch.object(self.client, "get_database_views", return_value=[existing]):
            self.assertEqual(self.client.create_database_view("d1", "Board", "board"), existing)
        self.req.get.assert_not_called()
        self.req.put.assert_not_called()

    def test_create_view_builds_metadata_with_filters_and_sorts(self):
        self.req.get.return_value = R(200, {"version": {"number": 3}})
        self.req.put.return_value = R(200)
        new_view = {"id": "v2", "name": "進行中"}
        with patch.object(self.client, "get_database_views", side_effect=[[], [new_view]]):
            out = self.client.create_database_view(
                "d1",
                "進行中",
                layout="board",
                filters=[{"field": "状態", "operator": "!=", "value": "完了"}],
                sorts=[{"field": "期日", "direction": "desc"}],
            )
        self.assertEqual(out, new_view)
        args, kwargs = self.req.put.call_args
        self.assertEqual(args[0], f"{BASE}/api/v2/databases/d1")
        self.assertEqual(kwargs["json"]["version"], {"number": 4})
        csv_body = kwargs["json"]["body"]["value"]
        self.assertIn("add_view,進行中,board", csv_body)
        self.assertIn("add_filter,進行中,状態,\"['状態' != '完了']\"", csv_body)
        self.assertIn("add_sort,進行中,期日,\"['期日' desc]\"", csv_body)
        self.assertTrue(csv_body.startswith("<metadata>"))
        self.assertIn("<data>", csv_body)

    def test_create_view_combines_multiple_filters_in_single_add_filter(self):
        self.req.get.return_value = R(200, {"version": {"number": 5}})
        self.req.put.return_value = R(200)
        new_view = {"id": "v4", "name": "複合フィルタ"}
        with patch.object(self.client, "get_database_views", side_effect=[[], [new_view]]):
            out = self.client.create_database_view(
                "d1",
                "複合フィルタ",
                layout="table",
                filters=[
                    {"field": "状態", "operator": "=", "value": "進行中"},
                    {"field": "優先度", "operator": "!=", "value": "低"},
                    {"field": "タグ", "operator": "contains", "value": "重要"},
                    {"field": "数値", "operator": ">=", "value": "10"},
                ],
            )
        self.assertEqual(out, new_view)
        csv_body = self.req.put.call_args.kwargs["json"]["body"]["value"]
        self.assertIn(
            'add_filter,複合フィルタ,状態,"[\'状態\' = \'進行中\'],[\'優先度\' != \'低\'],[\'タグ\' contains \'重要\'],[\'数値\' >= \'10\']"',
            csv_body,
        )

    def test_create_view_includes_hidden_fields_when_specified(self):
        self.req.get.return_value = R(200, {"version": {"number": 5}})
        self.req.put.return_value = R(200)
        new_view = {"id": "v5", "name": "非表示付き"}
        with patch.object(self.client, "get_database_views", side_effect=[[], [new_view]]):
            out = self.client.create_database_view(
                "d1",
                "非表示付き",
                layout="table",
                hidden_fields=["列A", "列B"],
            )
        self.assertEqual(out, new_view)
        csv_body = self.req.put.call_args.kwargs["json"]["body"]["value"]
        self.assertIn('add_view,非表示付き,table,,"列A,列B"', csv_body)

    def test_create_view_failure_paths(self):
        with patch.object(self.client, "get_database_views", return_value=[]):
            self.req.get.return_value = R(404)
            self.assertIsNone(self.client.create_database_view("d1", "V"))
            self.req.put.assert_not_called()

            self.req.get.return_value = R(200, {"version": {"number": 1}})
            self.req.put.return_value = R(400, text="bad")
            self.assertIsNone(self.client.create_database_view("d1", "V"))

        # PUT 成功でも作成後の一覧に見つからなければ None (デフォルト) / return_pending_on_put_ok=True なら pending dict
        self.req.put.return_value = R(200)
        with patch.object(self.client, "get_database_views", side_effect=[[], []]):
            self.assertIsNone(self.client.create_database_view("d1", "V"))
        with patch.object(self.client, "get_database_views", side_effect=[[], []]):
            pending = self.client.create_database_view("d1", "V", return_pending_on_put_ok=True)
            self.assertEqual(pending, {"id": None, "name": "V", "_pending_async_index": True})

    def test_batch_view_context_caches_db_version_and_recovers_on_409(self):
        self.req.get.side_effect = [
            R(200, {"version": {"number": 5}}),   # V1 用 GET
            R(200, {"version": {"number": 10}}),  # V3 が 409 になった後の再取得 GET
        ]
        self.req.put.side_effect = [
            R(200, {"version": {"number": 6}}),   # V1 PUT 成功 -> version 6 キャッシュ
            R(200, {"version": {"number": 7}}),   # V2 PUT 成功 (GET スキップ) -> version 7 キャッシュ
            R(409, text="conflict"),              # V3 PUT 409 -> 再取得後にリトライ
            R(200, {"version": {"number": 11}}),  # V3 PUT リトライ成功
        ]
        with self.client.batch_view_context("d1", []):
            v1 = self.client.create_database_view("d1", "V1", return_pending_on_put_ok=True)
            v2 = self.client.create_database_view("d1", "V2", return_pending_on_put_ok=True)
            v3 = self.client.create_database_view("d1", "V3", return_pending_on_put_ok=True)

        self.assertEqual(v1["name"], "V1")
        self.assertEqual(v2["name"], "V2")
        self.assertEqual(v3["name"], "V3")
        # V2 では GET がスキップされ、V3 の 409 復旧分と合わせて GET は計 2 回のみ
        self.assertEqual(self.req.get.call_count, 2)
        self.assertEqual(self.req.put.call_count, 4)
        self.assertEqual(self.req.put.call_args_list[1].kwargs["json"]["version"]["number"], 7)
        self.assertEqual(self.req.put.call_args_list[3].kwargs["json"]["version"]["number"], 11)

    def test_setup_grouped_views_reuses_existing_without_put(self):
        existing = [{"id": "v1", "name": "状態: A"}, {"id": "v2", "name": "状態: B"}]
        with patch.object(self.client, "get_database_views", return_value=existing):
            out = self.client.setup_grouped_database_views("d1", "状態", ["A", "B"])
        self.assertEqual(out, [{"label": "A", "saved_view_id": "v1"}, {"label": "B", "saved_view_id": "v2"}])
        self.req.get.assert_not_called()
        self.req.put.assert_not_called()

    def test_setup_grouped_views_creates_only_missing_ones(self):
        self.req.get.return_value = R(200, {"version": {"number": 2}})
        self.req.put.return_value = R(200)
        before = [{"id": "v1", "name": "状態: A"}]
        after = before + [{"id": "v2", "name": "状態: B"}, {"id": "v3", "name": "状態: C"}]
        with patch.object(self.client, "get_database_views", side_effect=[before, after]):
            out = self.client.setup_grouped_database_views("d1", "状態", ["A", "B", "C"])
        self.assertEqual(
            out,
            [
                {"label": "A", "saved_view_id": "v1"},
                {"label": "B", "saved_view_id": "v2"},
                {"label": "C", "saved_view_id": "v3"},
            ],
        )
        kwargs = self.req.put.call_args.kwargs
        self.assertEqual(kwargs["json"]["version"], {"number": 3})
        csv_body = kwargs["json"]["body"]["value"]
        self.assertNotIn("状態: A", csv_body)
        for val in ("B", "C"):
            self.assertIn(f"add_view,状態: {val},table", csv_body)
            self.assertIn(f"add_filter,状態: {val},状態,\"['状態' = '{val}']\"", csv_body)

    def test_setup_grouped_views_uses_contains_operator_when_specified(self):
        self.req.get.return_value = R(200, {"version": {"number": 4}})
        self.req.put.return_value = R(200)
        after = [{"id": "v1", "name": "タグ: A"}, {"id": "v2", "name": "タグ: B"}]
        with patch.object(self.client, "get_database_views", side_effect=[[], after]):
            out = self.client.setup_grouped_database_views("d1", "タグ", ["A", "B"], operator="contains")
        self.assertEqual(
            out,
            [{"label": "A", "saved_view_id": "v1"}, {"label": "B", "saved_view_id": "v2"}],
        )
        csv_body = self.req.put.call_args.kwargs["json"]["body"]["value"]
        for val in ("A", "B"):
            self.assertIn(f"add_view,タグ: {val},table", csv_body)
            self.assertIn(f"add_filter,タグ: {val},タグ,\"['タグ' contains '{val}']\"", csv_body)

    def test_setup_grouped_views_degrades_to_existing_on_api_failure(self):
        existing = [{"id": "v1", "name": "状態: A"}]
        with patch.object(self.client, "get_database_views", return_value=existing):
            self.req.get.return_value = R(404)
            out = self.client.setup_grouped_database_views("d1", "状態", ["A", "B"])
            self.assertEqual(out, [{"label": "A", "saved_view_id": "v1"}])

            self.req.get.return_value = R(200, {"version": {"number": 1}})
            self.req.put.return_value = R(500)
            out = self.client.setup_grouped_database_views("d1", "状態", ["A", "B"])
            self.assertEqual(out, [{"label": "A", "saved_view_id": "v1"}])


class TestDatabaseRowLimitSchemaOnlyAndCsvAttachment(unittest.TestCase):
    def test_split_database_csv_for_row_limit(self):
        from src.importer import _split_database_csv_for_row_limit

        header = "<fields>\nf,text,\n</fields>\n<views>\nv,table,\"\",\"\",\"\"\n</views>\n<data>\n名前,詳細リンク\n"
        rows_600 = "".join(f"r{i},https://example/p#{i}\n" for i in range(600))
        csv_600 = header + rows_600 + "</data>\n"
        s_only, plain, cnt = _split_database_csv_for_row_limit(csv_600, max_rows=600)
        self.assertEqual(cnt, 600)
        self.assertEqual(plain, "")
        self.assertEqual(s_only, csv_600)

        rows_601 = "".join(f"r{i},https://example/p#{i}\n" for i in range(601))
        csv_601 = header + rows_601 + "</data>\n"
        head_csv, rem_csv, cnt2 = _split_database_csv_for_row_limit(csv_601, max_rows=600)
        self.assertEqual(cnt2, 601)
        head_data = head_csv.split("<data>\n", 1)[1].split("</data>", 1)[0].splitlines()
        self.assertEqual(len(head_data), 601)  # ヘッダ1行 + 先頭600行
        self.assertTrue(rem_csv.startswith("名前,詳細リンク\nr600,https://example/p#600\n"))
        self.assertEqual(len(rem_csv.splitlines()), 2)  # ヘッダ1行 + 残り1行

    def test_importer_creates_schema_only_db_and_attaches_csv_when_over_limit(self):
        import os
        import tempfile
        from src.extractor import PageNode
        from src.importer import ConfluenceImporter, MAX_CONFLUENCE_DB_CREATE_ROWS

        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_space_id.return_value = "sp-1"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None
        mock_client.create_page.return_value = {"id": "agg-1", "_links": {"webui": "/spaces/S/pages/agg-1"}}
        mock_client.create_database.return_value = {"id": "db-1", "title": "Tasks", "_links": {"webui": "/spaces/S/database/db-1"}}
        mock_client.upload_attachment.return_value = {"id": "att-1"}
        mock_client.get_database_entries.return_value = []
        mock_client.get_page_by_id.return_value = {
            "id": "parent-99",
            "title": "Parent Page",
            "version": {"number": 2},
            "body": {"storage": {"value": "<p>existing</p>"}},
            "space": {"key": "S"},
        }

        rows = [
            PageNode(
                id=f"row-{i}",
                title=f"Task {i}",
                node_type="database_row",
                properties={"名前": {"type": "title", "value": f"Task {i}"}},
                blocks=[{"id": f"b-{i}", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": f"detail {i}"}]}}],
            )
            for i in range(MAX_CONFLUENCE_DB_CREATE_ROWS + 1)
        ]
        db_node = PageNode(
            id="db-root",
            title="Tasks",
            node_type="database",
            properties={"title_column": "名前", "schema": {"名前": {"type": "title"}}},
            children=rows,
        )

        orig_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                os.chdir(tmpdir)
                imp = ConfluenceImporter("https://example.atlassian.net", "u", "t", "S", individual_db_child_threshold=0)
                imp.client = mock_client
                imp._import_node_recursive(db_node, parent_id="parent-99", overwrite=False)
                imp._flush_pending_db_csv_notices()
                self.assertTrue(os.path.exists(os.path.join(tmpdir, "reports", "Tasks_webui_import_remaining_1rows.csv")))
            finally:
                os.chdir(orig_cwd)

        # create_database は先頭 600 件入り（ヘッダ1行 + 600行 = 601行）で呼ばれること
        mock_client.create_database.assert_called_once()
        sent_csv = mock_client.create_database.call_args.kwargs["csv_body"]
        data_section = sent_csv.split("<data>\n", 1)[1].split("</data>", 1)[0].splitlines()
        self.assertEqual(len(data_section), MAX_CONFLUENCE_DB_CREATE_ROWS + 1)

        # 親ページへ残り1行の純粋CSV（分割子ページリンク付き）が添付されること
        mock_client.upload_attachment.assert_called_once()
        att_args = mock_client.upload_attachment.call_args
        self.assertEqual(att_args.args[0], "parent-99")
        self.assertTrue(att_args.args[1].endswith("_webui_import_remaining_1rows.csv"))
        self.assertEqual(att_args.kwargs["mime_type"], "text/csv")
        attached_csv = att_args.args[2].decode("utf-8")
        attached_lines = attached_csv.splitlines()
        self.assertEqual(len(attached_lines), 2)  # ヘッダ1行 + 残り1行
        self.assertIn("https://example.atlassian.net/wiki/spaces/S/pages/agg-1#", attached_csv)

        # 親ページの本文先頭にダウンロードリンク付きパネルが追記されること
        mock_client.update_page.assert_called_once()
        upd_kwargs = mock_client.update_page.call_args.kwargs
        self.assertEqual(upd_kwargs["page_id"], "parent-99")
        self.assertIn('<ri:attachment ri:filename="Tasks_webui_import_remaining_1rows.csv" />', upd_kwargs["body"])
        self.assertTrue(upd_kwargs["body"].endswith("<p>existing</p>"))


class TestDnsRecoveryWait(ClientTestCase):
    def test_is_dns_resolution_error_detection(self):
        import socket
        import requests as req_lib
        from src.importer import is_dns_resolution_error

        self.assertTrue(is_dns_resolution_error(socket.gaierror(11001, "getaddrinfo failed")))
        self.assertTrue(
            is_dns_resolution_error(
                req_lib.exceptions.ConnectionError(
                    "HTTPSConnectionPool(host='example.atlassian.net', port=443): "
                    "Max retries exceeded (Caused by NameResolutionError: [Errno 11001] getaddrinfo failed)"
                )
            )
        )
        self.assertTrue(is_dns_resolution_error(req_lib.exceptions.ConnectionError("Temporary failure in name resolution")))
        self.assertFalse(is_dns_resolution_error(req_lib.exceptions.SSLError("bad ssl")))
        self.assertFalse(is_dns_resolution_error(req_lib.exceptions.ReadTimeout("read timed out")))
        self.assertFalse(is_dns_resolution_error(req_lib.exceptions.ConnectionError("Connection refused")))

    def test_create_page_and_create_database_wait_until_dns_recovers_beyond_normal_retries(self):
        import requests as req_lib

        dns_err = req_lib.exceptions.ConnectionError("Caused by NameResolutionError: [Errno 11001] getaddrinfo failed")
        # 6回連続で DNS 失敗 (通常のリトライ上限4回を超える) 後、7回目で回復して成功すること
        self.req.post.side_effect = [dns_err] * 6 + [R(200, {"id": "p-ok"})]
        out = self.client.create_page("SP", "Hello", "<p>body</p>", parent_id="parent-1")
        self.assertEqual(out, {"id": "p-ok"})
        self.assertEqual(self.req.post.call_count, 7)
        self.assertEqual(self.sleep.call_count, 6)

        # create_database も通常リトライ無しのメソッドだが DNS 回復待ち後に成功すること
        self.req.post.reset_mock()
        self.sleep.reset_mock()
        self.req.post.side_effect = [dns_err] * 5 + [R(201, {"id": "db-ok"})]
        out_db = self.client.create_database("sp-1", "DB", None, "<fields></fields>")
        self.assertEqual(out_db, {"id": "db-ok"})
        self.assertEqual(self.req.post.call_count, 6)
        self.assertEqual(self.sleep.call_count, 5)

    def test_request_db_v2_with_retry_waits_for_dns_recovery(self):
        import requests as req_lib
        from src.importer import _request_db_v2_with_retry

        dns_err = req_lib.exceptions.ConnectionError("[Errno 11001] getaddrinfo failed")
        self.req.get.side_effect = [dns_err] * 5 + [R(200, {"version": {"number": 1}})]
        res = _request_db_v2_with_retry("GET", f"{BASE}/api/v2/databases/d1", auth=("u", "t"), max_retries=2)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.req.get.call_count, 6)

    def test_dns_wait_aborts_cleanly_when_cancelled(self):
        import requests as req_lib
        from src.cancellation import CancellationManager, MigrationCancelledException

        cm = CancellationManager()
        self.client._cancel_manager = cm
        dns_err = req_lib.exceptions.ConnectionError("[Errno 11001] getaddrinfo failed")

        def _cancel_after_first_sleep(*_args, **_kwargs):
            cm._cancel_requested = True

        self.req.post.side_effect = dns_err
        self.sleep.side_effect = _cancel_after_first_sleep
        with self.assertRaises(MigrationCancelledException):
            self.client.create_page("SP", "Title", "<p>b</p>")

    def test_importer_resolve_space_id_retries_and_caches(self):
        import requests as req_lib
        from src.cancellation import CancellationManager, MigrationCancelledException
        from src.importer import ConfluenceImporter

        imp = ConfluenceImporter("https://example.atlassian.net", "u", "t", "SP")
        # 一時失敗 (None / ReadTimeout / 503等) を 5 回繰り返しても回復待ちを継続し、成功後はキャッシュされること
        imp.client.get_space_id = MagicMock(
            side_effect=[
                None,
                req_lib.exceptions.ReadTimeout("timeout"),
                None,
                req_lib.exceptions.ConnectionError("reset"),
                None,
                "space-42",
            ]
        )
        self.assertEqual(imp._resolve_space_id_with_recovery(), "space-42")
        self.assertEqual(imp.client.get_space_id.call_count, 6)
        self.assertEqual(self.sleep.call_count, 5)
        # 2回目はキャッシュから即返却
        self.assertEqual(imp._resolve_space_id_with_recovery(), "space-42")
        self.assertEqual(imp.client.get_space_id.call_count, 6)

        # cancel_manager による中断が可能であること
        cm = CancellationManager()
        imp2 = ConfluenceImporter("https://example.atlassian.net", "u", "t", "SP", cancel_manager=cm)
        imp2.client.get_space_id = MagicMock(return_value=None)

        def _cancel_on_sleep(*_args, **_kwargs):
            cm._cancel_requested = True

        self.sleep.side_effect = _cancel_on_sleep
        with self.assertRaises(MigrationCancelledException):
            imp2._resolve_space_id_with_recovery()


class TestPass2And429Resilience(ClientTestCase):
    def test_update_page_429_honors_retry_after_and_skips_redundant_version_get(self):
        r_429 = R(429, text="rate limited")
        r_429.headers = {"Retry-After": "12"}
        r_ok = R(200, {"id": "p-1", "version": {"number": 2}})
        self.req.put.side_effect = [r_429, r_429, r_ok]

        out = self.client.update_page("p-1", "SP", "Title", "<p>hi</p>", current_version=1)
        self.assertEqual(out["id"], "p-1")
        self.assertEqual(self.req.put.call_count, 3)
        self.req.get.assert_not_called()
        self.assertEqual(self.sleep.call_count, 2)
        self.assertGreaterEqual(self.sleep.call_args_list[0].args[0], 12.0)

    def test_get_page_by_id_v2_retries_on_429(self):
        self.client._prefer_v2_content_read = True
        r_429 = R(429, text="rate limited")
        r_429.headers = {"Retry-After": "3"}
        r_ok = R(200, {"id": "p-v2", "title": "V2", "version": {"number": 4}, "parentId": "p-root"})
        self.req.get.side_effect = [r_429, r_ok]

        out = self.client.get_page_by_id("p-v2", expand="version")
        self.assertIsNotNone(out)
        self.assertEqual(out["version"]["number"], 4)
        self.assertEqual(self.req.get.call_count, 2)
        self.assertGreaterEqual(self.sleep.call_args_list[0].args[0], 3.0)

    def test_pass2_skips_unchanged_empty_or_simple_page_api_calls_after_pass1(self):
        import hashlib
        from src.extractor import PageNode
        from src.importer import ConfluenceImporter

        imp = ConfluenceImporter("https://example.atlassian.net", "u", "t", "SP")
        imp.client = MagicMock()

        # Pass 1 で書き込んだ本文と同じページは Pass 2 で GET/PUT/emoji を行わないこと
        n_same = PageNode(
            id="n-same",
            title="Emptyish",
            node_type="page",
            icon="📄",
            blocks=[{"id": "b1", "type": "paragraph", "paragraph": {"rich_text": []}}],
        )
        p1_body = imp.converter.generate_page_content(n_same)
        p1_body_cmp = p1_body if p1_body.strip() else "<p>（本文なし）</p>"
        imp._pass1_body_hashes[n_same.id] = hashlib.sha1(p1_body_cmp.encode("utf-8")).hexdigest()
        imp._pass1_emoji_ok.add(n_same.id)
        imp.migration_map[n_same.id] = {"confluence_id": "c-same", "title": "Emptyish", "node_type": "page"}

        imp._resolve_and_update_single_node(n_same)
        imp.client.get_page_by_id.assert_not_called()
        imp.client.update_page.assert_not_called()
        imp.client.set_page_emoji.assert_not_called()

        # 本文が変わったページ（例: Pass 2で別ページへの相互リンクが解決された等）は更新すること
        n_changed = PageNode(
            id="n-changed",
            title="WithLink",
            node_type="page",
            icon="📄",
            blocks=[{"id": "b2", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "hello", "text": {"content": "hello"}}]}}],
        )
        imp._pass1_body_hashes[n_changed.id] = "outdated_sha1"
        imp._pass1_emoji_ok.add(n_changed.id)
        imp.migration_map[n_changed.id] = {"confluence_id": "c-chg", "title": "WithLink", "node_type": "page"}
        imp.client.get_page_by_id.return_value = {"id": "c-chg", "version": {"number": 2}}

        imp._resolve_and_update_single_node(n_changed)
        imp.client.get_page_by_id.assert_called_once()
        imp.client.update_page.assert_called_once()
        imp.client.set_page_emoji.assert_not_called()

    def test_update_page_falls_back_to_v2_on_410_and_caches(self):
        r_410 = R(
            410,
            text='{"statusCode":410,"message":"GoneException: This deprecated endpoint has been removed."}',
        )
        r_ok1 = R(200, {"id": "p-410", "title": "Detail List", "version": {"number": 2}})
        r_ok2 = R(200, {"id": "p-410", "title": "Detail List", "version": {"number": 3}})
        self.req.put.side_effect = [r_410, r_ok1, r_ok2]

        out1 = self.client.update_page(
            "p-410", "SP", "Detail List", "<p>v2 body</p>", current_version=1, parent_id="db-1"
        )
        self.assertEqual(out1["version"]["number"], 2)
        self.assertTrue(self.client._prefer_v2_page_update)
        self.assertIn("/rest/api/content/p-410", self.req.put.call_args_list[0].args[0])
        self.assertIn("/api/v2/pages/p-410", self.req.put.call_args_list[1].args[0])
        sent_v2 = self.req.put.call_args_list[1].kwargs["json"]
        self.assertEqual(sent_v2["status"], "current")
        self.assertEqual(sent_v2["body"], {"representation": "storage", "value": "<p>v2 body</p>"})
        self.assertEqual(sent_v2["version"], {"number": 2})
        self.assertEqual(sent_v2["parentId"], "db-1")

        out2 = self.client.update_page("p-410", "SP", "Detail List", "<p>v3 body</p>", current_version=2)
        self.assertEqual(out2["version"]["number"], 3)
        self.assertEqual(self.req.put.call_count, 3)
        self.assertIn("/api/v2/pages/p-410", self.req.put.call_args_list[2].args[0])
        self.assertNotIn("parentId", self.req.put.call_args_list[2].kwargs["json"])

    def test_update_page_v2_drops_invalid_parent_id_and_retries(self):
        self.client._prefer_v2_page_update = True
        r_400 = R(400, text='{"message":"Invalid parentId for page"}')
        r_ok = R(200, {"id": "p-agg", "version": {"number": 5}})
        self.req.put.side_effect = [r_400, r_ok]

        out = self.client.update_page(
            "p-agg", "SP", "Agg", "<p>body</p>", current_version=4, parent_id="db-999"
        )
        self.assertEqual(out["id"], "p-agg")
        self.assertEqual(self.req.put.call_count, 2)
        self.assertEqual(self.req.put.call_args_list[0].kwargs["json"].get("parentId"), "db-999")
        self.assertNotIn("parentId", self.req.put.call_args_list[1].kwargs["json"])

    def test_update_page_v2_refreshes_version_on_409(self):
        self.client._prefer_v2_page_update = True
        self.req.put.side_effect = [
            R(409, text="Version conflict"),
            R(200, {"id": "p-c", "version": {"number": 7}}),
        ]
        self.req.get.return_value = R(200, {"id": "p-c", "version": {"number": 6}})

        out = self.client.update_page("p-c", "SP", "Conflict", "<p>x</p>", current_version=4)
        self.assertEqual(out["version"]["number"], 7)
        self.assertEqual(self.req.put.call_args_list[1].kwargs["json"]["version"], {"number": 7})

    def test_get_page_by_id_falls_back_to_v2_on_410_and_caches(self):
        self.req.get.side_effect = [
            R(410, text='{"statusCode":410,"message":"This deprecated endpoint has been removed."}'),
            R(200, {"id": "p-10", "title": "Ten", "version": {"number": 2}, "body": {"storage": {"value": "<p>ok</p>"}}}),
        ]
        out = self.client.get_page_by_id("p-10", expand="body.storage,version")
        self.assertIsNotNone(out)
        self.assertEqual(out["version"]["number"], 2)
        self.assertTrue(self.client._prefer_v2_content_read)
        self.assertIn("/rest/api/content/p-10", self.req.get.call_args_list[0].args[0])
        self.assertIn("/api/v2/pages/p-10", self.req.get.call_args_list[1].args[0])

    def test_get_space_id_falls_back_to_v2_on_410_and_caches_flag(self):
        self.req.get.side_effect = [
            R(410, text='{"statusCode":410,"message":"This deprecated endpoint has been removed."}'),
            R(200, {"results": [{"id": 777, "key": "SP"}]}),
            R(200, {"results": [{"id": 888, "key": "SP2"}]}),
        ]
        self.assertEqual(self.client.get_space_id("SP"), "777")
        self.assertTrue(self.client._prefer_v2_space_read)
        self.assertIn("/rest/api/space/SP", self.req.get.call_args_list[0].args[0])
        self.assertIn("/api/v2/spaces", self.req.get.call_args_list[1].args[0])
        self.assertEqual(self.req.get.call_args_list[1].kwargs["params"], {"keys": "SP"})

        # 2回目は直接 v2 のみ呼ばれること
        self.assertEqual(self.client.get_space_id("SP2"), "888")
        self.assertEqual(self.req.get.call_count, 3)
        self.assertIn("/api/v2/spaces", self.req.get.call_args_list[2].args[0])

    def test_get_page_by_title_falls_back_to_v2_on_410_and_caches(self):
        self.req.get.side_effect = [
            R(410, text="gone"),  # v1 /rest/api/content
            R(200, {"id": 555}),  # get_space_id v1 -> 200 (cached for v2 helpers)
            R(200, {"results": [{"id": "p-found", "title": "Target", "version": {"number": 3}, "parentId": "p-parent"}]}),
            R(200, {"results": [{"id": "p-found-2", "title": "Target2", "version": {"number": 1}}]}),
        ]
        p1 = self.client.get_page_by_title("SP", "Target")
        self.assertEqual(p1["id"], "p-found")
        self.assertEqual(p1["ancestors"], [{"id": "p-parent"}])
        self.assertEqual(p1["version"], {"number": 3})
        self.assertTrue(self.client._prefer_v2_content_read)
        self.assertIn("/api/v2/pages", self.req.get.call_args_list[2].args[0])
        self.assertEqual(
            self.req.get.call_args_list[2].kwargs["params"],
            {"space-id": "555", "title": "Target", "status": "current", "limit": 10},
        )

        # 2回目は space_id キャッシュと _prefer_v2_content_read により /api/v2/pages 1回のみ
        p2 = self.client.get_page_by_title("SP", "Target2")
        self.assertEqual(p2["id"], "p-found-2")
        self.assertEqual(self.req.get.call_count, 4)

    def test_create_page_falls_back_to_v2_on_410_and_caches(self):
        self.req.get.return_value = R(200, {"id": 321})  # space_id
        self.req.post.side_effect = [
            R(410, text='{"statusCode":410,"message":"This deprecated endpoint has been removed."}'),
            R(201, {"id": "new-1", "title": "Page1", "_links": {"webui": "/spaces/SP/pages/new-1"}}),
            R(201, {"id": "new-2", "title": "Page2", "_links": {"webui": "/spaces/SP/pages/new-2"}}),
        ]
        out1 = self.client.create_page("SP", "Page1", "<p>hello</p>", parent_id="root-1")
        self.assertEqual(out1["id"], "new-1")
        self.assertTrue(self.client._prefer_v2_page_create)
        self.assertIn("/rest/api/content", self.req.post.call_args_list[0].args[0])
        self.assertIn("/api/v2/pages", self.req.post.call_args_list[1].args[0])
        sent = self.req.post.call_args_list[1].kwargs["json"]
        self.assertEqual(sent["spaceId"], "321")
        self.assertEqual(sent["status"], "current")
        self.assertEqual(sent["parentId"], "root-1")
        self.assertEqual(sent["body"], {"representation": "storage", "value": "<p>hello</p>"})

        out2 = self.client.create_page("SP", "Page2", "<p>world</p>")
        self.assertEqual(out2["id"], "new-2")
        self.assertEqual(self.req.post.call_count, 3)
        self.assertIn("/api/v2/pages", self.req.post.call_args_list[2].args[0])
        self.assertNotIn("parentId", self.req.post.call_args_list[2].kwargs["json"])

    def test_create_comment_falls_back_to_v2_on_410_and_caches(self):
        self.req.post.side_effect = [
            R(410, text="gone"),
            R(201, {"id": "fc-1"}),
            R(201, {"id": "fc-2"}),
        ]
        out1 = self.client.create_comment("42", "<p>c1</p>")
        self.assertEqual(out1, {"id": "fc-1"})
        self.assertTrue(self.client._prefer_v2_comment_create)
        self.assertIn("/api/v2/footer-comments", self.req.post.call_args_list[1].args[0])
        self.assertEqual(
            self.req.post.call_args_list[1].kwargs["json"],
            {"pageId": "42", "body": {"representation": "storage", "value": "<p>c1</p>"}},
        )
        out2 = self.client.create_comment("42", "<p>c2</p>")
        self.assertEqual(out2, {"id": "fc-2"})
        self.assertEqual(self.req.post.call_count, 3)
        self.assertIn("/api/v2/footer-comments", self.req.post.call_args_list[2].args[0])

    def test_get_direct_child_pages_falls_back_to_v2_on_410_and_filters_type(self):
        self.req.get.side_effect = [
            R(410, text="gone"),
            R(
                200,
                {
                    "results": [
                        {"id": "cp-1", "type": "page"},
                        {"id": "db-1", "type": "database"},
                        {"id": "cp-2", "type": "page"},
                    ],
                    "_links": {},
                },
            ),
        ]
        ids = self.client.get_direct_child_pages("parent-1")
        self.assertEqual(ids, ["cp-1", "cp-2"])
        self.assertTrue(self.client._prefer_v2_content_read)
        self.assertIn("/rest/api/content/parent-1/child/page", self.req.get.call_args_list[0].args[0])
        self.assertIn("/api/v2/pages/parent-1/direct-children", self.req.get.call_args_list[1].args[0])

    def test_update_page_fails_fast_on_xhtml_missing_attribute_and_logs_bad_ri_tags(self):
        import os
        self.client._prefer_v2_page_update = True
        self.req.put.return_value = R(
            500,
            text="com.atlassian.confluence.content.render.xhtml.MissingAttributeException: Missing required attribute: {http://atlassian.com/resource/identifier}value",
        )
        bad_body = (
            '<p><ac:image><ri:url ri:value="" /></ac:image>'
            '<ac:link><ri:attachment ri:filename="  " /></ac:link>'
            '<ac:structured-macro ac:name="iframe"><ac:parameter ac:name="src">https://x.test/a</ac:parameter></ac:structured-macro>'
            "<ac:image><ri:url ri:value='relative/path' /></ac:image></p>"
        )
        with self.assertRaises(RuntimeError) as ctx:
            self.client.update_page("p-bad", "SP", "BadXML", bad_body, current_version=1)
        self.assertEqual(self.req.put.call_count, 1)
        msg = str(ctx.exception)
        self.assertIn("malformed_ri_tags=", msg)
        self.assertIn('<ri:url ri:value="" />', msg)
        self.assertIn('<ri:attachment ri:filename="  " />', msg)
        self.assertIn("relative/path", msg)
        self.assertIn('ac:name="src">https://x.test/a</ac:parameter>', msg)
        self.assertIn("xhtml_dump=", msg)
        dump_path = msg.split("xhtml_dump=", 1)[1].strip()
        try:
            self.assertTrue(os.path.isfile(dump_path))
            with open(dump_path, "r", encoding="utf-8") as df:
                self.assertEqual(df.read(), bad_body)
        finally:
            if os.path.isfile(dump_path):
                os.remove(dump_path)

    def test_iframe_embed_macro_skips_empty_or_non_http_url(self):
        from src.converter import NotionToConfluenceConverter

        conv = NotionToConfluenceConverter()
        self.assertEqual(conv._render_iframe_embed_macro("   ", label=""), "")
        out_lbl = conv._render_iframe_embed_macro("   ", label="EmbedLabel")
        self.assertNotIn("iframe", out_lbl)
        self.assertNotIn("ri:url", out_lbl)
        self.assertIn("EmbedLabel", out_lbl)
        out_rel = conv._render_iframe_embed_macro("/relative/path", label="Rel")
        self.assertNotIn("iframe", out_rel)
        self.assertNotIn("ri:url", out_rel)
        out_ok = conv._render_iframe_embed_macro("https://example.com/embed/1")
        self.assertIn('<ri:url ri:value="https://example.com/embed/1" />', out_ok)
        out_unsafe = conv._render_iframe_embed_macro(
            "https://example.com/embed?a=1|2&b={3}\\4`5^6 7%208"
        )
        self.assertIn(
            '<ri:url ri:value="https://example.com/embed?a=1%7C2&amp;b=%7B3%7D%5C4%605%5E6%207%208" />',
            out_unsafe,
        )

    def test_upload_attachment_lookup_falls_back_to_v2_on_410_and_updates_existing(self):
        self.req.get.side_effect = [
            R(410, text="gone"),
            R(200, {"results": [{"id": "att-77", "title": "doc.png"}], "_links": {}}),
        ]
        self.req.post.return_value = R(200, {"results": [{"id": "att-77", "title": "doc.png"}]})

        res = self.client.upload_attachment("p-1", "doc.png", b"imgbytes", "image/png")
        self.assertIsNotNone(res)
        self.assertTrue(self.client._prefer_v2_content_read)
        self.assertIn("/api/v2/pages/p-1/attachments", self.req.get.call_args_list[1].args[0])
        # 既存添付 ID (att-77) に対する更新エンドポイントが使われること
        self.assertIn("/child/attachment/att-77/data", self.req.post.call_args.args[0])

    def test_existing_audio_attachment_uses_put_endpoint_to_avoid_415(self):
        self.req.get.return_value = R(200, {"results": [{"id": "att-wav", "title": "voice.wav"}]})
        self.req.put.return_value = R(200, {"results": [{"id": "att-wav", "title": "voice.wav"}]})

        out = self.client.upload_attachment("p-1", "voice.wav", b"RIFFDATA", "audio/wav")
        self.assertEqual(out, {"results": [{"id": "att-wav", "title": "voice.wav"}]})
        self.req.post.assert_not_called()
        self.req.put.assert_called_once()
        self.assertEqual(self.req.put.call_args.args[0], f"{BASE}/rest/api/content/p-1/child/attachment")
        self.assertEqual(self.req.put.call_args.kwargs["files"]["file"][2], "audio/wav")

    def test_existing_attachment_415_on_data_endpoint_falls_back_to_put(self):
        self.req.get.return_value = R(200, {"results": [{"id": "att-99", "title": "clip.bin"}]})
        self.req.post.return_value = R(415, text="")
        self.req.put.return_value = R(200, {"results": [{"id": "att-99", "title": "clip.bin"}]})

        out = self.client.upload_attachment("p-1", "clip.bin", b"DATA", "application/custom")
        self.assertEqual(out, {"results": [{"id": "att-99", "title": "clip.bin"}]})
        self.assertEqual(self.req.post.call_count, 1)
        self.assertIn("/child/attachment/att-99/data", self.req.post.call_args.args[0])
        self.req.put.assert_called_once()
        self.assertEqual(self.req.put.call_args.args[0], f"{BASE}/rest/api/content/p-1/child/attachment")

    def test_post_400_without_cache_falls_back_to_lookup_and_put_for_audio(self):
        self.req.get.side_effect = [
            R(200, {"results": []}),
            R(200, {"results": [{"id": "att-dup-wav", "title": "rec.wav"}]}),
        ]
        self.req.post.return_value = R(400, text="Cannot add a new attachment with same file name")
        self.req.put.return_value = R(200, {"results": [{"id": "att-dup-wav", "title": "rec.wav"}]})

        out = self.client.upload_attachment("p-1", "rec.wav", b"RIFFDATA", "audio/wav")
        self.assertEqual(out, {"results": [{"id": "att-dup-wav", "title": "rec.wav"}]})
        self.assertEqual(self.req.get.call_count, 2)
        self.req.put.assert_called_once()
        self.assertEqual(self.req.put.call_args.args[0], f"{BASE}/rest/api/content/p-1/child/attachment")

    def test_v2_attachment_lookup_matches_nfc_nfd_variants(self):
        import unicodedata

        self.client._prefer_v2_content_read = True
        nfd_name = unicodedata.normalize("NFD", "デバッグ音声.wav")
        nfc_name = unicodedata.normalize("NFC", "デバッグ音声.wav")
        self.req.get.return_value = R(200, {"results": [{"id": "att-nfc", "title": nfd_name}], "_links": {}})
        self.req.put.return_value = R(200, {"results": [{"id": "att-nfc", "title": nfc_name}]})

        out = self.client.upload_attachment("p-1", nfc_name, b"RIFFDATA", "audio/wav")
        self.assertIsNotNone(out)
        self.req.post.assert_not_called()
        self.req.put.assert_called_once()

    def test_upload_attachment_retries_on_chunked_encoding_error(self):
        import requests as real_requests

        self.req.get.return_value = R(200, {"results": []})
        self.req.post.side_effect = [
            real_requests.exceptions.ChunkedEncodingError("Response ended prematurely"),
            R(200, {"results": [{"id": "att-chunk", "title": "a.png"}]}),
        ]
        with patch.object(self.client, "_reset_thread_session") as mock_reset:
            out = self.client.upload_attachment("p-1", "a.png", b"IMG", "image/png")
        self.assertEqual(out, {"results": [{"id": "att-chunk", "title": "a.png"}]})
        self.assertEqual(self.req.post.call_count, 2)
        mock_reset.assert_called_once()

    def test_upload_attachment_recovers_when_chunked_error_followed_by_400_duplicate(self):
        import requests as real_requests

        self.req.get.side_effect = [
            R(200, {"results": []}),
            R(200, {"results": [{"id": "att-saved", "title": "clip.wav"}]}),
        ]
        self.req.post.side_effect = [
            real_requests.exceptions.ChunkedEncodingError("Response ended prematurely"),
            R(400, text="Cannot add a new attachment with same file name"),
        ]
        self.req.put.return_value = R(200, {"results": [{"id": "att-saved", "title": "clip.wav"}]})
        with patch.object(self.client, "_reset_thread_session") as mock_reset:
            out = self.client.upload_attachment("p-1", "clip.wav", b"RIFF", "audio/wav")
        self.assertEqual(out, {"results": [{"id": "att-saved", "title": "clip.wav"}]})
        self.assertEqual(self.req.post.call_count, 2)
        self.req.put.assert_called_once()
        mock_reset.assert_called_once()

    def test_get_with_transient_retry_handles_content_decoding_error(self):
        import requests as real_requests

        self.req.get.side_effect = [
            real_requests.exceptions.ContentDecodingError("bad gzip stream"),
            R(200, {"results": []}),
        ]
        with patch.object(self.client, "_reset_thread_session") as mock_reset:
            res = self.client._get_with_transient_retry(f"{BASE}/rest/api/content", params={"limit": 1})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.req.get.call_count, 2)
        mock_reset.assert_called_once()


if __name__ == "__main__":
    unittest.main()

