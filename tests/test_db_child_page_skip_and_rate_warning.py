"""TCK_00023: 本文なしDBの子ページ作成スキップ(text列化)と低子ページ存在率WARNINGのテスト。"""

import io
import os
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

import migrate
from src.checkpoint import MigrationCheckpoint
from src.converter import NotionToConfluenceConverter
from src.extractor import (
    PageNode,
    analyze_database_child_page_stats,
    collect_low_child_rate_databases,
    database_row_has_substantive_body,
)
from src.importer import ConfluenceImporter
from src.telemetry import SanitizedTelemetry
from src.verifier import MigrationVerifier
from tests.storage_xml_helper import assert_valid_storage_xml


def _make_row(row_id: str, title: str, has_body: bool = False, has_nested_child: bool = False) -> PageNode:
    blocks = (
        [{"id": f"{row_id}_p", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "詳細本文", "text": {"content": "詳細本文"}}]}}]
        if has_body
        else [{"id": f"{row_id}_empty", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "   ", "text": {"content": "   "}}]}}]
    )
    children = (
        [PageNode(id=f"{row_id}_sub", title=f"{title} Sub", node_type="page", blocks=[])]
        if has_nested_child
        else []
    )
    return PageNode(
        id=row_id,
        title=title,
        node_type="database_row",
        properties={
            "名前": {"type": "title", "value": title},
            "ステータス": {"type": "select", "value": "進行中"},
        },
        blocks=blocks,
        children=children,
    )


