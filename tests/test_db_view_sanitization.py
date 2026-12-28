import unittest
from unittest.mock import MagicMock

from src.extractor import PageNode
from src.importer import (
    ConfluenceClient,
    ConfluenceImporter,
    _build_db_view_metadata_lines,
    _escape_db_csv_cell,
    _escape_db_expr_token,
)


def _ok_resp(status=200, text="ok"):
    r = MagicMock()
    r.status_code = status
    r.ok = 200 <= status < 300
    r.text = text
    return r


class TestDbViewSanitization(unittest.TestCase):
    def test_csv_and_expr_escaping_and_dedup(self):
        self.assertEqual(_escape_db_csv_cell('Simple'), 'Simple')
        self.assertEqual(_escape_db_csv_cell('A, "B"'), '"A, ""B"""')
        self.assertEqual(_escape_db_expr_token("It's \\ Q"), "It\\'s \\\\ Q")

        lines = _build_db_view_metadata_lines(
            'View, "1"',
            "table",
            filters=[
                {"field": 'It\'s "Q"', "operator": "contains", "value": "a'b"},
                {"field": 'It\'s "Q"', "operator": "contains", "value": "a'b"},
            ],
            sorts=[
                {"field": 'It\'s "Q"', "direction": "desc"},
                {"field": 'It\'s "Q"', "direction": "asc"},
            ],
        )
        self.assertEqual(lines[0], 'add_view,"View, ""1""",table')
        self.assertEqual(
            lines[1],
            'add_filter,"View, ""1""","It\'s ""Q""","[\'It\\\'s ""Q""\' contains \'a\\\'b\']"',
        )
        self.assertEqual(
            lines[2],
            'add_sort,"View, ""1""","It\'s ""Q""","[\'It\\\'s ""Q""\' desc]"',
        )
        self.assertEqual(len(lines), 3)

    def test_extract_filters_drops_empty_select_and_unknown_fields(self):
        vc = {
            "filter": {
                "and": [
                    {"property": "Status", "select": {"is_empty": True}},
                    {"property": "Tags", "multi_select": {"is_not_empty": True}},
                    {"property": "Name", "rich_text": {"is_empty": True}},
                    {"property": "fzEQ", "rich_text": {"contains": "x"}},
                ]
            }
        }
        out = ConfluenceImporter._extract_notion_view_filters(
            vc,
            prop_id_to_name={},
            multi_props=["Tags"],
            select_props={"Status", "Tags"},
            valid_field_names={"Status", "Tags", "Name"},
        )
        self.assertEqual(out, [{"field": "Name", "operator": "=", "value": ""}])

    def test_apply_api_views_config_sanitizes_sorts_and_quotes_and_handles_board_empty_fallback(self):
        imp = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="u",
            token="t",
            space_key="SP",
        )
        mock_client = MagicMock(spec=ConfluenceClient)
        mock_client._database_put_unsupported = False
        mock_client._db_put_base_url = "https://example.atlassian.net/wiki"
        mock_client._db_put_auth = ("u", "t")
        captured_calls = []

        def _fake_create_view(db_id, view_name, layout="table", filters=None, sorts=None, hidden_fields=None, **kw):
            captured_calls.append({
                "kind": "create_view",
                "view_name": view_name,
                "layout": layout,
                "filters": filters,
                "sorts": sorts,
                "hidden_fields": hidden_fields,
            })
            return {"name": view_name, "id": "v-new"}

        put_calls = []

        def _fake_put_meta(db_id, csv_body, timeout=60):
            put_calls.append(csv_body)
            if "add_view,BoardEmpty,board," in csv_body:
                return _ok_resp(400, "group by attribute contains empty option"), None
            return _ok_resp(200, "ok"), None

        mock_client.create_database_view.side_effect = _fake_create_view
        mock_client.put_database_csv_metadata.side_effect = _fake_put_meta
        mock_client.get_database_views.return_value = []
        imp.client = mock_client

        node = PageNode(
            id="db-1",
            title="Big DB",
            node_type="database",
            properties={
                "schema": {
                    "Name": {"type": "title"},
                    "Status": {"type": "select"},
                    'It\'s "Q"': {"type": "rich_text"},
                    "Cat": {"type": "select"},
                },
                "title_column": "Name",
            },
            children=[
                PageNode(
                    id="r1",
                    title="Row 1",
                    node_type="database_row",
                    properties={"Status": {"type": "select", "value": "Todo"}, "Cat": {"type": "select", "value": ""}},
                )
            ],
        )

        views_config = [
            {
                "name": "Table1",
                "type": "table",
                "configuration": {
                    "properties": [
                        {"property_id": "bad1", "visible": False},
                        {"property_name": "Cat", "visible": False},
                    ]
                },
                "filter": {
                    "and": [
                        {"property": "Status", "select": {"is_empty": True}},
                        {"property": "Name", "rich_text": {"contains": "a'b"}},
                    ]
                },
                "sorts": [
                    {"property": "fzEQ", "direction": "ascending"},
                    {"property": "QET[", "direction": "ascending"},
                    {"property": "{MEq", "direction": "descending"},
                    {"property": 'It\'s "Q"', "direction": "descending"},
                    {"property": 'It\'s "Q"', "direction": "ascending"},
                ],
            },
            {
                "name": "BoardEmpty",
                "type": "board",
                "configuration": {"group_by": {"property_name": "Cat"}},
            },
            {
                "name": "ExistingView",
                "type": "table",
                "sorts": [
                    {"property": "Status", "direction": "ascending"},
                    {"property": "Name", "direction": "descending"},
                ],
            },
        ]

        existing_views = [
            {"name": "ExistingView", "type": "table", "sorts": [{"field": "Status", "direction": "asc"}]},
        ]

        imp._apply_api_views_config(
            confluence_page_id="conf-db-1",
            node=node,
            views_config=views_config,
            existing_views=existing_views,
            single_props=["Cat", "Status"],
            multi_props=[],
        )

        # Table1: invalid 4-char sorts dropped, duplicate sort dropped, empty select filter dropped, invalid hidden dropped
        t1 = next(c for c in captured_calls if c["view_name"] == "Table1")
        self.assertEqual(t1["filters"], [{"field": "Name", "operator": "contains", "value": "a'b"}])
        self.assertEqual(t1["sorts"], [{"field": 'It\'s "Q"', "direction": "desc"}])
        self.assertEqual(t1["hidden_fields"], ["Cat"])

        # BoardEmpty: HTTP 400 with "empty" fell back to table layout
        be = next(c for c in captured_calls if c["view_name"] == "BoardEmpty")
        self.assertEqual(be["layout"], "table")

        # ExistingView: Status already sorted -> only Name sort added
        ev_puts = [p for p in put_calls if "ExistingView" in p]
        self.assertEqual(len(ev_puts), 1)
        self.assertNotIn("Status", ev_puts[0])
        self.assertIn("Name", ev_puts[0])

    def test_notion_uri_property_dropped_even_without_schema(self):
        vc = {
            "filter": {
                "and": [
                    {"property": "notion://tasks/priority_property", "select": {"equals": "High"}},
                    {"property": "Name", "rich_text": {"contains": "ok"}},
                ]
            }
        }
        out = ConfluenceImporter._extract_notion_view_filters(
            vc, prop_id_to_name={}, multi_props=[], select_props=set(), valid_field_names=None
        )
        self.assertEqual(out, [{"field": "Name", "operator": "contains", "value": "ok"}])

    def test_gallery_view_retries_without_filters_sorts_hidden(self):
        imp = ConfluenceImporter(
            url="https://example.atlassian.net/wiki", username="u", token="t", space_key="SP"
        )
        mock_client = MagicMock(spec=ConfluenceClient)
        mock_client._database_put_unsupported = False
        mock_client.create_database_view.side_effect = [None, {"id": "vg", "name": "Gal"}]
        mock_client.get_database_views.return_value = []
        imp.client = mock_client

        node = PageNode(
            id="db-g",
            title="Gallery DB",
            node_type="database",
            properties={"schema": {"Name": {"type": "title"}}},
        )
        imp._apply_api_views_config(
            "conf-g",
            node,
            [
                {
                    "name": "Gal",
                    "type": "gallery",
                    "sorts": [
                        {"property": "notion://tasks/priority_property", "direction": "ascending"},
                        {"property": "Name", "direction": "ascending"},
                    ],
                }
            ],
            [],
            [],
            [],
        )
        self.assertEqual(mock_client.create_database_view.call_count, 2)
        first_kw = mock_client.create_database_view.call_args_list[0].kwargs
        second_kw = mock_client.create_database_view.call_args_list[1].kwargs
        self.assertEqual(first_kw["layout"], "gallery")
        self.assertEqual(first_kw["sorts"], [{"field": "Name", "direction": "asc"}])
        self.assertIsNone(second_kw.get("sorts"))
        self.assertIsNone(second_kw.get("filters"))

    def test_batch_view_creation_chunks_50_and_falls_back_per_failed_batch(self):
        imp = ConfluenceImporter(
            url="https://example.atlassian.net/wiki", username="u", token="t", space_key="SP"
        )
        mock_client = MagicMock(spec=ConfluenceClient)
        mock_client._database_put_unsupported = False
        put_payloads = []

        def _fake_put(db_id, csv_body, timeout=60):
            put_payloads.append(csv_body)
            # Fail only batch 2 (contains V_50)
            if "add_view,V_50,table" in csv_body:
                return _ok_resp(400, "bad view in batch 2"), None
            return _ok_resp(200, "ok"), None

        created_singles = []

        def _fake_single(db_id, view_name, layout="table", **kw):
            created_singles.append(view_name)
            return {"id": view_name, "name": view_name}

        mock_client.put_database_csv_metadata.side_effect = _fake_put
        mock_client.create_database_view.side_effect = _fake_single
        mock_client.get_database_views.return_value = []
        imp.client = mock_client

        node = PageNode(
            id="db-many",
            title="Many Views DB",
            node_type="database",
            properties={"schema": {"Name": {"type": "title"}}},
        )
        views_config = [{"name": f"V_{i}", "type": "table"} for i in range(120)]
        imp._apply_api_views_config("conf-many", node, views_config, [], [], [])

        # 120 views -> 3 batch PUTs (50 + 50 + 20)
        self.assertEqual(len(put_payloads), 3)
        self.assertEqual(put_payloads[0].count("add_view,"), 50)
        self.assertEqual(put_payloads[1].count("add_view,"), 50)
        self.assertEqual(put_payloads[2].count("add_view,"), 20)
        # Only failed batch 2 (V_50..V_99) fell back to per-view creation
        self.assertEqual(len(created_singles), 50)
        self.assertEqual(created_singles[0], "V_50")
        self.assertEqual(created_singles[-1], "V_99")


if __name__ == "__main__":
    unittest.main()
