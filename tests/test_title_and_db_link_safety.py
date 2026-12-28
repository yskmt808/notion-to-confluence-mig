import os
import tempfile
import unittest
import zipfile
from unittest.mock import MagicMock, patch

from src.extractor import PageNode
from src.converter import NotionToConfluenceConverter
from src.importer import ConfluenceImporter, ConfluenceClient
from storage_xml_helper import assert_valid_storage_xml


class TestTitleAndDbLinkSafety(unittest.TestCase):
    def test_resolve_unique_page_title_truncates_long_titles(self):
        """255文字を超える長いタイトルが安全に切り詰められ、重複サフィックス付与後も255文字以内に収まることを検証"""
        mock_client = MagicMock(spec=ConfluenceClient)
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_page_by_title.return_value = None

        importer = ConfluenceImporter(
            url="https://example.atlassian.net",
            username="test@example.com",
            token="dummy-token",
            space_key="TEST",
        )
        importer.client = mock_client

        long_title = "A" * 300
        assigned_title, existing = importer._resolve_unique_page_title(
            base_title=long_title,
            notion_node_id="node-1",
        )
        self.assertLessEqual(len(assigned_title), 245)
        self.assertTrue(assigned_title.endswith("..."))

        # 重複発生時のサフィックス付与テスト
        mock_client.get_page_by_title.side_effect = lambda space_key, title: {"id": "123"} if title == assigned_title else None
        assigned_title2, _ = importer._resolve_unique_page_title(
            base_title=long_title,
            notion_node_id="node-2",
            allow_existing_overwrite=False,
        )
        self.assertLessEqual(len(assigned_title2), 255)
        self.assertIn(" (2)", assigned_title2)

    def test_client_truncates_title_safely(self):
        """ConfluenceClient の各API呼び出しがタイトルを255文字以下にクリップすることを検証"""
        client = ConfluenceClient(
            base_url="https://example.atlassian.net",
            username="test@example.com",
            token="dummy",
        )
        long_title = "X" * 300

        with patch("requests.post") as mock_post:
            mock_res = MagicMock()
            mock_res.status_code = 200
            mock_res.json.return_value = {"id": "page-123"}
            mock_post.return_value = mock_res

            client.create_page("TEST", long_title, "<p>body</p>")
            payload = mock_post.call_args[1]["json"]
            self.assertLessEqual(len(payload["title"]), 255)
            self.assertTrue(payload["title"].endswith("..."))

    def test_database_csv_safeguards_page_link_column(self):
        """confluence-page-link 列にURL以外の文字列タイトルが混入せず、安全に空文字になることを検証"""
        conv = NotionToConfluenceConverter()
        db_node = PageNode(
            id="db-1",
            title="テストDB",
            node_type="database",
            properties={"schema": {"名前": {"type": "title"}}},
            children=[
                PageNode(
                    id="row-1",
                    title="長いタイトル" * 10,
                    node_type="database_row",
                    properties={"名前": {"type": "title", "value": "行タイトル1"}},
                ),
                PageNode(
                    id="row-2",
                    title="正常な行",
                    node_type="database_row",
                    properties={"名前": {"type": "title", "value": "行タイトル2"}},
                ),
            ],
        )

        # row-1 はページ作成失敗等で link が無く、row-2 のみ有効なURLが存在する場合
        page_link_map = {
            "row-2": "https://example.atlassian.net/wiki/spaces/TEST/pages/99999",
        }

        csv_str = conv.generate_database_csv(db_node, page_link_map)
        lines = csv_str.splitlines()
        data_start = lines.index("<data>")

        # ヘッダー: 名前 (confluence-page-link)
        row1_data = lines[data_start + 2]
        row2_data = lines[data_start + 3]

        # row-1 のリンク列は空文字列であること（タイトルが混入していないこと）
        self.assertTrue(row1_data == '""' or row1_data.startswith('"",'), f"Expected empty page-link but got: {row1_data}")
        # row-2 のリンク列は有効なURLであること
        self.assertIn("https://example.atlassian.net/wiki/spaces/TEST/pages/99999", row2_data)

    def test_database_csv_normalizes_newlines_in_cells(self):
        """CSVカラム値に含まれる改行文字が半角スペースに正規化され、<data>セクションが厳格に1行1レコードを維持することを検証"""
        conv = NotionToConfluenceConverter()
        multiline_desc = "一行目\n二行目\r\n三行目"
        db_node = PageNode(
            id="db-2",
            title="改行テストDB",
            node_type="database",
            properties={
                "schema": {
                    "タスク名": {"type": "title"},
                    "詳細説明": {"type": "rich_text"},
                }
            },
            children=[
                PageNode(
                    id="row-1",
                    title="タスク1\nタイトル改行",
                    node_type="database_row",
                    properties={
                        "タスク名": {"type": "title", "value": "タスク1\nタイトル改行"},
                        "詳細説明": {"type": "rich_text", "value": multiline_desc},
                    },
                )
            ],
        )

        csv_str = conv.generate_database_csv(db_node, {"row-1": "https://example.atlassian.net/wiki/spaces/TEST/pages/1001"})
        lines = csv_str.splitlines()

        data_start = lines.index("<data>")
        data_end = lines.index("</data>")

        # <data> の直後はヘッダー行、その次がレコード行、その次が </data> となり、ちょうど2行であること
        data_content_lines = lines[data_start + 1 : data_end]
        self.assertEqual(len(data_content_lines), 2, f"<data> should only have header and 1 row line, got: {data_content_lines}")

        record_line = data_content_lines[1]
        self.assertNotIn("\n", record_line)
        self.assertNotIn("\r", record_line)
        self.assertIn("一行目 二行目 三行目", record_line)

    def test_html_extractor_handles_newlines_in_csv_values(self):
        """HTMLエクスポート内のCSVでカラム値に改行がある場合、text型として識別されファイル名マッチも成功することを検証"""
        import tempfile
        import zipfile
        from src.html_extractor import HtmlZipExtractor

        # 改行を含むタスク名および複数行説明のCSV
        csv_content = """名前,説明,ステータス
"タスクA\n改行付き","これは\n複数行の\n詳細です",進行中
"""
        # Notionエクスポートではファイル名中の改行が半角スペースに置換される
        child_html_content = "<html><head><title>タスクA 改行付き</title></head><body><div class='page-body'><p>本文</p></div></body></html>"
        db_html_content = "<html><head><title>テストDB</title></head><body></body></html>"

        tf = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tf_path = tf.name
        tf.close()

        import os
        try:
            with zipfile.ZipFile(tf_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("テストDB 00000000000000000000000000000001.csv", csv_content.encode("utf-8-sig"))
                zf.writestr("テストDB 00000000000000000000000000000001.html", db_html_content.encode("utf-8"))
                zf.writestr("テストDB/タスクA 改行付き aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.html", child_html_content.encode("utf-8"))

            extractor = HtmlZipExtractor(tf_path)
            root = extractor.extract_tree()
            self.assertEqual(len(root.children), 1)
            db_row = root.children[0]

            # 改行がスペースに正規化されてタイトルに設定されていること
            self.assertEqual(db_row.title, "タスクA 改行付き")
            # HTMLファイルがマッチしてIDが取得できていること
            self.assertEqual(db_row.id, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
            # 説明プロパティが select ではなく text として分類されていること
            self.assertEqual(db_row.properties["説明"]["type"], "text")
            self.assertIn("\n", db_row.properties["説明"]["value"])
        finally:
            if os.path.exists(tf_path):
                os.remove(tf_path)

    def test_verifier_accepts_truncated_titles(self):
        """240文字を超えてConfluence側で切り詰められたタイトルが検証でFAILにならずPASSすることの検証"""
        from src.verifier import MigrationVerifier
        from src.extractor import PageNode

        mock_client = MagicMock()
        # 250文字の長いタイトル
        long_title = "長いタイトル" * 40
        truncated_title = long_title[:237] + "..."
        mock_client.get_page_by_id.return_value = {
            "id": "12345",
            "title": truncated_title,
            "body": {"storage": {"value": "<p>Content</p>"}, "view": {"value": "<p>Content</p>"}},
            "ancestors": [],
        }

        verifier = MigrationVerifier(mock_client)
        node = PageNode(id="node-long", title=long_title, node_type="page", blocks=[])
        res = verifier.verify_page_node(node, confluence_page_id="12345")
        self.assertEqual(res["status"], "PASS")
        self.assertNotIn("Title mismatch", str(res["issues"]))

    def test_database_title_truncated_to_59_chars_with_suffix_and_verifier(self):
        """DBタイトルは60文字未満（最大59文字）へ切り詰められ、重複時サフィックスも59文字以内に収まり検証もPASSすること"""
        from src.importer import ConfluenceImporter
        from src.verifier import MigrationVerifier

        importer = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="user",
            token="token",
            space_key="TEST",
            page_workers=1,
        )
        importer.client = MagicMock()
        importer.client.get_page_by_title.return_value = None
        importer.client.get_database_by_title.return_value = None

        long_db_title = "あ" * 70
        t1, _ = importer._resolve_unique_page_title(long_db_title, "db-1", allow_existing_overwrite=False, is_database=True)
        self.assertEqual(len(t1), 59)
        self.assertTrue(t1.endswith("..."))
        importer._reserved_titles.add(t1)

        # 同名競合時の " (2)" サフィックスも欠落せず合計59文字以内に収まること
        t2, _ = importer._resolve_unique_page_title(long_db_title, "db-2", allow_existing_overwrite=False, is_database=True)
        self.assertLessEqual(len(t2), 59)
        self.assertTrue(t2.endswith(" (2)"))

        # 59文字ちょうどは競合がなければそのまま維持されること
        exact_59 = "い" * 59
        t3, _ = importer._resolve_unique_page_title(exact_59, "db-3", allow_existing_overwrite=False, is_database=True)
        self.assertEqual(t3, exact_59)

        # 検証側でも59文字切り詰め・重複サフィックス付き・(DB)サフィックス付きを一致扱いすること
        self.assertTrue(MigrationVerifier._is_title_match(long_db_title, t1, is_database=True))
        self.assertTrue(MigrationVerifier._is_title_match(long_db_title, t2, is_database=True))
        self.assertTrue(MigrationVerifier._is_title_match(f"{'う' * 60} (DB)", f"{'う' * 51}... (DB)", is_database=True))

    def test_html_extractor_cleans_link_suffix_and_bom_from_csv_titles(self):
        """Notion CSVのBOMやリレーション・ファイルリンク接尾辞 ' (フォルダ/名前.html)' がタイトルから安全に除去されることの検証"""
        from src.html_extractor import HtmlZipExtractor

        # リレーション列やBOMが付いたタイトル列
        csv_content = """\ufeff名前,ステータス
"E2E品質保証・自動テスト基盤 (05%20DB/E2E%204117be77284d812d91f0ff0be61a3c94.html)",Done
"""
        child_html = """<html><head><title>E2E品質保証・自動テスト基盤</title><meta name="data-notion-page-icon" content="🚀"/></head><body><div class='page-body'><p>Test</p></div></body></html>"""

        tf = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tf_path = tf.name
        tf.close()

        import os
        try:
            with zipfile.ZipFile(tf_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("プロジェクトDB 00000000000000000000000000000001.csv", csv_content.encode("utf-8"))
                zf.writestr("プロジェクトDB 00000000000000000000000000000001.html", "<html><head><title>DB</title></head></html>".encode("utf-8"))
                zf.writestr("プロジェクトDB/E2E 4117be77284d812d91f0ff0be61a3c94.html", child_html.encode("utf-8"))

            extractor = HtmlZipExtractor(tf_path)
            root = extractor.extract_tree()
            self.assertEqual(len(root.children), 1)
            row = root.children[0]
            # .html リンク接尾辞が除去され、きれいなタイトルになっていること
            self.assertEqual(row.title, "E2E品質保証・自動テスト基盤")
            # 行アイコン（🚀）がHTMLから正しく抽出されていること
            self.assertEqual(row.icon, "🚀")
        finally:
            if os.path.exists(tf_path):
                os.remove(tf_path)

    def test_converter_inline_smart_link_rendering(self):
        """migration_mapに存在するページへの内部リンクがConfluenceスマートリンクオブジェクト形式でレンダリングされること"""
        conv = NotionToConfluenceConverter()
        conv.confluence_base_url = "https://example.atlassian.net/wiki"
        conv.space_key = "TEST"
        conv.migration_map = {
            "4117be77-284d-8159-abc8-fa6cce1ccf00": {
                "confluence_id": "88888",
                "title": "Block A: プロジェクト管理・基盤",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/88888",
                "node_type": "page",
            }
        }

        # 1. rich_text 内の内部リンク（ページタイトル一致時はConfluenceインラインリンクオブジェクト形式）
        rich_text_page_title = [{
            "type": "text",
            "text": {
                "content": "Block A: プロジェクト管理・基盤",
                "link": {"url": "https://app.notion.com/p/Block-A-4117be77284d8159abc8fa6cce1ccf00?pvs=21"}
            },
            "plain_text": "Block A: プロジェクト管理・基盤",
        }]
        html_out = conv.convert_rich_text(rich_text_page_title)
        assert_valid_storage_xml(self, html_out)
        self.assertIn('<ac:link ac:card-appearance="inline">', html_out)
        self.assertIn('<ri:page ri:content-title="Block A: プロジェクト管理・基盤" />', html_out)

        # 1-2. ページ間リンク（別ページへのリンク）はカスタム表示名であっても Confluence インラインリンクオブジェクト形式となること
        rich_text_custom = [{
            "type": "text",
            "text": {
                "content": "Block A へのリンク",
                "link": {"url": "https://app.notion.com/p/Block-A-4117be77284d8159abc8fa6cce1ccf00?pvs=21"}
            },
            "plain_text": "Block A へのリンク",
        }]
        html_custom = conv.convert_rich_text(rich_text_custom)
        assert_valid_storage_xml(self, html_custom)
        self.assertIn('<ac:link ac:card-appearance="inline">', html_custom)
        self.assertIn('<ri:page ri:content-title="Block A: プロジェクト管理・基盤" />', html_custom)
        self.assertIn('<ac:link-body>Block A へのリンク</ac:link-body>', html_custom)

        # 1-3. タイトルプレフィックスが付与されている別ページへのリンクでも card-appearance="inline" が維持されること
        conv.migration_map["4117be77-284d-8159-abc8-fa6cce1ccf00"]["title"] = "[20261112-TEST] Block A: プロジェクト管理・基盤"
        html_prefixed = conv.convert_rich_text(rich_text_custom)
        assert_valid_storage_xml(self, html_prefixed)
        self.assertIn('<ac:link ac:card-appearance="inline">', html_prefixed)
        self.assertIn('<ri:page ri:content-title="[20261112-TEST] Block A: プロジェクト管理・基盤" />', html_prefixed)
        conv.migration_map["4117be77-284d-8159-abc8-fa6cce1ccf00"]["title"] = "Block A: プロジェクト管理・基盤"

        # 2. child_page ブロックのインラインリンクオブジェクト
        blocks = [{
            "id": "4117be77-284d-8159-abc8-fa6cce1ccf00",
            "type": "child_page",
            "child_page": {"title": "Block A: プロジェクト管理・基盤"},
        }]
        storage_out = conv.blocks_to_storage_format(blocks)
        assert_valid_storage_xml(self, storage_out)
        self.assertIn('<ac:link ac:card-appearance="inline">', storage_out)
        self.assertIn('<ri:page ri:content-title="Block A: プロジェクト管理・基盤" />', storage_out)

    def test_resume_does_not_overwrite_page_with_same_name_db_row(self):
        """--resume時に既存の通常ページと同名のDBレコードページが作成された場合、既存ページを上書きせずサフィックスが付与されること"""
        from unittest.mock import MagicMock
        from src.importer import ConfluenceImporter

        mock_checkpoint = MagicMock()
        mock_checkpoint.get_migration_map.return_value = {
            "page_node_1": {
                "confluence_id": "11111",
                "title": "タスク一覧",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/11111",
                "node_type": "page",
            }
        }

        importer = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="user",
            token="token",
            space_key="TEST",
            checkpoint=mock_checkpoint,
        )

        # 既存ページの検索モック（タイトル "タスク一覧" でID "11111" を返す）
        importer.client.get_page_by_title = MagicMock(side_effect=lambda space_key, title: (
            {"id": "11111", "title": "タスク一覧"} if title == "タスク一覧" else None
        ))

        # 別のDB行レコードノード（同名 "タスク一覧"）のタイトル採番をテスト
        assigned_title, existing_page = importer._resolve_unique_page_title(
            base_title="タスク一覧",
            notion_node_id="db_row_node_2",
            allow_existing_overwrite=True,
        )

        # 既存通常ページ (ID: 11111) は別ノードによって予約されているため、上書きされずサフィックスが付与される
        self.assertEqual(assigned_title, "タスク一覧 (2)")
        self.assertIsNone(existing_page)

    def test_relation_property_formatting_supports_multiple_targets(self):
        """リレーション列の複数ターゲットおよびmigration_map/id_to_title_mapからのタイトル解決"""
        conv = NotionToConfluenceConverter(timezone="Asia/Tokyo")
        conv.id_to_title_map = {
            "11111111-2222-3333-4444-555555555555": "親タスクA",
            "66666666-7777-8888-9999-000000000000": "子タスクB",
        }

        prop = {
            "type": "relation",
            "relations": [
                {"id": "11111111-2222-3333-4444-555555555555"},
                {"id": "66666666-7777-8888-9999-000000000000"},
            ],
        }

        # 1. ページ用XHTMLフォーマット（インラインリンクオブジェクト）
        out_xhtml = conv.format_property_for_confluence(prop)
        self.assertIn('<ri:page ri:content-title="親タスクA" />', out_xhtml)
        self.assertIn('<ri:page ri:content-title="子タスクB" />', out_xhtml)

        # 2. CSV用フォーマット（カンマ区切りタイトル）
        out_csv = conv._format_prop_for_csv(prop, prop_name="関連タスク", fallback_title="")
        self.assertEqual(out_csv, "親タスクA, 子タスクB")

    def test_shell_created_checkpoint_prevents_same_title_overwrite(self):
        """shell_created 済み（pass1_done=False）のノードがレジューム時に同名別ページに上書きされないこと"""
        import tempfile
        import os
        from unittest.mock import MagicMock
        from src.checkpoint import MigrationCheckpoint
        from src.importer import ConfluenceImporter

        with tempfile.TemporaryDirectory() as tmpdir:
            cp_path = os.path.join(tmpdir, "cp.json")
            cp = MigrationCheckpoint(cp_path)
            cp.record_shell_created(
                node_id="page-a-1111",
                confluence_id="conf-shell-1",
                title="議事録",
                url="https://example.atlassian.net/wiki/spaces/TEST/pages/conf-shell-1",
                node_type="page",
            )
            cp.save(force=True)

            cp2 = MigrationCheckpoint(cp_path)
            cp2.load()
            self.assertEqual(cp2.get_migration_map(), {})
            self.assertIn("page-a-1111", cp2.get_shell_created_map())

            importer = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="user",
                token="token",
                space_key="TEST",
                checkpoint=cp2,
            )
            importer.client.get_page_by_title = MagicMock(
                side_effect=lambda space_key, title: (
                    {"id": "conf-shell-1", "title": "議事録"} if title == "議事録" else None
                )
            )
            importer.client.get_database_by_title = MagicMock(return_value=None)

            assigned_title, existing_page = importer._resolve_unique_page_title(
                base_title="議事録",
                notion_node_id="page-b-2222",
                allow_existing_overwrite=True,
            )
            self.assertEqual(assigned_title, "議事録 (2)")
            self.assertIsNone(existing_page)

    def test_control_char_title_conflict_is_disambiguated(self):
        """タブ・制御文字のみが異なる同名ページも同一タイトルとして衝突回避されること"""
        from unittest.mock import MagicMock
        from src.importer import ConfluenceImporter

        importer = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="user",
            token="token",
            space_key="TEST",
        )
        importer.client.get_page_by_title = MagicMock(return_value=None)
        importer.client.get_database_by_title = MagicMock(return_value=None)

        t1, ex1 = importer._resolve_unique_page_title("定例\tメモ", "node-1", allow_existing_overwrite=True)
        self.assertEqual(t1, "定例 メモ")
        self.assertIsNone(ex1)

        t2, ex2 = importer._resolve_unique_page_title("定例 メモ", "node-2", allow_existing_overwrite=True)
        self.assertEqual(t2, "定例 メモ (2)")
        self.assertIsNone(ex2)

    def test_attachment_progress_displays_count_and_page_title(self):
        """添付アップロード進捗表示がファイル名ではなく「完了数/全数件 ページ名」になること"""
        from unittest.mock import MagicMock, call
        from src.importer import ConfluenceImporter

        dash = MagicMock()
        importer = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="user",
            token="token",
            space_key="TEST",
            dashboard=dash,
        )
        importer.client.upload_attachment = MagicMock(return_value={"results": [{"title": "img.png"}]})

        blocks = [
            {
                "type": "image",
                "image": {"file": {"url": "a.png"}},
                "_attachment_filename": "a.png",
                "_attachment_bytes": b"123",
            },
            {
                "type": "file",
                "file": {"file": {"url": "b.pdf"}},
                "_attachment_filename": "b.pdf",
                "_attachment_bytes": b"456",
            },
        ]
        importer._attachment_page_titles["conf-123"] = "テストページ"
        importer._process_attachments(blocks, "conf-123")
        dash.set_worker_busy.assert_has_calls([
            call("1/2件 テストページ", node_type="attachment"),
            call("2/2件 テストページ", node_type="attachment"),
        ])

    def test_case_insensitive_wrapper_page_collision_not_overwritten(self):
        """Confluence の大文字小文字を区別しないタイトル空間において、
        『課題・ToDo』と『課題・TODO』が複数存在してもラッパーページが取り違え・上書きされないこと"""
        from unittest.mock import MagicMock
        from src.extractor import PageNode
        from src.importer import ConfluenceImporter

        importer = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="user",
            token="token",
            space_key="TEST",
            page_workers=1,
            metadata_template="",
        )

        pages_by_id = {}
        pages_by_cf = {}
        dbs_by_cf = {}
        seq = {"p": 100, "d": 500}

        def _get_page_by_title(space_key, title, **kwargs):
            return pages_by_cf.get((title or "").strip().casefold())

        def _get_db_by_title(space_key, title, **kwargs):
            return dbs_by_cf.get((title or "").strip().casefold())

        def _get_page_by_id(page_id, **kwargs):
            return pages_by_id.get(str(page_id))

        def _create_page(space_key, title, body, parent_id=None):
            cf = title.strip().casefold()
            if cf in pages_by_cf:
                raise AssertionError(f"Duplicate case-insensitive page creation attempted: {title}")
            seq["p"] += 1
            pid = str(seq["p"])
            obj = {
                "id": pid,
                "title": title,
                "version": {"number": 1},
                "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"},
            }
            pages_by_id[pid] = obj
            pages_by_cf[cf] = obj
            return obj

        def _update_page(page_id, space_key, title, body, current_version, **kwargs):
            pid = str(page_id)
            old = pages_by_id[pid]
            old_cf = old["title"].strip().casefold()
            new_cf = title.strip().casefold()
            if old_cf != new_cf and new_cf in pages_by_cf:
                raise AssertionError(f"Case-insensitive rename collision: {old['title']} -> {title}")
            pages_by_cf.pop(old_cf, None)
            obj = {
                "id": pid,
                "title": title,
                "version": {"number": current_version + 1},
                "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"},
            }
            pages_by_id[pid] = obj
            pages_by_cf[new_cf] = obj
            return obj

        def _create_db(space_key, title, parent_id=None):
            cf = title.strip().casefold()
            if cf in dbs_by_cf:
                raise AssertionError(f"Duplicate case-insensitive DB creation attempted: {title}")
            seq["d"] += 1
            did = str(seq["d"])
            obj = {
                "id": did,
                "title": title,
                "_links": {"webui": f"/spaces/{space_key}/database/{did}"},
            }
            dbs_by_cf[cf] = obj
            return obj

        importer.client = MagicMock()
        importer.client.base_url = "https://example.atlassian.net/wiki"
        importer.client.web_url = "https://example.atlassian.net/wiki"
        importer.client.get_page_by_title.side_effect = _get_page_by_title
        importer.client.get_database_by_title.side_effect = _get_db_by_title
        importer.client.get_page_by_id.side_effect = _get_page_by_id
        importer.client.create_page.side_effect = _create_page
        importer.client.update_page.side_effect = _update_page
        importer.client.create_database.side_effect = _create_db
        importer.client.create_database_view.return_value = {"id": "v1", "name": "すべてのデータ", "type": "table"}

        db_specs = [
            ("11111111-1111-1111-1111-111111111111", "課題・ToDo"),
            ("22222222-2222-2222-2222-222222222222", "課題・TODO"),
            ("33333333-3333-3333-3333-333333333333", "課題・ToDo"),
            ("44444444-4444-4444-4444-444444444444", "課題・TODO"),
        ]
        for nid, title in db_specs:
            db_node = PageNode(
                id=nid,
                title=title,
                node_type="database",
                properties={"_db_description": f"desc for {nid}", "schema": {}},
                children=[],
            )
            importer._import_node_recursive(db_node, parent_id="root-1", overwrite=True)

        wrapper_ids = [importer.migration_map[f"{nid}__wrapper"]["confluence_id"] for nid, _ in db_specs]
        wrapper_titles = [importer.migration_map[f"{nid}__wrapper"]["title"] for nid, _ in db_specs]
        self.assertEqual(len(set(wrapper_ids)), 4)
        self.assertEqual(wrapper_titles, ["課題・ToDo", "課題・TODO (2)", "課題・ToDo (3)", "課題・TODO (4)"])

    def test_case_insensitive_external_registry_claim_blocks_overwrite(self):
        """external_migration_map に『課題・ToDo』がある場合、別ノードの『課題・TODO』が既存ページを上書きしないこと"""
        from unittest.mock import MagicMock
        from src.importer import ConfluenceImporter

        importer = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="user",
            token="token",
            space_key="TEST",
        )
        importer.external_migration_map = {
            "aaaa1111222233334444555566667777__wrapper": {
                "notion_id": "aaaa1111222233334444555566667777__wrapper",
                "confluence_id": "901",
                "space_key": "TEST",
                "title": "課題・ToDo",
                "node_type": "page",
            }
        }
        importer.client.get_page_by_title = MagicMock(
            side_effect=lambda space_key, title: (
                {"id": "901", "title": "課題・ToDo"}
                if title.strip().casefold() == "課題・todo"
                else None
            )
        )
        importer.client.get_database_by_title = MagicMock(return_value=None)

        assigned, existing = importer._resolve_unique_page_title(
            base_title="課題・TODO",
            notion_node_id="bbbb1111222233334444555566667777__wrapper",
            allow_existing_overwrite=True,
            is_database=False,
        )
        self.assertEqual(assigned, "課題・TODO (2)")
        self.assertIsNone(existing)

    def test_sibling_pages_same_name_wrapped_db_views_resolve_own_db(self):
        """親A・親B・親C（兄弟ページ）がそれぞれ配下に同名ラッパー付きDBを持ち、
        各自のページ内にDBビュー(collection-content)がある場合、すべてAのDBではなく各自のDBを参照すること"""
        import os
        import tempfile
        import zipfile
        from unittest.mock import MagicMock
        from src.html_extractor import HtmlZipExtractor
        from src.importer import ConfluenceImporter

        root_id = "00000000000000000000000000000001"
        a_id = "aaaa0000000000000000000000000001"
        b_id = "bbbb0000000000000000000000000002"
        c_id = "cccc0000000000000000000000000003"
        dba_id = "1111aaaa000000000000000000000001"
        dbb_id = "2222bbbb000000000000000000000002"
        dbc_id = "3333cccc000000000000000000000003"

        def _page_html(pid, title, body_html):
            return (
                f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{title}</title></head>'
                f'<body><article id="{pid}" class="page sans"><header><h1 class="page-title">{title}</h1></header>'
                f'<div class="page-body">{body_html}</div></article></body></html>'
            )

        def _db_html(did, title, desc):
            return (
                f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{title}</title></head>'
                f'<body><article id="{did}" class="page sans"><header><h1 class="page-title">{title}</h1></header>'
                f'<p class="page-description">{desc}</p>'
                f'<div class="page-body"></div></article></body></html>'
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            zpath = os.path.join(tmpdir, "siblings_same_db.zip")
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr(
                    f"Root {root_id}.html",
                    _page_html(
                        root_id,
                        "Root",
                        f'<p><a href="Root/親A {a_id}.html">親A</a></p>'
                        f'<p><a href="Root/親B {b_id}.html">親B</a></p>'
                        f'<p><a href="Root/親C {c_id}.html">親C</a></p>',
                    ),
                )
                for label, pid, did in [("親A", a_id, dba_id), ("親B", b_id, dbb_id), ("親C", c_id, dbc_id)]:
                    zf.writestr(
                        f"Root/{label} {pid}.html",
                        _page_html(
                            pid,
                            label,
                            f'<div class="collection-content" id="view-{pid[:8]}">'
                            f'<h4 class="collection-title">課題DB</h4></div>',
                        ),
                    )
                    zf.writestr(
                        f"Root/{label}/課題DB {did}.html",
                        _db_html(did, "課題DB", f"{label}のDB説明"),
                    )
                    zf.writestr(f"Root/{label}/課題DB {did}.csv", "Name\nRow1\n")

            root = HtmlZipExtractor(zpath, max_workers=1).extract_tree()
            by_title = {ch.title: ch for ch in root.children}
            self.assertEqual(by_title["親A"].blocks[0]["database_id"].replace("-", ""), dba_id)
            self.assertEqual(by_title["親B"].blocks[0]["database_id"].replace("-", ""), dbb_id)
            self.assertEqual(by_title["親C"].blocks[0]["database_id"].replace("-", ""), dbc_id)

            # Importer 通し確認: 親A・親B・親C がそれぞれ自分の DB URL を埋め込むこと
            importer = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="user",
                token="token",
                space_key="TEST",
                page_workers=1,
                metadata_template="",
            )
            pages = {}
            seq = {"p": 100, "d": 500}

            def _create_page(space_key, title, body, parent_id=None):
                seq["p"] += 1
                pid = str(seq["p"])
                obj = {"id": pid, "title": title, "version": {"number": 1}, "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"}}
                pages[pid] = obj
                return obj

            def _update_page(page_id, space_key, title, body, current_version, **kwargs):
                obj = {"id": str(page_id), "title": title, "version": {"number": current_version + 1}, "body": {"storage": {"value": body}}, "_links": {"webui": f"/spaces/{space_key}/pages/{page_id}"}}
                pages[str(page_id)] = obj
                return obj

            def _create_db(space_key, title, parent_id=None):
                seq["d"] += 1
                did = f"db-{seq['d']}"
                return {"id": did, "title": title, "_links": {"webui": f"/spaces/{space_key}/database/{did}"}}

            importer.client = MagicMock()
            importer.client.base_url = "https://example.atlassian.net/wiki"
            importer.client.web_url = "https://example.atlassian.net/wiki"
            importer.client.get_page_by_title.return_value = None
            importer.client.get_database_by_title.return_value = None
            importer.client.get_page_by_id.side_effect = lambda pid, **kw: pages.get(str(pid))
            importer.client.create_page.side_effect = _create_page
            importer.client.update_page.side_effect = _update_page
            importer.client.create_database.side_effect = _create_db
            importer.client.create_database_view.return_value = {"id": "v1", "name": "すべてのデータ", "type": "table"}

            importer.import_tree(root)

            seen_db_conf_ids = set()
            for label, did in [("親A", dba_id), ("親B", dbb_id), ("親C", dbc_id)]:
                hyphen_did = f"{did[:8]}-{did[8:12]}-{did[12:16]}-{did[16:20]}-{did[20:]}"
                parent_conf_id = importer.migration_map[by_title[label].id]["confluence_id"]
                expected_db_conf_id = importer.migration_map[hyphen_did]["confluence_id"]
                seen_db_conf_ids.add(expected_db_conf_id)
                body_html = pages[parent_conf_id]["body"]["storage"]["value"]
                self.assertIn(f"/{expected_db_conf_id}", body_html)
            self.assertEqual(len(seen_db_conf_ids), 3)

    def test_intra_group_links_follow_duplicate_title_suffix_in_pass2(self):
        """事前重複回避対象外のページが Pass 1 競合解決で '(2)' 付きになった際、
        同一グループ内で先行作成したページからの link_to_page / mention / href リンクが
        Pass 2 で '(2)' 付きに更新されること。"""
        from unittest.mock import MagicMock
        from src.extractor import PageNode
        from src.importer import ConfluenceImporter

        tid_hyph = "11111111-2222-3333-4444-555555555555"
        tid_norm = "11111111222233334444555555555555"
        src_hyph = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

        src_node = PageNode(
            id=src_hyph,
            title="Source Page",
            node_type="page",
            blocks=[
                {"id": "b1", "type": "link_to_page", "link_to_page": {"page_id": tid_norm}},
                {
                    "id": "b2",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [
                            {
                                "type": "mention",
                                "plain_text": "@Specs",
                                "mention": {"type": "page", "page": {"id": tid_norm}},
                            }
                        ]
                    },
                },
                {
                    "id": "b3",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [
                            {
                                "type": "text",
                                "text": {"content": "Specs", "link": {"url": f"https://www.notion.so/{tid_norm}"}},
                                "href": f"https://www.notion.so/{tid_norm}",
                                "plain_text": "Specs",
                            }
                        ]
                    },
                },
            ],
        )
        tgt_node = PageNode(
            id=tid_hyph,
            title="Specs",
            node_type="page",
            blocks=[{"id": "t1", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": "body"}}]}}],
        )
        root = PageNode(id="root-1", title="Root", node_type="page", children=[src_node, tgt_node])

        importer = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="user",
            token="token",
            space_key="TEST",
            page_workers=1,
            metadata_template="",
        )
        # スペース内に別グループ製の既存 "Specs" ページが存在する状況を再現
        pages_by_id = {
            "999": {"id": "999", "title": "Specs", "version": {"number": 1}, "_links": {"webui": "/spaces/TEST/pages/999"}},
        }
        pages_by_title = {"Specs": pages_by_id["999"]}
        seq = {"p": 100}

        def _create_page(space_key, title, body, parent_id=None):
            seq["p"] += 1
            pid = str(seq["p"])
            obj = {
                "id": pid,
                "title": title,
                "version": {"number": 1},
                "body": {"storage": {"value": body}},
                "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"},
            }
            pages_by_id[pid] = obj
            pages_by_title[title] = obj
            return obj

        def _update_page(page_id, space_key, title, body, current_version, **kwargs):
            pid = str(page_id)
            obj = {
                "id": pid,
                "title": title,
                "version": {"number": current_version + 1},
                "body": {"storage": {"value": body}},
                "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"},
            }
            pages_by_id[pid] = obj
            pages_by_title[title] = obj
            return obj

        importer.client = MagicMock()
        importer.client.base_url = "https://example.atlassian.net/wiki"
        importer.client.web_url = "https://example.atlassian.net/wiki"
        importer.client.get_page_by_title.side_effect = lambda space_key, title, **kw: pages_by_title.get(title)
        importer.client.get_database_by_title.return_value = None
        importer.client.get_page_by_id.side_effect = lambda pid, **kw: pages_by_id.get(str(pid))
        importer.client.create_page.side_effect = _create_page
        importer.client.update_page.side_effect = _update_page
        # 既存 "Specs" は別グループ管理済みとして上書きさせない
        importer.external_migration_map = {
            "other-nid": {"confluence_id": "999", "title": "Specs", "node_type": "page", "space_key": "TEST"},
        }

        importer.import_tree(root)

        self.assertEqual(importer.migration_map[tid_hyph]["title"], "Specs (2)")
        src_cid = importer.migration_map[src_hyph]["confluence_id"]
        src_body = pages_by_id[src_cid]["body"]["storage"]["value"]
        self.assertEqual(src_body.count('ri:content-title="Specs (2)"'), 3, src_body)
        self.assertNotIn('ri:content-title="Specs"', src_body)

    def test_converter_prefers_migration_map_title_over_stale_id_to_title_map(self):
        from src.converter import NotionToConfluenceConverter

        tid_hyph = "11111111-2222-3333-4444-555555555555"
        tid_norm = "11111111222233334444555555555555"
        conv = NotionToConfluenceConverter()
        conv.space_key = "SP"
        conv.confluence_base_url = "https://example.atlassian.net/wiki"
        conv.id_to_title_map = {tid_hyph: "Specs", tid_norm: "Specs"}
        conv.migration_map = {
            tid_hyph: {"confluence_id": "200", "title": "Specs (2)", "url": "https://example.atlassian.net/wiki/spaces/SP/pages/200", "node_type": "page"},
        }

        out_ltp = conv.blocks_to_storage_format([
            {"id": "b1", "type": "link_to_page", "link_to_page": {"page_id": tid_norm}},
        ])
        self.assertIn('ri:content-title="Specs (2)"', out_ltp)

        rel_prop = {"type": "relation", "relations": [{"id": tid_norm, "text": "Specs"}]}
        self.assertEqual(conv._format_prop_for_csv(rel_prop, "Rel", "Row"), "Specs (2)")

        _u, t_info, t_title = conv._resolve_notion_url_target(f"https://www.notion.so/{tid_norm}")
        self.assertEqual(t_title, "Specs (2)")
        self.assertEqual(t_info["title"], "Specs (2)")

    def test_aggregated_db_row_in_external_registry_does_not_cause_title_conflict(self):
        """別グループの集約詳細ページ内 DB 行（独立ページタイトルを持たない）は、
        同名ページの _resolve_unique_page_title() / _pre_resolve_duplicate_titles() で衝突扱いされないこと。"""
        from unittest.mock import MagicMock
        from src.extractor import PageNode
        from src.importer import ConfluenceImporter

        importer = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="user",
            token="token",
            space_key="TEST",
            page_workers=1,
            metadata_template="",
            duplicate_title_threshold=2,
        )
        importer.client = MagicMock()
        importer.client.get_page_by_title.return_value = None
        importer.client.get_database_by_title.return_value = None
        importer.external_migration_map = {
            "row-agg-1": {
                "notion_id": "rowagg11111111111111111111111111",
                "confluence_id": "555",
                "title": "共有名称",
                "node_type": "database_row",
                "space_key": "TEST",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/555#row-agg-1",
                "aggregated_page_title": "あるDB - 詳細ページ一覧",
                "aggregated_anchor": "row-agg-1",
            },
            "row-agg-url-only": {
                "notion_id": "rowagg22222222222222222222222222",
                "confluence_id": "556",
                "title": "URLアンカーのみ",
                "node_type": "database_row",
                "space_key": "TEST",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/556#anchor",
            },
            "standalone-1": {
                "notion_id": "standalone1111111111111111111111",
                "confluence_id": "777",
                "title": "独立既存ページ",
                "node_type": "page",
                "space_key": "TEST",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/777",
            },
        }

        t1, _ = importer._resolve_unique_page_title("共有名称", "page-new-1")
        t2, _ = importer._resolve_unique_page_title("URLアンカーのみ", "page-new-2")
        with self.assertLogs("src.importer", level="INFO") as cm:
            t3, _ = importer._resolve_unique_page_title("独立既存ページ", "page-new-3")

        self.assertEqual(t1, "共有名称")
        self.assertEqual(t2, "URLアンカーのみ")
        self.assertEqual(t3, "独立既存ページ (2)")
        self.assertTrue(any("ext_registry=777" in msg for msg in cm.output), cm.output)

        # _pre_resolve_duplicate_titles でも集約DB行をカウントに含めないこと
        n1 = PageNode(id="p-agg-check", title="共有名称", node_type="page")
        root = PageNode(id="root-check", title="Root", node_type="page", children=[n1])
        renamed = importer._pre_resolve_duplicate_titles(root)
        self.assertEqual(renamed, 0)
        self.assertEqual(n1.title, "共有名称")


if __name__ == "__main__":
    unittest.main()