class TestDbChildPageSkipAndRateWarning(unittest.TestCase):
    def test_substantive_body_and_stats_calculation(self):
        rows = [
            _make_row(f"r{i}", f"Item {i}", has_body=(i == 1), has_nested_child=(i == 2))
            for i in range(1, 11)
        ]
        # 完全に空の無題レコードは無視されること
        rows.append(
            PageNode(
                id="r_empty",
                title="Untitled",
                node_type="database_row",
                properties={},
                blocks=[],
            )
        )
        db = PageNode(
            id="db-1",
            title="マスタDB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}, "ステータス": {"type": "select"}}},
            children=rows,
        )

        self.assertTrue(database_row_has_substantive_body(rows[0]))
        self.assertTrue(database_row_has_substantive_body(rows[1]))
        self.assertFalse(database_row_has_substantive_body(rows[2]))

        stats = analyze_database_child_page_stats(db)
        self.assertEqual(stats["total_rows"], 10)
        self.assertEqual(stats["body_rows"], 2)
        self.assertAlmostEqual(stats["body_ratio_pct"], 20.0)
        self.assertFalse(stats["skip_child_pages"])

        # 20.0% < 20.0% は False（境界値は警告対象外）
        self.assertEqual(collect_low_child_rate_databases(db, threshold_pct=20.0), [])
        # 25.0% 未満にすると検出されること
        low = collect_low_child_rate_databases(db, threshold_pct=25.0)
        self.assertEqual(len(low), 1)
        self.assertIn("2/10件", low[0]["message"])

    def test_zero_body_db_skips_child_pages_and_uses_text_title_and_fallback_links(self):
        """本文あり行が0件のDBでは子ページを作成せず、タイトル列をtext型にし、行参照リンクを親DBへフォールバックすること"""
        row1 = _make_row("row-001", "Master Row A", has_body=False)
        row2 = _make_row("row-002", "Master Row B", has_body=False)
        db_node = PageNode(
            id="db-zero",
            title="本文なしマスタDB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}, "ステータス": {"type": "select"}}},
            children=[row1, row2],
        )
        ref_page = PageNode(
            id="page-ref",
            title="参照元ページ",
            node_type="page",
            blocks=[
                {
                    "id": "p_rel",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [
                            {"type": "text", "plain_text": "参照行: ", "text": {"content": "参照行: "}},
                            {"type": "mention", "mention": {"type": "page", "page": {"id": "row-001"}}, "plain_text": "@Master Row A"},
                        ]
                    },
                }
            ],
            properties={
                "関連レコード": {"type": "relation", "relations": [{"id": "row-002", "text": "Master Row B"}]},
            },
        )
        root = PageNode(
            id="root-1",
            title="Root",
            node_type="page",
            blocks=[],
            children=[db_node, ref_page],
        )

        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None
        mock_client.get_space_id.return_value = "space-1"
        mock_client.get_database_views.return_value = [{"id": "v1", "name": "すべてのデータ", "type": "table"}]

        created_pages = []

        def _create_page(space_key, title, body, parent_id=None, **kwargs):
            pid = f"p_{len(created_pages) + 100}"
            created_pages.append({"id": pid, "title": title, "body": body})
            return {"id": pid, "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"}}

        mock_client.create_page.side_effect = _create_page
        created_dbs = []

        def _create_db(space_id, title, parent_id=None, csv_body="", **kwargs):
            did = "db_900"
            created_dbs.append({"id": did, "title": title, "csv_body": csv_body})
            return {"id": did, "_links": {"webui": f"/spaces/DOCS/database/{did}"}}

        mock_client.create_database.side_effect = _create_db
        updated_bodies = {}
        mock_client.get_page_by_id.side_effect = lambda pid, expand=None: {
            "id": pid,
            "title": next((p["title"] for p in created_pages if p["id"] == pid), "Page"),
            "version": {"number": 2 if pid in updated_bodies else 1},
            "ancestors": [{"id": "parent-0" if pid == "p_100" else "p_100"}],
            "body": {"storage": {"value": updated_bodies.get(pid, next((p["body"] for p in created_pages if p["id"] == pid), ""))}},
        }
        mock_client.get_database_by_id.return_value = {
            "id": "db_900",
            "title": "本文なしマスタDB",
            "_links": {"webui": "/spaces/DOCS/database/db_900"},
        }
        mock_client.get_database_entries.return_value = [{"id": "e1"}, {"id": "e2"}]
        mock_client.get_database_fields.return_value = [
            {"name": "名前", "type": "text"},
            {"name": "ステータス", "type": "tag"},
        ]

        mock_client.update_page.side_effect = lambda page_id, space_key, title, body, current_version, **kw: updated_bodies.update({page_id: body}) or {"id": page_id}
        mock_client.auth = ("user", "tok")
        mock_client.get_page_parent_id.side_effect = lambda pid: "parent-0" if pid == "p_100" else "p_100"

        importer = ConfluenceImporter("https://example.atlassian.net/wiki", "user", "tok", space_key="DOCS")
        importer.client = mock_client
        mapping = importer.import_tree(root, parent_id="parent-0", overwrite=False)

        # DB 行の子ページは作成されていないこと（Root と 参照元ページ のみ）
        created_titles = [p["title"] for p in created_pages]
        self.assertNotIn("Master Row A", created_titles)
        self.assertNotIn("Master Row B", created_titles)
        self.assertEqual(created_titles, ["Root", "参照元ページ"])

        # CSV のタイトル列が confluence-page-link ではなく text 型になっていること
        self.assertEqual(len(created_dbs), 1)
        csv_body = created_dbs[0]["csv_body"]
        self.assertIn("名前,text,", csv_body)
        self.assertNotIn("confluence-page-link", csv_body)
        self.assertIn("Master Row A,", csv_body)
        self.assertIn("Master Row B,", csv_body)

        # 参照元ページの Pass 2 本文で、未作成DB行リンクが親DB URLへフォールバックしていること
        ref_conf_id = mapping["page-ref"]["confluence_id"]
        ref_final_body = updated_bodies[ref_conf_id]
        assert_valid_storage_xml(self, ref_final_body, label="参照元ページ Pass 2")
        self.assertIn("https://example.atlassian.net/wiki/spaces/DOCS/database/db_900", ref_final_body)
        self.assertNotIn('<ri:page ri:content-title="Master Row A"', ref_final_body)

        # MigrationVerifier でも FAIL / WARNING にならず PASS になること
        fake_db_res = MagicMock(ok=True)
        root_conf_id = mapping["root-1"]["confluence_id"]
        fake_db_res.json.return_value = {"id": "db_900", "title": "本文なしマスタDB", "parentId": root_conf_id}
        verifier = MigrationVerifier(mock_client)
        page_id_map = {nid: item["confluence_id"] for nid, item in mapping.items()}
        with patch("src.verifier.requests.get", return_value=fake_db_res):
            results = verifier.verify_tree(root, page_id_map, "parent-0")
        db_res = next(r for r in results if r["title"] == "本文なしマスタDB")
        self.assertEqual(db_res["status"], "PASS", f"Unexpected DB result: {db_res}")
        self.assertFalse(any(r["status"] == "FAIL" for r in results), f"Unexpected FAIL: {results}")

    def test_low_child_rate_warning_in_verifier_telemetry_and_cli_option(self):
        """子ページ存在率が閾値未満 (0%超〜デフォルト20%未満) で WARNING が出力され、CLI オプションで変更できること"""
        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = os.path.join(tmpdir, "low_rate.zip")
            db_id = "dddd0000000000000000000000000001"
            root_id = "aaaa0000000000000000000000000001"

            csv_lines = ["名前,メモ"]
            entries = {
                f"Root {root_id}.html": (
                    "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Root</title></head>"
                    f"<body><header><h1 class='page-title'>Root</h1></header>"
                    f"<div class='page-body'><figure class='link-to-page'><a href='SparseDB {db_id}.html'>SparseDB</a></figure></div></body></html>"
                ),
                f"Root/SparseDB {db_id}.html": (
                    "<!DOCTYPE html><html><head><meta charset='utf-8'><title>SparseDB</title></head>"
                    "<body><header><h1 class='page-title'>SparseDB</h1></header><div class='page-body'></div></body></html>"
                ),
            }
            for i in range(1, 11):
                rid = f"cccc00000000000000000000000000{i:02d}"
                rtitle = f"Row-{i:02d}"
                csv_lines.append(f"{rtitle},memo-{i}")
                body_content = "<p>実本文あり</p>" if i == 1 else ""
                entries[f"Root/SparseDB/{rtitle} {rid}.html"] = (
                    f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{rtitle}</title></head>"
                    f"<body><header><h1 class='page-title'>{rtitle}</h1></header>"
                    f"<div class='page-body'>{body_content}</div></body></html>"
                )
            entries[f"Root/SparseDB {db_id}.csv"] = ("\n".join(csv_lines) + "\n").encode("utf-8-sig")

            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for k, v in entries.items():
                    zf.writestr(k, v.encode("utf-8") if isinstance(v, str) else v)

            cp_default = os.path.join(tmpdir, "cp_default.json")
            orig_cwd = os.getcwd()
            os.chdir(tmpdir)
            try:
                # 1. デフォルト (--individual-db-child-threshold 0): 1ページ集約方式 (警告なし・正常完了)
                buf_default = io.StringIO()
                with patch("sys.argv", ["migrate.py", "--zip", zip_path, "--dry-run", "--no-dashboard", "--checkpoint", cp_default]), \
                     redirect_stdout(buf_default):
                    migrate.main()
                out_default = buf_default.getvalue()
                self.assertNotIn("子ページ存在率が閾値", out_default)
                self.assertIn("DRY RUN モードのため", out_default)

                # 2. --individual-db-child-threshold 1: 閾値以下なので個別子ページ方式が選択可能
                cp_1 = os.path.join(tmpdir, "cp_1.json")
                buf_1 = io.StringIO()
                with patch("sys.argv", ["migrate.py", "--zip", zip_path, "--dry-run", "--no-dashboard", "--individual-db-child-threshold", "1", "--checkpoint", cp_1]), \
                     redirect_stdout(buf_1):
                    migrate.main()
                out_1 = buf_1.getvalue()
                self.assertIn("DRY RUN モードのため", out_1)
            finally:
                os.chdir(orig_cwd)

        # Telemetry & collect_tree_stats の確認 (デフォルト1ページ集約=2, 個別子ページ=11)
        db = PageNode(
            id="db-t",
            title="Sparse",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}}},
            children=[_make_row(f"rt{i}", f"R{i}", has_body=(i == 1)) for i in range(1, 11)],
        )
        self.assertEqual(migrate.collect_tree_stats(db)["total"], 2)
        self.assertEqual(migrate.collect_tree_stats(db, individual_db_child_threshold=1)["total"], 11)
        tel = SanitizedTelemetry()
        tel.record_tree(db)
        self.assertEqual(tel.skipped_bodyless_dbs_count, 0)

    def test_skipped_db_rows_excluded_from_dashboard_and_pass2_node_counts(self):
        """TCK_00030: 子ページを作成しないDB行が dashboard.start(total_nodes) および Pass 2 の対象ノード数に算入されないこと。"""
        db_skipped = PageNode(
            id="db-skip",
            title="マスタDB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}}},
            children=[
                _make_row("r1", "Row 1", has_body=False),
                _make_row("r2", "Row 2", has_body=False),
                _make_row("r3", "Row 3", has_body=False),
            ],
        )
        root = PageNode(id="root-count", title="Root", node_type="page", children=[db_skipped])

        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_space_id.return_value = "space-1"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None
        mock_client.create_page.return_value = {"id": "p-root", "_links": {"webui": "/spaces/D/pages/p-root"}}
        mock_client.create_database.return_value = {"id": "d-skip", "_links": {"webui": "/spaces/D/database/d-skip"}}
        mock_client.get_database_views.return_value = [{"id": "v1", "name": "すべてのデータ", "type": "table"}]
        mock_client.get_database_entries.return_value = []
        mock_client.get_page_by_id.return_value = {"id": "p-root", "version": {"number": 1}}

        mock_dashboard = MagicMock()
        importer = ConfluenceImporter("https://example.atlassian.net/wiki", "user", "tok", space_key="D", dashboard=mock_dashboard)
        importer.client = mock_client

        mapping = importer.import_tree(root, parent_id="parent-0", overwrite=False)

        # Root(1) + マスタDB(1) = 2 ノードのみが算入され、スキップされた3行は含まれないこと
        mock_dashboard.start.assert_called_once_with(2)
        self.assertEqual(len(mapping), 2)
        pass2_skipped_titles = {c.args[0] for c in mock_dashboard.record_pass2_skip.call_args_list}
        self.assertEqual(pass2_skipped_titles, {"Root", "マスタDB"})

    def test_default_aggregated_1page_mode_creates_single_detail_page_with_anchor_and_entryid_links(self):
        """TCK_00036: デフォルトで1ページ集約方式となり、textキー+非表示hyperlink列(#見出しアンカー)+?entryId=戻りリンク(静的プロパティ表なし)が出力されること。"""
        rows = [_make_row("r_body", "本文あり行", has_body=True)] + [
            _make_row(f"r_nob_{i}", f"本文なし行{i}", has_body=False) for i in range(1, 10)
        ]
        db_agg = PageNode(
            id="db-agg-1",
            title="集約対象DB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}, "メモ": {"type": "rich_text"}}},
            children=rows,
        )
        root = PageNode(id="root-agg", title="Root", node_type="page", children=[db_agg])

        created_pages = []
        updated_pages = []
        created_dbs = []
        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_space_id.return_value = "space-1"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None

        def fake_create_page(space_key, title, body, parent_id=None):
            pid = f"p_{len(created_pages) + 1}"
            created_pages.append({"id": pid, "title": title})
            return {"id": pid, "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"}}

        def fake_update_page(page_id, space_key, title, body, current_version, parent_id=None):
            updated_pages.append({"id": page_id, "title": title, "body": body})
            return {"id": page_id}

        def fake_create_db(space_id, title, parent_id, csv_body):
            created_dbs.append({"title": title, "csv_body": csv_body})
            return {"id": "db_agg_conf_1", "_links": {"webui": "/spaces/D/database/db_agg_conf_1"}}

        mock_client.create_page.side_effect = fake_create_page
        mock_client.update_page.side_effect = fake_update_page
        mock_client.create_database.side_effect = fake_create_db
        mock_client.get_database_views.return_value = [{"id": "v1", "name": "すべてのデータ", "type": "table"}]
        mock_client.get_database_entries.return_value = [
            {"id": "entry-agg-1", "values": {"f_title": {"type": "text", "plain": "📄 本文あり行"}}}
        ]
        mock_client.get_page_by_id.return_value = {
            "id": "p_2",
            "title": "集約対象DB - 詳細ページ一覧",
            "ancestors": [{"id": "p_1"}],
            "body": {"storage": {"value": "<p>agg</p>"}, "view": {"value": "<p>agg</p>"}},
            "version": {"number": 1},
        }
        mock_client.auth = ("user", "tok")

        mock_dashboard = MagicMock()
        importer = ConfluenceImporter(
            "https://example.atlassian.net/wiki",
            "user",
            "tok",
            space_key="D",
            dashboard=mock_dashboard,
        )
        importer.client = mock_client

        mapping = importer.import_tree(root, parent_id="parent-0", overwrite=False)

        # 1. Root(1) + 集約詳細ページ(1) + 集約対象DB(1) = 3 ノード作成
        mock_dashboard.start.assert_called_once_with(3)
        created_titles = [p["title"] for p in created_pages]
        self.assertEqual(created_titles, ["Root", "集約対象DB - 詳細ページ一覧"])

        # 2. DB CSVのキーカラムが text 型、右隣に非表示の hyperlink カラム(詳細ページ)が配置され、#アンカー付きURLが入ること
        csv_body = created_dbs[0]["csv_body"]
        self.assertIn("名前,text,", csv_body)
        self.assertIn("詳細ページ,hyperlink,", csv_body)
        self.assertIn('すべてのデータ,table,"","","詳細ページ"', csv_body)
        self.assertIn("📄 本文あり行,https://example.atlassian.net/wiki/spaces/D/pages/p_2#", csv_body)
        self.assertIn('本文なし行1,"",""', csv_body)

        # 3. Pass 2で更新された集約ページに?entryId=戻りリンクがあり、静的プロパティ折りたたみ表がないこと
        agg_updates = [u for u in updated_pages if u["id"] == "p_2"]
        self.assertEqual(len(agg_updates), 1)
        agg_body = agg_updates[0]["body"]
        self.assertIn(
            '<h2><ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">row-r_body</ac:parameter></ac:structured-macro>本文あり行</h2>',
            agg_body,
        )
        self.assertIn("db_agg_conf_1?entryId=entry-agg-1", agg_body)
        self.assertIn("DBの該当レコードを直接開く", agg_body)
        self.assertNotIn("データベースプロパティ", agg_body)
        self.assertNotIn("レコードプロパティ・行編集", agg_body)

        # 4. MigrationVerifier でも PASS になること
        fake_db_res = MagicMock(ok=True)
        fake_db_res.json.return_value = {"id": "db_agg_conf_1", "title": "集約対象DB", "parentId": "p_1"}
        mock_client.get_page_by_id.side_effect = lambda pid, expand=None: (
            {"id": "p_1", "title": "Root", "ancestors": [{"id": "parent-0"}], "body": {"storage": {"value": "<p>r</p>"}, "view": {"value": "<p>r</p>"}}}
            if pid == "p_1"
            else {"id": "p_2", "title": "集約対象DB - 詳細ページ一覧", "ancestors": [{"id": "p_1"}], "body": {"storage": {"value": agg_body}, "view": {"value": agg_body}}}
        )
        verifier = MigrationVerifier(mock_client)
        page_id_map = {nid: item["confluence_id"] for nid, item in mapping.items()}
        with patch("src.verifier.requests.get", return_value=fake_db_res):
            results = verifier.verify_tree(root, page_id_map, "parent-0")
        self.assertFalse(any(r["status"] == "FAIL" for r in results), f"Unexpected FAIL: {results}")

    def test_aggregated_detail_page_uploads_and_disambiguates_row_images(self):
        """1ページ集約方式で複数行に同名画像(Untitled.png)があっても重複回避して集約ページへアップロード＆埋め込みされること。"""
        row1 = PageNode(
            id="r-img-1",
            title="行1",
            node_type="database_row",
            properties={"名前": {"type": "title", "value": "行1"}},
            blocks=[{
                "id": "b-img-1",
                "type": "image",
                "image": {"type": "file", "file": {"url": "img1/Untitled.png"}, "caption": []},
                "_attachment_filename": "Untitled.png",
                "_attachment_bytes": b"PNGDATA_1",
            }],
        )
        row2 = PageNode(
            id="r-img-2",
            title="行2",
            node_type="database_row",
            properties={"名前": {"type": "title", "value": "行2"}},
            blocks=[{
                "id": "b-img-2",
                "type": "image",
                "image": {"type": "file", "file": {"url": "img2/Untitled.png"}, "caption": []},
                "_attachment_filename": "Untitled.png",
                "_attachment_bytes": b"PNGDATA_2",
            }],
        )
        db = PageNode(
            id="db-img",
            title="画像ありDB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}}},
            children=[row1, row2],
        )
        root = PageNode(id="root-img", title="Root", node_type="page", children=[db])

        created_pages = []
        updated_pages = []
        uploaded = []
        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_space_id.return_value = "space-1"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None

        def fake_create_page(space_key, title, body, parent_id=None):
            pid = f"p_{len(created_pages) + 1}"
            created_pages.append({"id": pid, "title": title})
            return {"id": pid, "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"}}

        def fake_update_page(page_id, space_key, title, body, current_version, parent_id=None):
            updated_pages.append({"id": page_id, "body": body})
            return {"id": page_id}

        def fake_upload_attachment(page_id, filename, file_bytes, mime_type=None):
            uploaded.append({"page_id": page_id, "filename": filename, "bytes": file_bytes})
            return {"id": f"att_{len(uploaded)}"}

        mock_client.create_page.side_effect = fake_create_page
        mock_client.update_page.side_effect = fake_update_page
        mock_client.upload_attachment.side_effect = fake_upload_attachment
        mock_client.create_database.return_value = {"id": "db_img_conf", "_links": {"webui": "/spaces/D/database/db_img_conf"}}
        mock_client.get_database_views.return_value = [{"id": "v1", "name": "すべてのデータ", "type": "table"}]
        mock_client.get_database_entries.return_value = []
        mock_client.get_page_by_id.return_value = {"id": "p_2", "version": {"number": 1}}

        importer = ConfluenceImporter("https://example.atlassian.net/wiki", "user", "tok", space_key="D")
        importer.client = mock_client
        importer.import_tree(root, parent_id="parent-0", overwrite=False)

        self.assertEqual(len(uploaded), 2)
        self.assertEqual([u["page_id"] for u in uploaded], ["p_2", "p_2"])
        self.assertEqual([u["filename"] for u in uploaded], ["Untitled.png", "r2_Untitled.png"])
        self.assertEqual([u["bytes"] for u in uploaded], [b"PNGDATA_1", b"PNGDATA_2"])

        agg_body = [u["body"] for u in updated_pages if u["id"] == "p_2"][-1]
        self.assertIn('ri:filename="Untitled.png"', agg_body)
        self.assertIn('ri:filename="r2_Untitled.png"', agg_body)

    def test_generate_database_csv_deduplicates_normalized_field_names(self):
        """項番 などキーカラムと同名（空白差含む）のプロパティがあっても <fields> に重複出力されないこと。"""
        from src.converter import NotionToConfluenceConverter

        row = PageNode(
            id="r-dup-1",
            title="1",
            node_type="database_row",
            properties={
                "項番": {"type": "title", "value": "1"},
                "項番 ": {"type": "rich_text", "value": "1"},
                "メモ": {"type": "rich_text", "value": "ok"},
            },
        )
        db = PageNode(
            id="db-dup",
            title="重複カラムテストDB",
            node_type="database",
            properties={
                "title_column": "項番",
                "schema": {
                    "項番": {"type": "title"},
                    "項番 ": {"type": "rich_text"},
                    "メモ": {"type": "rich_text"},
                },
            },
            children=[row],
        )
        csv_body = NotionToConfluenceConverter().generate_database_csv(
            db,
            page_link_map={"r-dup-1": "https://example/p#1"},
            use_text_title=True,
            add_hidden_link_col=True,
        )
        fields_section = csv_body.split("</fields>")[0]
        self.assertEqual(fields_section.count("項番,"), 1)
        self.assertIn("メモ,text,", fields_section)

    def test_generate_database_csv_sanitizes_invisible_chars_and_falls_back_non_http_url_to_text(self):
        """カラム名の不可視制御文字を除去し、共有フォルダパス等を含むURLカラムをtext型へフォールバックすること。"""
        from src.converter import NotionToConfluenceConverter

        row1 = PageNode(
            id="r-san-1",
            title="1",
            node_type="database_row",
            properties={
                "\ufeff項番\u200b": {"type": "title", "value": "1"},
                "格納先\u200b": {"type": "url", "value": r"\\fileserver\share\project"},
                "参考URL": {"type": "url", "value": "https://example.com/docs"},
                "連絡先": {"type": "url", "value": "mailto:user@example.com"},
            },
        )
        db = PageNode(
            id="db-san",
            title="サニタイズDB",
            node_type="database",
            properties={
                "title_column": "\ufeff項番\u200b",
                "schema": {
                    "\ufeff項番\u200b": {"type": "title"},
                    "格納先\u200b": {"type": "url"},
                    "参考URL": {"type": "url"},
                    "連絡先": {"type": "url"},
                },
            },
            children=[row1],
        )
        csv_body = NotionToConfluenceConverter().generate_database_csv(
            db,
            page_link_map={"r-san-1": "https://example/p#1"},
            use_text_title=True,
            add_hidden_link_col=True,
        )
        fields_section = csv_body.split("</fields>")[0]
        self.assertNotIn("\ufeff", csv_body)
        self.assertNotIn("\u200b", csv_body)
        self.assertIn("項番,text,", fields_section)
        self.assertIn("格納先,text,", fields_section)
        self.assertIn("参考URL,hyperlink,", fields_section)
        self.assertIn("連絡先,hyperlink,", fields_section)
        self.assertIn(r"\\fileserver\share\project", csv_body)

    def test_split_aggregated_rows_evenly_sizes(self):
        """split_aggregated_rows_evenly が上限30件以下で20〜30件目安に均等分割すること。"""
        from src.importer import split_aggregated_rows_evenly

        def make_rows(n):
            return [PageNode(id=f"r-{i}", title=f"Row {i}", node_type="database_row") for i in range(n)]

        self.assertEqual([len(c) for c in split_aggregated_rows_evenly(make_rows(15))], [15])
        self.assertEqual([len(c) for c in split_aggregated_rows_evenly(make_rows(23))], [12, 11])
        self.assertEqual([len(c) for c in split_aggregated_rows_evenly(make_rows(35))], [12, 12, 11])
        self.assertEqual([len(c) for c in split_aggregated_rows_evenly(make_rows(45))], [15, 15, 15])
        self.assertEqual([len(c) for c in split_aggregated_rows_evenly(make_rows(65))], [13, 13, 13, 13, 13])

        from src.extractor import count_migratable_nodes
        body_rows = [
            PageNode(
                id=f"br-{i}",
                title=f"R{i}",
                node_type="database_row",
                blocks=[{"id": f"b-{i}", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "body"}]}}],
            )
            for i in range(65)
        ]
        db = PageNode(id="db-cnt", title="DB", node_type="database", children=body_rows)
        root = PageNode(id="root-cnt", title="Root", node_type="page", children=[db])
        # Root(1) + DB本体(1) + 分割された集約子ページ(5) = 7
        self.assertEqual(count_migratable_nodes(root), 7)

    def test_aggregated_detail_pages_split_and_update_concurrently(self):
        """65件の本文ありDB行が5分割(13x5)されて並行作成・Pass 2更新され、各行が正しい分割ページを指すこと。"""
        rows = [
            PageNode(
                id=f"r-sp-{i}",
                title=f"Row{i}",
                node_type="database_row",
                properties={"名前": {"type": "title", "value": f"Row{i}"}},
                blocks=[{"id": f"b-{i}", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": f"body {i}"}]}}],
            )
            for i in range(65)
        ]
        db = PageNode(
            id="db-split",
            title="分割DB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}}},
            children=rows,
        )
        root = PageNode(id="root-split", title="Root", node_type="page", children=[db])

        import threading
        lock = threading.Lock()
        created_pages = []
        updated_pages = []
        next_id = [100]

        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_space_id.return_value = "space-1"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None
        mock_client.get_database_views.return_value = [{"id": "v-1", "name": "すべてのデータ", "type": "table"}]
        mock_client.get_database_entries.return_value = []

        def fake_create_page(space_key, title, body, parent_id=None):
            with lock:
                next_id[0] += 1
                pid = str(next_id[0])
                created_pages.append((pid, title))
            return {"id": pid, "_links": {"webui": f"/spaces/TEST/pages/{pid}"}}

        def fake_create_database(**kwargs):
            return {"id": "db-conf-1", "_links": {"webui": "/spaces/TEST/database/db-conf-1"}}

        def fake_get_page_by_id(pid, expand=None):
            return {"id": pid, "version": {"number": 1}}

        def fake_update_page(page_id, space_key, title, body, current_version, parent_id=None):
            with lock:
                updated_pages.append((page_id, title, body))
            return {"id": page_id}

        mock_client.create_page.side_effect = fake_create_page
        mock_client.create_database.side_effect = fake_create_database
        mock_client.get_page_by_id.side_effect = fake_get_page_by_id
        mock_client.update_page.side_effect = fake_update_page

        importer = ConfluenceImporter("https://example.atlassian.net", "u", "t", "TEST", page_workers=4)
        importer.client = mock_client
        mapping = importer.import_tree(root, parent_id="parent-0", overwrite=False)

        detail_pages = [t for _, t in created_pages if "詳細ページ一覧" in t]
        self.assertEqual(
            sorted(detail_pages),
            [
                "分割DB - 詳細ページ一覧 (1/5)",
                "分割DB - 詳細ページ一覧 (2/5)",
                "分割DB - 詳細ページ一覧 (3/5)",
                "分割DB - 詳細ページ一覧 (4/5)",
                "分割DB - 詳細ページ一覧 (5/5)",
            ],
        )
        detail_updates = [(pid, title, body) for pid, title, body in updated_pages if "詳細ページ一覧" in title]
        self.assertEqual(len(detail_updates), 5)
        # 1件目(Row0)は(1/5)、14件目(Row13)は(2/5)、27件目(Row26)は(3/5)へ紐付くこと
        self.assertNotEqual(mapping["r-sp-0"]["confluence_id"], mapping["r-sp-13"]["confluence_id"])
        self.assertNotEqual(mapping["r-sp-13"]["confluence_id"], mapping["r-sp-26"]["confluence_id"])
        self.assertIn("#row-r-sp-0", mapping["r-sp-0"]["url"])
        self.assertIn("#row-r-sp-44", mapping["r-sp-44"]["url"])

    def test_aggregated_detail_pages_parented_under_db_and_nested_children_per_chunk(self):
        """分割された集約ページはDB配下に配置され、各行の子要素もそれぞれ該当する分割集約ページ配下に配置されること。"""
        # 20件の本文ありDB行（15件/ページ上限により 10件 x 2ページ に分割される）
        rows = []
        for i in range(20):
            sub_child = PageNode(
                id=f"sub-{i}",
                title=f"SubPage-{i}",
                node_type="page",
                # DB定義を含めると非集約(rem_subs)扱いになり nested_children として独立ページ化される
                children=[PageNode(id=f"inner-db-{i}", title=f"InnerDB-{i}", node_type="database")],
            ) if i in (0, 15) else None
            rows.append(PageNode(
                id=f"r-ch-{i}",
                title=f"Row-{i}",
                node_type="database_row",
                properties={"名前": {"type": "title", "value": f"Row-{i}"}},
                blocks=[{"id": f"b-{i}", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": f"body {i}"}]}}],
                children=[sub_child] if sub_child else [],
            ))
        db = PageNode(
            id="db-chunk-parent",
            title="分割親DB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}}},
            children=rows,
        )
        root = PageNode(id="root-cp", title="Root", node_type="page", children=[db])

        created_pages = {}
        updated_parents = {}
        next_id = [300]

        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_space_id.return_value = "space-1"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None
        mock_client.get_database_views.return_value = [{"id": "v-1", "name": "すべてのデータ", "type": "table"}]
        mock_client.get_database_entries.return_value = []

        def fake_create_page(space_key, title, body, parent_id=None):
            next_id[0] += 1
            pid = str(next_id[0])
            created_pages[title] = (pid, parent_id)
            return {"id": pid, "_links": {"webui": f"/spaces/TEST/pages/{pid}"}}

        mock_client.create_page.side_effect = fake_create_page
        mock_client.create_database.return_value = {"id": "db-conf-999", "_links": {"webui": "/spaces/TEST/database/db-conf-999"}}
        mock_client.get_page_by_id.return_value = {"id": "301", "version": {"number": 1}}

        def fake_update(page_id, space_key, title, body, current_version, parent_id=None):
            if "詳細ページ一覧" in title:
                updated_parents[title] = parent_id
            return {"id": page_id}

        mock_client.update_page.side_effect = fake_update

        importer = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="user",
            token="tok",
            space_key="TEST",
            page_workers=1,
            aggregate_row_subpages=True,
        )
        importer.client = mock_client
        importer.import_tree(root, overwrite=False)

        agg1_id = created_pages["分割親DB - 詳細ページ一覧 (1/2)"][0]
        agg2_id = created_pages["分割親DB - 詳細ページ一覧 (2/2)"][0]

        # 1. 各集約ページは Pass 2 で DB (db-conf-999) の子要素に再配置されること
        self.assertEqual(updated_parents["分割親DB - 詳細ページ一覧 (1/2)"], "db-conf-999")
        self.assertEqual(updated_parents["分割親DB - 詳細ページ一覧 (2/2)"], "db-conf-999")

        # 2. Row-0 配下の子ページは (1/2)、Row-15 配下の子ページは (2/2) の配下に作成されること
        self.assertEqual(created_pages["SubPage-0"][1], agg1_id)
        self.assertEqual(created_pages["SubPage-15"][1], agg2_id)

    def test_pass2_timeout_records_error_and_leaves_checkpoint_resumable(self):
        """Pass 2 の集約子ページ更新でタイムアウト等が起きた場合、エラー記録されチェックポイントが完了にならず再開可能であること。"""
        import tempfile
        from src.checkpoint import MigrationCheckpoint
        from src.telemetry import SanitizedTelemetry

        row = PageNode(
            id="r-err-1",
            title="RowErr",
            node_type="database_row",
            properties={"名前": {"type": "title", "value": "RowErr"}},
            blocks=[{"id": "b-err-1", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "body"}]}}],
        )
        db = PageNode(
            id="db-err",
            title="エラーDB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}}},
            children=[row],
        )
        root = PageNode(id="root-err", title="Root", node_type="page", children=[db])

        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_space_id.return_value = "space-1"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None
        mock_client.get_database_views.return_value = [{"id": "v-1", "name": "すべてのデータ", "type": "table"}]
        mock_client.get_database_entries.return_value = []
        pid_counter = [200]

        def fake_create_page(space_key, title, body, parent_id=None):
            pid_counter[0] += 1
            pid = str(pid_counter[0])
            return {"id": pid, "_links": {"webui": f"/spaces/TEST/pages/{pid}"}}

        mock_client.create_page.side_effect = fake_create_page
        mock_client.create_database.return_value = {"id": "db-conf-err", "_links": {"webui": "/spaces/TEST/database/db-conf-err"}}
        mock_client.get_page_by_id.return_value = {"id": "202", "version": {"number": 1}}

        def fake_update(page_id, space_key, title, body, current_version, parent_id=None):
            if "詳細ページ一覧" in title:
                raise RuntimeError("Failed to update page due to request error: Read timed out")
            return {"id": page_id}

        mock_client.update_page.side_effect = fake_update

        with tempfile.TemporaryDirectory() as tmpdir:
            cp_path = os.path.join(tmpdir, "cp.json")
            cp = MigrationCheckpoint(cp_path)
            tel = SanitizedTelemetry()

            importer = ConfluenceImporter(
                "https://example.atlassian.net",
                "u",
                "t",
                "TEST",
                checkpoint=cp,
                telemetry=tel,
                page_workers=1,
            )
            importer.client = mock_client
            importer.import_tree(root, parent_id="parent-0", overwrite=False)

            self.assertEqual(len(importer.pass2_errors), 1)
            self.assertIn("詳細ページ一覧", importer.pass2_errors[0]["title"])
            self.assertEqual(len(tel.errors), 1)
            self.assertFalse(cp.is_pass2_done("db-err__details"))

    def test_pass2_aggregated_detail_move_http_400_warns_without_failing_batch(self):
        """Pass 2 の集約詳細ページの親DB移動が HTTP 400 で失敗しても、本文のみ更新して警告レポートに留めバッチを継続すること。"""
        import tempfile
        from src.checkpoint import MigrationCheckpoint
        from src.telemetry import SanitizedTelemetry

        row = PageNode(
            id="r-400-1",
            title="Row400",
            node_type="database_row",
            properties={"名前": {"type": "title", "value": "Row400"}},
            blocks=[{"id": "b-400-1", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "body"}]}}],
        )
        db = PageNode(
            id="db-400",
            title="巨大サブツリーDB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}}},
            children=[row],
        )
        root = PageNode(id="root-400", title="Root", node_type="page", children=[db])

        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_space_id.return_value = "space-1"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None
        mock_client.get_database_views.return_value = [{"id": "v-1", "name": "すべてのデータ", "type": "table"}]
        mock_client.get_database_entries.return_value = []
        mock_client.consume_last_parent_drop_warning.return_value = None
        pid_counter = [300]

        def fake_create_page(space_key, title, body, parent_id=None):
            pid_counter[0] += 1
            pid = str(pid_counter[0])
            return {"id": pid, "_links": {"webui": f"/spaces/TEST/pages/{pid}"}}

        mock_client.create_page.side_effect = fake_create_page
        mock_client.create_database.return_value = {"id": "db-conf-400", "_links": {"webui": "/spaces/TEST/database/db-conf-400"}}
        mock_client.get_page_by_id.return_value = {"id": "302", "version": {"number": 1}}

        update_calls = []

        def fake_update(page_id, space_key, title, body, current_version, parent_id=None):
            update_calls.append((title, parent_id))
            if "詳細ページ一覧" in title and parent_id is not None:
                raise RuntimeError("Failed to update page [巨大サブツリーDB - 詳細ページ一覧] (302): 400 - Subtree too large to move")
            return {"id": page_id}

        mock_client.update_page.side_effect = fake_update

        with tempfile.TemporaryDirectory() as tmpdir:
            cp = MigrationCheckpoint(os.path.join(tmpdir, "cp.json"))
            tel = SanitizedTelemetry()
            importer = ConfluenceImporter(
                "https://example.atlassian.net",
                "u",
                "t",
                "TEST",
                checkpoint=cp,
                telemetry=tel,
                page_workers=1,
            )
            importer.client = mock_client
            importer.import_tree(root, parent_id="parent-0", overwrite=False)

            self.assertEqual(importer.pass2_errors, [])
            self.assertEqual(tel.errors, [])
            self.assertTrue(any("HTTP 400" in w and "巨大サブツリーDB - 詳細ページ一覧" in w for w in tel.raw_warnings))
            self.assertTrue(cp.is_pass2_done("db-400__details"))
            agg_calls = [(t, p) for t, p in update_calls if "詳細ページ一覧" in t]
            self.assertEqual(agg_calls, [("巨大サブツリーDB - 詳細ページ一覧", "db-conf-400"), ("巨大サブツリーDB - 詳細ページ一覧", None)])

    def test_pass2_aggregated_detail_body_400_still_records_error(self):
        """parent_id なしの本文更新まで HTTP 400 で失敗する場合は通常どおり pass2_errors に記録すること。"""
        import tempfile
        from src.checkpoint import MigrationCheckpoint
        from src.telemetry import SanitizedTelemetry

        row = PageNode(
            id="r-400b-1",
            title="Row400b",
            node_type="database_row",
            properties={"名前": {"type": "title", "value": "Row400b"}},
            blocks=[{"id": "b-400b-1", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "plain_text": "body"}]}}],
        )
        db = PageNode(
            id="db-400b",
            title="本文エラーDB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}}},
            children=[row],
        )
        root = PageNode(id="root-400b", title="Root", node_type="page", children=[db])

        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_space_id.return_value = "space-1"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None
        mock_client.get_database_views.return_value = [{"id": "v-1", "name": "すべてのデータ", "type": "table"}]
        mock_client.get_database_entries.return_value = []
        mock_client.consume_last_parent_drop_warning.return_value = None
        pid_counter = [400]

        def fake_create_page(space_key, title, body, parent_id=None):
            pid_counter[0] += 1
            pid = str(pid_counter[0])
            return {"id": pid, "_links": {"webui": f"/spaces/TEST/pages/{pid}"}}

        mock_client.create_page.side_effect = fake_create_page
        mock_client.create_database.return_value = {"id": "db-conf-400b", "_links": {"webui": "/spaces/TEST/database/db-conf-400b"}}
        mock_client.get_page_by_id.return_value = {"id": "402", "version": {"number": 1}}

        def fake_update(page_id, space_key, title, body, current_version, parent_id=None):
            if "詳細ページ一覧" in title:
                raise RuntimeError("Failed to update page [本文エラーDB - 詳細ページ一覧] (402): 400 - Invalid body")
            return {"id": page_id}

        mock_client.update_page.side_effect = fake_update

        with tempfile.TemporaryDirectory() as tmpdir:
            cp = MigrationCheckpoint(os.path.join(tmpdir, "cp.json"))
            tel = SanitizedTelemetry()
            importer = ConfluenceImporter(
                "https://example.atlassian.net",
                "u",
                "t",
                "TEST",
                checkpoint=cp,
                telemetry=tel,
                page_workers=1,
            )
            importer.client = mock_client
            importer.import_tree(root, parent_id="parent-0", overwrite=False)

            self.assertEqual(len(importer.pass2_errors), 1)
            self.assertEqual(len(tel.errors), 1)
            self.assertFalse(cp.is_pass2_done("db-400b__details"))

    def test_aggregated_row_direct_links_resolve_to_detail_page_anchor(self):
        """集約子ページになっているDB行への単独ページリンク(link_to_page/mention/inline/relation)が集約詳細ページ+アンカーに接続されること"""
        conv = NotionToConfluenceConverter()
        row_id = "41d7be77-284d-8079-a310-e1733e48a15a"
        row_id_fallback = "51d7be77-284d-8079-a310-e1733e48a15b"
        conv.id_to_title_map = {
            row_id: "raw6",
            row_id_fallback: "raw7",
        }
        conv.migration_map = {
            row_id: {
                "confluence_id": "7143589",
                "title": "同じ名前 - 詳細ページ一覧",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/7143589#%5B20261119%5Draw6",
                "node_type": "database_row",
                "aggregated_page_title": "同じ名前 - 詳細ページ一覧",
                "aggregated_anchor": "raw6",
            },
            row_id_fallback: {
                "confluence_id": "7143589",
                "title": "raw7",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/7143589#raw7",
                "node_type": "database_row",
            },
        }
        conv.migration_map[row_id]["title"] = "raw6"

        page = PageNode(
            id="p-caller",
            title="参照元ページ",
            node_type="page",
            blocks=[
                {"type": "link_to_page", "link_to_page": {"type": "page_id", "page_id": row_id}},
                {"type": "link_to_page", "link_to_page": {"type": "page_id", "page_id": row_id_fallback}},
                {
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [
                            {
                                "type": "mention",
                                "plain_text": "@raw6",
                                "mention": {"type": "page", "page": {"id": row_id}},
                            },
                            {"type": "text", "text": {"content": " / "}, "plain_text": " / "},
                            {
                                "type": "text",
                                "text": {"content": "raw6へのリンク", "link": {"url": f"/{row_id.replace('-', '')}"}},
                                "plain_text": "raw6へのリンク",
                                "href": f"/{row_id.replace('-', '')}",
                            },
                        ]
                    },
                },
            ],
        )

        storage_xml = conv.generate_page_content(page)
        expected_anchor_link = (
            '<ac:link ac:anchor="raw6">'
            '<ri:page ri:content-title="同じ名前 - 詳細ページ一覧" />'
            '<ac:link-body>raw6</ac:link-body>'
            '</ac:link>'
        )
        self.assertIn(f"<p>{expected_anchor_link}</p>", storage_xml)
        self.assertIn(expected_anchor_link, storage_xml)
        self.assertIn(
            '<ac:link ac:anchor="raw6"><ri:page ri:content-title="同じ名前 - 詳細ページ一覧" /><ac:link-body>raw6へのリンク</ac:link-body></ac:link>',
            storage_xml,
        )
        self.assertIn(
            '<p><a href="https://example.atlassian.net/wiki/spaces/TEST/pages/7143589#raw7">raw7</a></p>',
            storage_xml,
        )
        self.assertNotIn('<ri:page ri:content-title="raw6" />', storage_xml)

        rel_html = conv.format_property_for_confluence({
            "type": "relation",
            "relations": [{"id": row_id, "text": "raw6"}],
        })
        self.assertEqual(rel_html, expected_anchor_link)

    def test_aggregated_anchor_url_preserves_hyphen_and_parentheses(self):
        """集約詳細ページの行アンカーURLでマイナス(-)やカッコ(())がエンコードされないこと"""
        db = PageNode(
            id="db-anchor-enc",
            title="アンカーDB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}}},
            children=[
                PageNode(
                    id="r-enc-1",
                    title="[20261126-1100]タスク (1)",
                    node_type="database_row",
                    blocks=[{"id": "b1", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "本文"}]}}],
                )
            ],
        )
        root = PageNode(id="root-enc", title="Root", node_type="page", children=[db])
        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_space_id.return_value = "space-1"
        mock_client.get_page_by_title.return_value = None
        mock_client.get_database_by_title.return_value = None
        mock_client.get_database_views.return_value = [{"id": "v-1", "name": "すべてのデータ", "type": "table"}]
        mock_client.get_database_entries.return_value = []
        created_seq = [0]

        def fake_create_page(space_key, title, body, parent_id=None):
            created_seq[0] += 1
            pid = f"p{created_seq[0]}"
            return {"id": pid, "_links": {"webui": f"/spaces/TEST/pages/{pid}"}}

        mock_client.create_page.side_effect = fake_create_page
        mock_client.create_database.return_value = {"id": "db-c1", "_links": {"webui": "/spaces/TEST/database/db-c1"}}
        mock_client.get_page_by_id.return_value = {"id": "p1", "version": {"number": 1}}

        importer = ConfluenceImporter("https://example.atlassian.net", "u", "t", "TEST", page_workers=1)
        importer.client = mock_client
        mapping = importer.import_tree(root, parent_id="parent-0", overwrite=False)

        row_url = mapping["r-enc-1"]["url"]
        expected_anchor = "row-r-enc-1"
        self.assertTrue(row_url.endswith(f"#{expected_anchor}"))
        self.assertEqual(mapping["r-enc-1"]["aggregated_anchor"], expected_anchor)
        self.assertNotIn("%2D", row_url)
        self.assertNotIn("%28", row_url)
        self.assertNotIn("%29", row_url)

        conv = NotionToConfluenceConverter()
        details_html = conv.generate_aggregated_database_details_html(
            db,
            "https://example.atlassian.net/wiki/spaces/TEST/database/db-c1",
            [(db.children[0], None)],
        )
        self.assertIn(
            f'<h2><ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">{expected_anchor}</ac:parameter></ac:structured-macro>[20261126-1100]タスク (1)</h2>',
            details_html,
        )

    def test_db_column_rich_text_and_url_resolve_aggregated_row_links(self):
        """DBの rich_text / text / url カラムに含まれる集約子ページ参照がアンカー付きリンクへ解決されること"""
        row_id = "11111111-2222-3333-4444-555555555566"
        row_nodash = "11111111222233334444555555555566"
        agg_url = "https://example.atlassian.net/wiki/spaces/S/pages/900#集約行A"
        migration_map = {
            row_id: {
                "title": "集約行A",
                "node_type": "database_row",
                "url": agg_url,
                "aggregated_page_title": "DB詳細（1）",
                "aggregated_anchor": "集約行A",
            }
        }
        conv = NotionToConfluenceConverter(id_to_title_map={row_id: "集約行A"})
        conv.migration_map = migration_map
        expected_anchor_link = (
            '<ac:link ac:anchor="集約行A">'
            '<ri:page ri:content-title="DB詳細（1）" />'
            '<ac:link-body>集約行A</ac:link-body>'
            '</ac:link>'
        )

        # 1. プロパティ描画: rich_text / text カラム内のページメンション・リンク
        rt_html = conv.format_property_for_confluence({
            "type": "text",
            "value": "参照: 集約行A",
            "rich_text": [
                {"type": "text", "text": {"content": "参照: "}, "plain_text": "参照: "},
                {"type": "mention", "mention": {"type": "page", "page": {"id": row_id}}, "plain_text": "集約行A"},
            ],
        })
        self.assertEqual(rt_html, f"参照: {expected_anchor_link}")

        # 2. プロパティ描画: url カラム内の Notion ページ URL
        url_html = conv.format_property_for_confluence({
            "type": "url",
            "value": f"https://www.notion.so/workspace/{row_nodash}",
        })
        self.assertEqual(url_html, expected_anchor_link)

        # 外部URLはそのままリンクになること
        ext_html = conv.format_property_for_confluence({
            "type": "url",
            "value": "https://example.com/docs",
        })
        self.assertEqual(ext_html, '<a href="https://example.com/docs">https://example.com/docs</a>')

        # 3. Native DB CSV: url カラム内の Notion ページ URL が集約詳細ページ#アンカーURLに解決されること
        csv_url = conv._format_prop_for_csv(
            {"type": "url", "value": f"https://www.notion.so/workspace/{row_nodash}"},
            "URL",
            "",
        )
        self.assertEqual(csv_url, agg_url)

    def test_html_extractor_preserves_rich_text_for_text_property_with_links(self):
        """HTMLのpropertiesテーブルのtext列にリンクがある場合、valueに加えてrich_textも保持されること"""
        from bs4 import BeautifulSoup
        from src.html_extractor import HtmlZipExtractor

        html_doc = """
        <table class="properties">
          <tbody>
            <tr class="property-row-text">
              <th>メモ</th>
              <td>関連: <a href="SubRow%2011111111222233334444555555555566.html">集約行A</a></td>
            </tr>
          </tbody>
        </table>
        """
        soup = BeautifulSoup(html_doc, "html.parser")
        extractor = HtmlZipExtractor.__new__(HtmlZipExtractor)
        props = extractor._extract_properties_from_table(soup.find("table"))
        self.assertIn("メモ", props)
        self.assertEqual(props["メモ"]["type"], "text")
        self.assertIn("集約行A", props["メモ"]["value"])
        self.assertIsInstance(props["メモ"].get("rich_text"), list)
        self.assertTrue(any(
            (((rt.get("text") or {}).get("link") or {}).get("url") or "").endswith("11111111222233334444555555555566.html")
            for rt in props["メモ"]["rich_text"]
        ))

    def test_verify_only_supports_aggregated_db_without_runtime_flags(self):
        """--verify-only 相当（_aggregated_mode未付与の抽出直後ツリー + checkpoint経由page_id_map）でも集約DB子行がFAILにならずネスト子ページが詳細ページ配下として検証されること"""
        from src.verifier import MigrationVerifier

        nested_sub = PageNode(
            id="sub-page-1",
            title="ネスト子ページ",
            node_type="page",
            blocks=[{"id": "sb1", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "sub body"}]}}],
        )
        rows = [
            PageNode(
                id=f"r-{i}",
                title=f"Row {i}",
                node_type="database_row",
                properties={"名前": {"type": "title", "value": f"Row {i}"}},
                blocks=[{"id": f"b-{i}", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": f"body {i}"}]}}],
                children=[nested_sub] if i == 0 else [],
            )
            for i in range(15)
        ]
        db_node = PageNode(
            id="db-verify-agg",
            title="集約検証DB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}}},
            children=rows,
        )
        root = PageNode(id="root-v-agg", title="Root", node_type="page", children=[db_node])

        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.auth = ("u", "t")
        mock_client.get_database_views.return_value = [{"id": "v1", "name": "すべてのデータ", "type": "table"}]
        mock_client.get_database_entries.return_value = [{"id": f"e-{i}"} for i in range(15)]
        mock_client.get_database_fields.return_value = [{"name": "名前", "type": "pageLink"}]
        mock_client.get_page_by_id.side_effect = lambda pid, expand=None: (
            {
                "id": "conf-root",
                "title": "Root",
                "ancestors": [{"id": "parent-0"}],
                "body": {"storage": {"value": "<p>root</p>"}, "view": {"value": "<p>root</p>"}},
            }
            if pid == "conf-root"
            else {
                "id": "conf-sub-1",
                "title": "ネスト子ページ",
                "ancestors": [{"id": "conf-agg-detail"}],
                "body": {"storage": {"value": "<p>sub body</p>"}, "view": {"value": "<p>sub body</p>"}},
            }
        )

        mock_db_res = MagicMock(ok=True)
        mock_db_res.json.return_value = {"id": "conf-db", "title": "集約検証DB", "parentId": "conf-root"}

        # checkpoint.get_migration_map() 相当（行ID自体は個別ページを持たない）
        page_id_map = {
            "root-v-agg": "conf-root",
            "db-verify-agg": "conf-db",
            "db-verify-agg__details": "conf-agg-detail",
            "sub-page-1": "conf-sub-1",
        }
        verifier = MigrationVerifier(mock_client, individual_db_child_threshold=10)
        with patch("src.verifier.requests.get", return_value=mock_db_res):
            results = verifier.verify_tree(root, page_id_map, expected_parent_id="parent-0")

        titles = [r["title"] for r in results]
        self.assertEqual(titles, ["Root", "集約検証DB", "ネスト子ページ"])
        for r in results:
            self.assertEqual(r["status"], "PASS", f"Unexpected non-PASS for {r['title']}: {r}")

    def test_split_aggregated_rows_evenly_splits_when_attachments_exceed_limit(self):
        """行数が15件以下でも添付画像が多い場合は添付数上限(80件)で集約ページを自動分割すること。"""
        from src.importer import split_aggregated_rows_evenly

        rows = [
            PageNode(
                id=f"r-att-{i}",
                title=f"RowAtt{i}",
                node_type="database_row",
                blocks=[{"type": "image", "_attachment_filename": f"img_{i}_{j}.png"} for j in range(40)],
            )
            for i in range(5)
        ]
        chunks = split_aggregated_rows_evenly(rows)
        self.assertEqual([len(c) for c in chunks], [2, 2, 1])

    def test_update_page_scales_timeout_for_many_attachments_and_retries_409_after_timeout(self):
        """添付多数のページ更新ではタイムアウトが延長され、タイムアウト後の409でも最新version再取得で成功すること。"""
        import requests as req_lib
        from src.importer import ConfluenceClient

        client = ConfluenceClient("https://example.atlassian.net/wiki", "u", "t")
        heavy_body = "".join(f'<ac:image><ri:attachment ri:filename="a{i}.png" /></ac:image>' for i in range(400))

        put_timeouts = []
        put_versions = []
        attempt_counter = [0]

        def fake_put(url, json=None, auth=None, headers=None, timeout=None):
            attempt_counter[0] += 1
            put_timeouts.append(timeout)
            put_versions.append(json["version"]["number"])
            if attempt_counter[0] == 1:
                raise req_lib.exceptions.ReadTimeout("timed out")
            if attempt_counter[0] == 2:
                r409 = MagicMock(status_code=409, text="version conflict")
                return r409
            r200 = MagicMock(status_code=200)
            r200.json.return_value = {"id": "p-heavy", "version": {"number": json["version"]["number"]}}
            return r200

        with patch("src.importer.requests.put", side_effect=fake_put), \
             patch.object(client, "get_page_by_id", side_effect=[{"id": "p-heavy", "version": {"number": 2}}, {"id": "p-heavy", "version": {"number": 3}}]), \
             patch("src.importer.time.sleep"):
            res = client.update_page("p-heavy", "TEST", "Heavy Page", heavy_body, current_version=1)

        self.assertEqual(res["id"], "p-heavy")
        self.assertTrue(all(t >= 200 for t in put_timeouts))
        self.assertEqual(put_versions, [2, 3, 4])

    def test_split_database_csv_for_cell_limit_7500(self):
        """行数が500件以下でも総セル数(rows*cols)が7500を超える場合は自動分割されること。"""
        from src.importer import _split_database_csv_for_row_limit, MAX_CONFLUENCE_DB_CREATE_CELLS

        self.assertEqual(MAX_CONFLUENCE_DB_CREATE_CELLS, 7500)
        cols = ["operation_type", "entry_index"] + [f"c{i}" for i in range(48)]  # 計50列
        header = ",".join(cols)
        data_rows = [",".join(["add", str(r)] + ["1"] * 48) for r in range(330)]
        csv_body = "\n".join(["<fields>", "</fields>", "<data>", header] + data_rows + ["</data>"]) + "\n"

        head_csv, rem_csv, total_rows = _split_database_csv_for_row_limit(csv_body)
        self.assertEqual(total_rows, 330)
        head_lines = head_csv.splitlines()
        head_data = head_lines[head_lines.index("<data>") + 2 : head_lines.index("</data>")]
        rem_lines = rem_csv.splitlines()
        self.assertEqual(len(head_data), 150)  # 7500 // 50 = 150
        self.assertEqual(len(rem_lines) - 1, 180)  # 330 - 150 = 180

        # max_cells をカスタム指定した場合はその値で分割され、0指定時は行数上限のみで判定されること
        head_3000, rem_3000, _ = _split_database_csv_for_row_limit(csv_body, max_cells=3000)
        h3000_lines = head_3000.splitlines()
        self.assertEqual(len(h3000_lines[h3000_lines.index("<data>") + 2 : h3000_lines.index("</data>")]), 60)  # 3000 // 50
        self.assertEqual(len(rem_3000.splitlines()) - 1, 270)

        head_unlimited, rem_unlimited, _ = _split_database_csv_for_row_limit(csv_body, max_cells=0)
        self.assertEqual(rem_unlimited, "")
        self.assertEqual(head_unlimited, csv_body)

    def test_db_with_header_metadata_creates_wrapper_page_with_embed(self):
        """DBにアイコン・カバー・説明がある場合、ラッパーページを作成して設定を反映し、その配下にDBを作成して本文に埋め込むこと。"""
        with patch("src.importer.ConfluenceClient") as mock_cli_cls:
            cli = mock_cli_cls.return_value
            cli.web_url = "https://example.atlassian.net/wiki"
            cli.base_url = "https://example.atlassian.net/wiki"
            cli.get_space_id.return_value = "sp-1"
            cli.get_page_by_title.return_value = None
            cli.get_database_by_title.return_value = None
            cli.get_database_entries.return_value = []
            cli.get_database_views.return_value = [{"id": "v1", "name": "すべて", "type": "table"}]
            cli.create_page.return_value = {
                "id": "wrap-100",
                "_links": {"webui": "/spaces/TEST/pages/wrap-100"},
            }
            cli.get_page_by_id.return_value = {"id": "wrap-100", "version": {"number": 1}}
            cli.create_database.return_value = {
                "id": "db-200",
                "_links": {"webui": "/spaces/TEST/database/db-200"},
            }
            cli.update_page.return_value = {
                "id": "wrap-100",
                "_links": {"webui": "/spaces/TEST/pages/wrap-100"},
            }
            cli.upload_attachment.return_value = {"id": "att-cover-1", "extensions": {"fileId": "file-cover-1"}}

            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u@example.com",
                token="tok",
                space_key="TEST",
            )
            db_node = PageNode(
                id="dddd0000-0000-0000-0000-000000000001",
                title="MetaDB",
                node_type="database",
                icon="🚀",
                cover={"type": "file", "_local_bytes": b"fakepng", "_filename": "cover.png"},
                properties={
                    "schema": {"Name": {"type": "title"}},
                    "_db_has_explicit_icon": True,
                    "_db_description": "DBの説明文",
                },
                children=[
                    PageNode(
                        id="rrrr0000-0000-0000-0000-000000000001",
                        title="Row 1",
                        node_type="database_row",
                        properties={"Name": {"type": "title", "value": "Row 1"}},
                    )
                ],
            )
            res_map = imp.import_tree(db_node, parent_id="root-1", overwrite=True)

            # ラッパーページが元の親(root-1)配下に作成され、アイコン・カバー・説明+DB埋め込みが設定される
            cli.create_page.assert_called_once()
            self.assertEqual(cli.create_page.call_args.kwargs["title"], "MetaDB")
            self.assertEqual(cli.create_page.call_args.kwargs["parent_id"], "root-1")
            cli.set_page_emoji.assert_called_once_with("wrap-100", "🚀")
            cli.set_page_cover.assert_called_once()

            # DB本体はラッパーページ(wrap-100)配下に作成される
            cli.create_database.assert_called_once()
            self.assertEqual(cli.create_database.call_args.kwargs["parent_id"], "wrap-100")
            self.assertEqual(cli.create_database.call_args.kwargs["title"], "MetaDB (DB)")

            # ラッパーページ本文に説明文と標準DB埋め込みマクロ(native-embed:database)が含まれる
            cli.update_page.assert_called()
            updated_body = cli.update_page.call_args.kwargs["body"]
            self.assertIn("DBの説明文", updated_body)
            self.assertIn('ac:name="native-embed:database"', updated_body)
            self.assertIn("/spaces/TEST/database/db-200", updated_body)
            self.assertEqual(res_map[db_node.id]["wrapper_page_id"], "wrap-100")

    def test_step3_verifier_handles_db_wrapper_and_aggregated_nested_db(self):
        """Step 3検証でDBラッパーページ配下のDB親判定、およびaggregate方式DB行配下のネストDBの親判定がPASSすること。"""
        from src.verifier import MigrationVerifier

        nested_db = PageNode(
            id="db-nested-1",
            title="NestedDB",
            node_type="database",
            properties={"schema": {"Name": {"type": "title"}}},
            children=[],
        )
        row1 = PageNode(
            id="row-1",
            title="Row 1",
            node_type="database_row",
            properties={"Name": {"type": "title", "value": "Row 1"}},
            children=[nested_db],
        )
        parent_db = PageNode(
            id="db-parent-1",
            title="ParentDB",
            node_type="database",
            properties={"schema": {"Name": {"type": "title"}}},
            children=[row1],
        )
        page_id_map = {
            "db-parent-1__wrapper": "wrap-100",
            "db-parent-1": "db-200",
            "db-parent-1__details__1": "det-301",
            "db-parent-1__details__2": "det-302",
            "db-nested-1": "db-400",
        }

        cli = MagicMock()
        cli.base_url = "https://example.atlassian.net/wiki"
        cli.get_page_by_id.return_value = {
            "id": "wrap-100",
            "title": "ParentDB",
            "ancestors": [{"id": "root-1"}],
            "body": {"storage": {"value": "<p>desc</p>"}, "view": {"value": "<p>desc</p>"}},
        }
        cli.get_database_views.return_value = [{"id": "v1", "name": "すべてのデータ", "type": "table"}]

        def fake_req_get(url, auth=None, timeout=None):
            if url.endswith("/api/v2/databases/db-200"):
                return MagicMock(ok=True, status_code=200, json=lambda: {"id": "db-200", "title": "ParentDB (DB)", "parentId": "wrap-100"})
            if url.endswith("/api/v2/databases/db-400"):
                return MagicMock(ok=True, status_code=200, json=lambda: {"id": "db-400", "title": "NestedDB", "parentId": "det-302"})
            return MagicMock(ok=False, status_code=404)

        verifier = MigrationVerifier(cli)
        with patch("src.verifier.requests.get", side_effect=fake_req_get):
            results = verifier.verify_tree(parent_db, page_id_map, expected_parent_id="root-1")

        self.assertEqual(len(results), 3)
        for r in results:
            self.assertNotEqual(r["status"], "FAIL", f"Unexpected FAIL: {r}")
            self.assertEqual(r["issues"], [])

    def test_aggregated_child_page_nested_db_placed_under_wrapper_page(self):
        """aggregate方式の集約ページの子ページ配下にあるDB（ヘッダメタデータあり）がDBラッパーページ配下に作成・検証されること。"""
        from src.verifier import MigrationVerifier

        child_db = PageNode(
            id="db-child-0000-0000-0000-000000000002",
            title="ChildMetaDB",
            node_type="database",
            icon="📊",
            properties={
                "schema": {"Name": {"type": "title"}},
                "_db_has_explicit_icon": True,
                "_db_description": "子DBの説明",
            },
            children=[
                PageNode(
                    id="row-child-0000-0000-0000-000000000001",
                    title="ChildRow",
                    node_type="database_row",
                    properties={"Name": {"type": "title", "value": "ChildRow"}},
                )
            ],
        )
        child_page = PageNode(
            id="page-sub-0000-0000-0000-000000000001",
            title="RowChildPage",
            node_type="page",
            blocks=[{"type": "paragraph", "text": "Subpage body"}],
            children=[child_db],
        )
        parent_row = PageNode(
            id="row-parent-0000-0000-0000-000000000001",
            title="ParentRow",
            node_type="database_row",
            properties={"Name": {"type": "title", "value": "ParentRow"}},
            blocks=[{"type": "paragraph", "text": "Parent row body"}],
            children=[child_page],
        )
        parent_db = PageNode(
            id="db-parent-0000-0000-0000-000000000001",
            title="ParentAggDB",
            node_type="database",
            properties={"schema": {"Name": {"type": "title"}}},
            children=[parent_row],
        )

        created_pages = {}
        created_dbs = {}
        seq = {"n": 100}

        def fake_create_page(space_key, title, body, parent_id=None):
            seq["n"] += 1
            pid = f"page-{seq['n']}"
            created_pages[pid] = {"id": pid, "title": title, "parent_id": parent_id, "body": body}
            return {"id": pid, "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"}}

        def fake_update_page(page_id, space_key, title, body, current_version, parent_id=None):
            if page_id in created_pages:
                created_pages[page_id]["title"] = title
                created_pages[page_id]["body"] = body
                if parent_id is not None:
                    created_pages[page_id]["parent_id"] = parent_id
            return {"id": page_id, "_links": {"webui": f"/spaces/{space_key}/pages/{page_id}"}}

        def fake_create_database(space_id, title, parent_id=None, csv_body=""):
            seq["n"] += 1
            did = f"db-{seq['n']}"
            created_dbs[did] = {"id": did, "title": title, "parent_id": parent_id}
            return {"id": did, "_links": {"webui": f"/spaces/TEST/database/{did}"}}

        with patch("src.importer.ConfluenceClient") as mock_cli_cls:
            cli = mock_cli_cls.return_value
            cli.web_url = "https://example.atlassian.net/wiki"
            cli.base_url = "https://example.atlassian.net/wiki"
            cli.get_space_id.return_value = "sp-1"
            cli.get_page_by_title.return_value = None
            cli.get_database_by_title.return_value = None
            cli.get_database_entries.return_value = []
            cli.get_database_views.return_value = [{"id": "v1", "name": "すべてのデータ", "type": "table"}]
            cli.create_page.side_effect = fake_create_page
            cli.update_page.side_effect = fake_update_page
            cli.create_database.side_effect = fake_create_database
            cli.get_page_by_id.side_effect = lambda pid, expand=None: (
                {"id": pid, "version": {"number": 1}} if pid in created_pages else None
            )

            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u@example.com",
                token="tok",
                space_key="TEST",
            )
            res_map = imp.import_tree(parent_db, parent_id="root-1", overwrite=True)

        child_db_id = res_map[child_db.id]["confluence_id"]
        child_wrapper_id = res_map[child_db.id]["wrapper_page_id"]
        child_page_id = res_map[child_page.id]["confluence_id"]
        agg_detail_id = res_map[parent_db.id]["aggregated_detail_page_id"]

        # 集約ページの子ページは集約詳細ページ配下、ラッパーページはその子ページ配下、子DBはラッパーページ配下
        self.assertEqual(created_pages[child_page_id]["parent_id"], agg_detail_id)
        self.assertEqual(created_pages[child_wrapper_id]["parent_id"], child_page_id)
        self.assertEqual(created_dbs[child_db_id]["parent_id"], child_wrapper_id)

        # Step 3 検証でも同一マップで PASS すること
        page_id_map = {nid: info["confluence_id"] for nid, info in res_map.items() if info.get("confluence_id")}
        v_cli = MagicMock()
        v_cli.base_url = "https://example.atlassian.net/wiki"
        v_cli.get_page_by_id.side_effect = lambda pid, expand=None: {
            "id": pid,
            "title": created_pages[pid]["title"],
            "ancestors": [{"id": created_pages[pid]["parent_id"]}],
            "body": {"storage": {"value": "<p>ok</p>"}, "view": {"value": "<p>ok</p>"}},
        }
        v_cli.get_database_views.return_value = [{"id": "v1", "name": "すべてのデータ", "type": "table"}]

        def fake_req_get(url, auth=None, timeout=None):
            for did, dinfo in created_dbs.items():
                if url.endswith(f"/api/v2/databases/{did}"):
                    return MagicMock(
                        ok=True,
                        status_code=200,
                        json=lambda di=dinfo: {"id": di["id"], "title": di["title"], "parentId": di["parent_id"]},
                    )
            return MagicMock(ok=False, status_code=404)

        verifier = MigrationVerifier(v_cli)
        with patch("src.verifier.requests.get", side_effect=fake_req_get):
            results = verifier.verify_tree(parent_db, page_id_map, expected_parent_id="root-1")

        self.assertTrue(len(results) >= 4)
        for r in results:
            self.assertNotEqual(r["status"], "FAIL", f"Unexpected FAIL: {r}")
            self.assertEqual(r["issues"], [])

    def test_sibling_reorder_uses_db_wrapper_page_instead_of_db_id(self):
        """兄弟ノード並び替え時に、DB本体IDではなくDBラッパーページIDを対象にして親階層を破壊しないこと。"""
        sib1 = PageNode(
            id="page-sib-1",
            title="Sibling1",
            node_type="page",
            blocks=[{"type": "paragraph", "text": "s1"}],
            children=[],
        )
        child_db = PageNode(
            id="db-wrapped-sib",
            title="WrappedSiblingDB",
            node_type="database",
            icon="📌",
            properties={
                "schema": {"Name": {"type": "title"}},
                "_db_has_explicit_icon": True,
            },
            children=[
                PageNode(
                    id="row-w-1",
                    title="WRow1",
                    node_type="database_row",
                    properties={"Name": {"type": "title", "value": "WRow1"}},
                )
            ],
        )
        sib2 = PageNode(
            id="page-sib-2",
            title="Sibling2",
            node_type="page",
            blocks=[{"type": "paragraph", "text": "s2"}],
            children=[],
        )
        parent_page = PageNode(
            id="page-parent-reorder",
            title="ParentForReorder",
            node_type="page",
            blocks=[{"type": "paragraph", "text": "p"}],
            children=[sib1, child_db, sib2],
        )

        seq = {"n": 200}
        move_calls = []

        def fake_create_page(space_key, title, body, parent_id=None):
            seq["n"] += 1
            pid = f"p-{seq['n']}"
            return {"id": pid, "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"}}

        def fake_create_database(space_id, title, parent_id=None, csv_body=""):
            seq["n"] += 1
            did = f"d-{seq['n']}"
            return {"id": did, "_links": {"webui": f"/spaces/TEST/database/{did}"}}

        def fake_move_page_position(page_id, position, target_id):
            move_calls.append((page_id, position, target_id))
            return True

        with patch("src.importer.ConfluenceClient") as mock_cli_cls:
            cli = mock_cli_cls.return_value
            cli.web_url = "https://example.atlassian.net/wiki"
            cli.base_url = "https://example.atlassian.net/wiki"
            cli.get_space_id.return_value = "sp-1"
            cli.get_page_by_title.return_value = None
            cli.get_database_by_title.return_value = None
            cli.get_database_entries.return_value = []
            cli.get_database_views.return_value = [{"id": "v1", "name": "すべてのデータ", "type": "table"}]
            cli.create_page.side_effect = fake_create_page
            cli.create_database.side_effect = fake_create_database
            cli.get_page_by_id.return_value = {"id": "dummy", "version": {"number": 1}}
            cli.update_page.return_value = {"id": "dummy", "_links": {"webui": "/spaces/TEST/pages/dummy"}}
            cli.move_page_position.side_effect = fake_move_page_position

            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u@example.com",
                token="tok",
                space_key="TEST",
            )
            res_map = imp.import_tree(parent_page, parent_id="root-1", overwrite=True)

        sib1_cid = res_map[sib1.id]["confluence_id"]
        sib2_cid = res_map[sib2.id]["confluence_id"]
        wrap_cid = res_map[child_db.id]["wrapper_page_id"]
        db_cid = res_map[child_db.id]["confluence_id"]

        self.assertEqual(
            move_calls,
            [
                (wrap_cid, "after", sib1_cid),
                (sib2_cid, "after", wrap_cid),
            ],
        )
        for pid, _, tid in move_calls:
            self.assertNotEqual(pid, db_cid)
            self.assertNotEqual(tid, db_cid)

    def test_large_db_overflow_csv_attached_to_wrapper_page_when_present(self):
        """カバーページ(DBラッパーページ)がある場合、大規模DBの分割CSVは親ページではなくラッパーページに添付・追記されること。"""
        rows = [
            PageNode(
                id=f"row-ovf-{i}",
                title=f"Row {i}",
                node_type="database_row",
                properties={"Name": {"type": "title", "value": f"Row {i}"}},
            )
            for i in range(1, 502)
        ]
        db_node = PageNode(
            id="db-large-wrap-1",
            title="LargeMetaDB",
            node_type="database",
            icon="📦",
            properties={
                "schema": {"Name": {"type": "title"}},
                "_db_has_explicit_icon": True,
                "_db_description": "大規模DB",
            },
            children=rows,
        )

        page_bodies = {}
        upload_calls = []

        def fake_create_page(space_key, title, body, parent_id=None):
            pid = "wrap-large-1"
            page_bodies[pid] = {"title": title, "body": body, "version": 1, "parent_id": parent_id}
            return {"id": pid, "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"}}

        def fake_get_page_by_id(page_id, expand=None):
            if page_id in page_bodies:
                p = page_bodies[page_id]
                return {
                    "id": page_id,
                    "title": p["title"],
                    "version": {"number": p["version"]},
                    "body": {"storage": {"value": p["body"]}},
                    "space": {"key": "TEST"},
                }
            return None

        def fake_update_page(page_id, space_key, title, body, current_version, parent_id=None):
            page_bodies[page_id] = {
                "title": title,
                "body": body,
                "version": current_version + 1,
                "parent_id": parent_id,
            }
            return {"id": page_id, "_links": {"webui": f"/spaces/{space_key}/pages/{page_id}"}}

        def fake_upload_attachment(page_id, filename, data_bytes, mime_type="application/octet-stream"):
            upload_calls.append((page_id, filename, mime_type))
            return {"id": "att-csv-1"}

        with patch("src.importer.ConfluenceClient") as mock_cli_cls:
            cli = mock_cli_cls.return_value
            cli.web_url = "https://example.atlassian.net/wiki"
            cli.base_url = "https://example.atlassian.net/wiki"
            cli.get_space_id.return_value = "sp-1"
            cli.get_page_by_title.return_value = None
            cli.get_database_by_title.return_value = None
            cli.get_database_entries.return_value = []
            cli.get_database_views.return_value = [{"id": "v1", "name": "すべてのデータ", "type": "table"}]
            cli.create_page.side_effect = fake_create_page
            cli.get_page_by_id.side_effect = fake_get_page_by_id
            cli.update_page.side_effect = fake_update_page
            cli.upload_attachment.side_effect = fake_upload_attachment
            cli.create_database.return_value = {
                "id": "db-large-1",
                "_links": {"webui": "/spaces/TEST/database/db-large-1"},
            }

            imp = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u@example.com",
                token="tok",
                space_key="TEST",
            )
            imp.import_tree(db_node, parent_id="root-parent-99", overwrite=True)

        self.assertEqual(len(upload_calls), 1)
        self.assertEqual(upload_calls[0][0], "wrap-large-1")
        self.assertIn("LargeMetaDB (DB)_webui_import_remaining_1rows.csv", upload_calls[0][1])
        self.assertIn("LargeMetaDB (DB)_webui_import_remaining_1rows.csv", page_bodies["wrap-large-1"]["body"])
        self.assertIn("native-embed:database", page_bodies["wrap-large-1"]["body"])


if __name__ == "__main__":
    unittest.main()
