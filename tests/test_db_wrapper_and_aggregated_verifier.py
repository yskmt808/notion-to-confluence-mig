import unittest
from unittest.mock import MagicMock, patch

from src.checkpoint import MigrationCheckpoint
from src.extractor import PageNode
from src.importer import ConfluenceImporter
from src.verifier import MigrationVerifier


def _pblock(text: str):
    return {
        "type": "paragraph",
        "paragraph": {"rich_text": [{"type": "text", "plain_text": text, "annotations": {}}]},
    }


class TestDbWrapperAndAggregatedVerifier(unittest.TestCase):
    def _make_mock_importer(self, individual_threshold: int = 0) -> tuple[ConfluenceImporter, dict, dict]:
        pages_store = {}
        dbs_store = {}
        counter = {"n": 100}

        def _next_id():
            counter["n"] += 1
            return str(counter["n"])

        with patch("src.importer.ConfluenceClient") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.base_url = "https://example.atlassian.net/wiki"
            mock_client.auth = ("user@example.com", "token")
            mock_client.get_space_id.return_value = "space-1"
            mock_client.get_page_by_title.return_value = None
            mock_client.get_database_by_title.return_value = None
            mock_client.get_pages_by_title.return_value = []
            mock_client.get_database_views.return_value = [{"id": "v-1", "name": "すべてのデータ", "type": "table"}]
            mock_client.get_database_entries.return_value = []
            mock_client.get_database_fields.return_value = []

            def fake_create_page(space_key, title, body, parent_id=None):
                pid = _next_id()
                pages_store[pid] = {
                    "id": pid,
                    "title": title,
                    "body": {"storage": {"value": body}, "view": {"value": body}},
                    "ancestors": [{"id": str(parent_id)}] if parent_id else [],
                    "version": {"number": 1},
                    "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"},
                }
                return pages_store[pid]

            def fake_update_page(page_id, space_key, title, body, current_version, parent_id=None):
                pid = str(page_id)
                rec = pages_store.setdefault(pid, {"id": pid})
                rec["title"] = title
                rec["body"] = {"storage": {"value": body}, "view": {"value": body}}
                rec["version"] = {"number": current_version + 1}
                if parent_id is not None:
                    rec["ancestors"] = [{"id": str(parent_id)}]
                rec["_links"] = {"webui": f"/spaces/{space_key}/pages/{pid}"}
                return rec

            def fake_get_page_by_id(page_id, expand=None):
                return pages_store.get(str(page_id))

            def fake_create_database(space_id, title, parent_id=None, csv_body=""):
                did = _next_id()
                data_rows = []
                if "<data>" in csv_body and "</data>" in csv_body:
                    data_part = csv_body.split("<data>", 1)[1].split("</data>", 1)[0].strip().splitlines()
                    # first line is header
                    data_rows = [{"id": f"e-{did}-{idx}"} for idx in range(max(0, len(data_part) - 1))]
                dbs_store[did] = {
                    "id": did,
                    "title": title,
                    "parentId": str(parent_id) if parent_id is not None else None,
                    "_entries": data_rows,
                    "_links": {"webui": f"/spaces/TEST/database/{did}"},
                }
                return dbs_store[did]

            mock_client.create_page.side_effect = fake_create_page
            mock_client.update_page.side_effect = fake_update_page
            mock_client.get_page_by_id.side_effect = fake_get_page_by_id
            mock_client.create_database.side_effect = fake_create_database
            mock_client.get_database_entries.side_effect = lambda did, **kw: list(dbs_store.get(str(did), {}).get("_entries", []))

            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="user@example.com",
                token="token",
                space_key="TEST",
                page_workers=1,
                metadata_template="",
                individual_db_child_threshold=individual_threshold,
                verify_resume_remote=False,
            )
            return imp, pages_store, dbs_store

    def test_db_wrapper_uses_native_embed_macro_and_passes_step3_parent_check(self):
        db = PageNode(
            id="db-wrap-1",
            title="タスクDB",
            node_type="database",
            icon="📋",
            properties={
                "_db_description": "DBの説明文です",
                "_db_has_explicit_icon": True,
                "schema": {"名前": {"type": "title"}},
            },
            children=[
                PageNode(
                    id="row-1",
                    title="タスクA",
                    node_type="database_row",
                    properties={"名前": {"type": "title", "value": "タスクA"}},
                )
            ],
        )
        root = PageNode(id="root-1", title="Root", node_type="page", children=[db])

        imp, pages_store, dbs_store = self._make_mock_importer(individual_threshold=0)
        imp.import_tree(root, parent_id="space-root", overwrite=False)

        self.assertIn("db-wrap-1__wrapper", imp.migration_map)
        wrapper_id = imp.migration_map["db-wrap-1__wrapper"]["confluence_id"]
        db_id = imp.migration_map["db-wrap-1"]["confluence_id"]
        wrapper_body = pages_store[wrapper_id]["body"]["storage"]["value"]

        # 標準の native-embed:database マクロが使われていること
        self.assertIn('ac:name="native-embed:database"', wrapper_body)
        self.assertIn(f"/spaces/TEST/database/{db_id}", wrapper_body)
        self.assertNotIn('data-card-appearance="embed"', wrapper_body)

        # Step 3 検証 (verify_tree) が親ページ紐付けエラーにならず PASS すること
        page_id_map = {k: v["confluence_id"] for k, v in imp.migration_map.items()}
        verifier = MigrationVerifier(imp.client, individual_db_child_threshold=0)

        def fake_requests_get(url, auth=None, timeout=15):
            db_key = url.rsplit("/", 1)[-1]
            res = MagicMock()
            res.ok = db_key in dbs_store
            res.status_code = 200 if res.ok else 404
            res.json.return_value = dbs_store.get(db_key, {})
            return res

        with patch("src.verifier.requests.get", side_effect=fake_requests_get):
            results = verifier.verify_tree(root, page_id_map, expected_parent_id="space-root")

        db_res = [r for r in results if r["page_id"] == db_id][0]
        self.assertEqual(db_res["status"], "PASS", f"Unexpected issues: {db_res['issues']}")
        self.assertTrue(
            any("Database wrapper page parent hierarchy match" in c for c in db_res["checks_passed"])
        )

        # ラッパーページの親が誤っている場合は FAIL を検知すること
        pages_store[wrapper_id]["ancestors"] = [{"id": "wrong-parent"}]
        with patch("src.verifier.requests.get", side_effect=fake_requests_get):
            bad_results = verifier.verify_tree(root, page_id_map, expected_parent_id="space-root")
        bad_db_res = [r for r in bad_results if r["page_id"] == db_id][0]
        self.assertEqual(bad_db_res["status"], "FAIL")
        self.assertTrue(any("Database wrapper parent mismatch" in i for i in bad_db_res["issues"]))

    def test_aggregated_db_row_containing_child_db_with_wrapper_and_chunks_passes_step3(self):
        # 20行作成して __details__1 (10行) と __details__2 (10行) に分割させ、
        # 16行目 (__details__2 側) の DBレコード配下にラッパー付き子DBを配置する
        rows = []
        for i in range(20):
            row_children = []
            if i == 15:
                inner_db = PageNode(
                    id="inner-db-15",
                    title="子DB",
                    node_type="database",
                    icon="🗂️",
                    properties={
                        "_db_description": "子DBの説明",
                        "_db_has_explicit_icon": True,
                        "schema": {"Title": {"type": "title"}},
                    },
                    children=[
                        PageNode(
                            id="inner-row-1",
                            title="Inner Row",
                            node_type="database_row",
                            properties={"Title": {"type": "title", "value": "Inner Row"}},
                        )
                    ],
                )
                row_children.append(inner_db)
            rows.append(
                PageNode(
                    id=f"row-{i}",
                    title=f"Row-{i}",
                    node_type="database_row",
                    properties={"名前": {"type": "title", "value": f"Row-{i}"}},
                    blocks=[_pblock(f"body {i}")],
                    children=row_children,
                )
            )
        parent_db = PageNode(
            id="parent-db",
            title="親DB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}}},
            children=rows,
        )
        root = PageNode(id="root-1", title="Root", node_type="page", children=[parent_db])

        imp, pages_store, dbs_store = self._make_mock_importer(individual_threshold=0)
        imp.import_tree(root, parent_id="space-root", overwrite=False)

        agg2_id = imp.migration_map["parent-db__details__2"]["confluence_id"]
        inner_wrapper_id = imp.migration_map["inner-db-15__wrapper"]["confluence_id"]
        inner_db_id = imp.migration_map["inner-db-15"]["confluence_id"]

        # 子DBラッパーの親は __details__2 であり、子DB本体の親は子DBラッパーであること
        self.assertEqual(pages_store[inner_wrapper_id]["ancestors"][-1]["id"], agg2_id)
        self.assertEqual(dbs_store[inner_db_id]["parentId"], inner_wrapper_id)

        # --verify-only 相当を再現するため、ノード上のメモリ属性 _aggregated_detail_page_id を消去して検証
        for r in rows:
            if hasattr(r, "_aggregated_detail_page_id"):
                delattr(r, "_aggregated_detail_page_id")
        if hasattr(parent_db, "_aggregated_detail_page_id"):
            delattr(parent_db, "_aggregated_detail_page_id")
        if hasattr(parent_db, "_aggregated_mode"):
            delattr(parent_db, "_aggregated_mode")

        page_id_map = {k: v["confluence_id"] for k, v in imp.migration_map.items()}
        verifier = MigrationVerifier(imp.client, individual_db_child_threshold=0)

        def fake_requests_get(url, auth=None, timeout=15):
            db_key = url.rsplit("/", 1)[-1]
            res = MagicMock()
            res.ok = db_key in dbs_store
            res.status_code = 200 if res.ok else 404
            res.json.return_value = dbs_store.get(db_key, {})
            return res

        with patch("src.verifier.requests.get", side_effect=fake_requests_get):
            results = verifier.verify_tree(root, page_id_map, expected_parent_id="space-root")

        inner_res = [r for r in results if r["page_id"] == inner_db_id][0]
        self.assertEqual(inner_res["status"], "PASS", f"Unexpected issues: {inner_res['issues']}")

    def test_resume_restores_wrapper_and_routes_chunk_nested_db_to_correct_detail_page(self):
        rows = []
        for i in range(20):
            row_children = []
            if i == 15:
                row_children.append(
                    PageNode(
                        id="inner-db-resume",
                        title="Resume Inner DB",
                        node_type="database",
                        properties={"schema": {"Title": {"type": "title"}}},
                    )
                )
            rows.append(
                PageNode(
                    id=f"row-res-{i}",
                    title=f"RowRes-{i}",
                    node_type="database_row",
                    properties={"名前": {"type": "title", "value": f"RowRes-{i}"}},
                    blocks=[_pblock(f"body {i}")],
                    children=row_children,
                )
            )
        parent_db = PageNode(
            id="db-resume",
            title="Resume DB",
            node_type="database",
            icon="📌",
            properties={"_db_has_explicit_icon": True, "schema": {"名前": {"type": "title"}}},
            children=rows,
        )

        import os
        import tempfile

        imp, pages_store, dbs_store = self._make_mock_importer(individual_threshold=0)
        with tempfile.TemporaryDirectory() as tmpdir:
            cp = MigrationCheckpoint(checkpoint_path=os.path.join(tmpdir, "cp.json"))
            cp.record_pass1("db-resume__wrapper", "wrap-900", "Resume DB", "https://example/wrap", "page")
            cp.record_pass1("db-resume", "db-901", "Resume DB", "https://example/db", "database")
            cp.record_pass1("db-resume__details__1", "det-901", "Resume DB - 詳細ページ一覧 (1/2)", "https://example/d1", "page")
            cp.record_pass1("db-resume__details__2", "det-902", "Resume DB - 詳細ページ一覧 (2/2)", "https://example/d2", "page")
            imp.checkpoint = cp

            imp._import_node_recursive(parent_db, parent_id="space-root", overwrite=False)

        self.assertIn("db-resume__wrapper", imp.migration_map)
        self.assertEqual(imp.migration_map["db-resume"]["wrapper_page_id"], "wrap-900")
        inner_db_id = imp.migration_map["inner-db-resume"]["confluence_id"]
        self.assertEqual(dbs_store[inner_db_id]["parentId"], "det-902")


if __name__ == "__main__":
    unittest.main()
