import unittest
from unittest.mock import MagicMock, patch

from scripts.delete_confluence_subtree import collect_dfs_post_order, delete_confluence_node


class TestDeleteConfluenceSubtree(unittest.TestCase):
    def test_collect_dfs_post_order_and_keep_root(self):
        """深さ優先（帰りがけ順: 葉→子→親）で削除順が構築され、--keep-root でルートが除外されること"""
        responses = {
            "https://example.atlassian.net/wiki/api/v2/pages/root-1": MagicMock(
                status_code=200, json=lambda: {"id": "root-1", "title": "Root"}
            ),
            "https://example.atlassian.net/wiki/api/v2/pages/root-1/direct-children?limit=250": MagicMock(
                ok=True,
                status_code=200,
                json=lambda: {
                    "results": [
                        {"id": "child-p", "type": "page", "title": "ChildPage"},
                        {"id": "child-db", "type": "database", "title": "ChildDB"},
                    ]
                },
            ),
            "https://example.atlassian.net/wiki/api/v2/pages/child-p/direct-children?limit=250": MagicMock(
                ok=True,
                status_code=200,
                json=lambda: {"results": [{"id": "leaf-1", "type": "page", "title": "Leaf1"}]},
            ),
            "https://example.atlassian.net/wiki/api/v2/pages/leaf-1/direct-children?limit=250": MagicMock(
                ok=True, status_code=200, json=lambda: {"results": []}
            ),
            "https://example.atlassian.net/wiki/api/v2/databases/child-db/direct-children?limit=250": MagicMock(
                ok=True,
                status_code=200,
                json=lambda: {"results": [{"id": "db-detail", "type": "page", "title": "Details"}]},
            ),
            "https://example.atlassian.net/wiki/api/v2/pages/db-detail/direct-children?limit=250": MagicMock(
                ok=True, status_code=200, json=lambda: {"results": []}
            ),
        }

        def fake_get(url, auth=None, timeout=None):
            return responses.get(url, MagicMock(ok=False, status_code=404))

        with patch("scripts.delete_confluence_subtree.requests.get", side_effect=fake_get):
            order = collect_dfs_post_order(
                "https://example.atlassian.net/wiki",
                ("u", "t"),
                "root-1",
                keep_root=False,
            )
            self.assertEqual([x["id"] for x in order], ["leaf-1", "child-p", "db-detail", "child-db", "root-1"])

            order_keep = collect_dfs_post_order(
                "https://example.atlassian.net/wiki",
                ("u", "t"),
                "root-1",
                keep_root=True,
            )
            self.assertEqual([x["id"] for x in order_keep], ["leaf-1", "child-p", "db-detail", "child-db"])

    def test_delete_confluence_node_uses_correct_endpoints(self):
        with patch("scripts.delete_confluence_subtree.requests.delete") as mock_del:
            mock_del.return_value = MagicMock(status_code=204)
            self.assertTrue(delete_confluence_node("https://example.atlassian.net/wiki", ("u", "t"), "p-1", "page"))
            self.assertTrue(mock_del.call_args[0][0].endswith("/rest/api/content/p-1"))

            self.assertTrue(delete_confluence_node("https://example.atlassian.net/wiki", ("u", "t"), "d-1", "database"))
            self.assertTrue(mock_del.call_args[0][0].endswith("/api/v2/databases/d-1"))


if __name__ == "__main__":
    unittest.main()
