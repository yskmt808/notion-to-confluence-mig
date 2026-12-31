import unittest
from unittest.mock import patch

from scripts import inspect_page_ri_links


class _FakeResp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class _FakeClient:
    base_url = "https://example.atlassian.net/wiki"
    auth = ("u", "t")

    def __init__(self, cur_ver=5):
        self.cur_ver = cur_ver
        self.calls = []

    def get_page_by_id(self, page_id, expand=""):
        return {
            "id": page_id,
            "title": "Sample",
            "space": {"key": "SP1"},
            "version": {"number": self.cur_ver},
            "body": {"storage": {"value": '<p><ac:link><ri:page ri:space-key="SP2" ri:content-title="タスク管理" /></ac:link></p>'}},
        }

    def _http_request(self, method, url, action="", params=None, auth=None, timeout=30):
        self.calls.append((method, url, params))
        return _FakeResp(
            200,
            {
                "id": "123",
                "title": "Sample",
                "space": {"key": "SP1"},
                "version": {"number": params["version"]},
                "body": {"storage": {"value": '<p><ac:link><ri:page ri:content-title="タスク管理" /></ac:link></p>'}},
            },
        )


class TestInspectPageRiLinks(unittest.TestCase):
    def test_fetch_prev_version_uses_historical_endpoint(self):
        client = _FakeClient(cur_ver=5)
        page, cur_ver = inspect_page_ri_links._fetch_page_for_inspect(client, "123", prev=True)
        self.assertEqual(cur_ver, 5)
        self.assertEqual(page["version"]["number"], 4)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0][2]["status"], "historical")
        self.assertEqual(client.calls[0][2]["version"], 4)

    def test_fetch_invalid_version_raises(self):
        client = _FakeClient(cur_ver=1)
        with self.assertRaises(ValueError):
            inspect_page_ri_links._fetch_page_for_inspect(client, "123", prev=True)
        with self.assertRaises(ValueError):
            inspect_page_ri_links._fetch_page_for_inspect(client, "123", version=2)

    def test_inspect_ri_links_counts_space_key_presence(self):
        client = _FakeClient(cur_ver=5)
        with patch.object(inspect_page_ri_links, "_build_confluence_clients", return_value=(client, None)):
            rc = inspect_page_ri_links.inspect_ri_links("123", target="タスク管理", prev=True)
            self.assertEqual(rc, 0)
            self.assertEqual(client.calls[0][2]["version"], 4)


if __name__ == "__main__":
    unittest.main()
