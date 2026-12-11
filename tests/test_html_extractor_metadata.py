import os
import tempfile
import zipfile
import unittest
from unittest.mock import MagicMock

from src.html_extractor import HtmlZipExtractor
from src.converter import NotionToConfluenceConverter
from src.importer import ConfluenceImporter, ConfluenceClient
from src.extractor import PageNode


class TestHtmlExtractorMetadataAndOrdering(unittest.TestCase):
    def _create_sample_zip_file(self) -> str:
        tf = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tf_path = tf.name
        tf.close()

        with zipfile.ZipFile(tf_path, "w", zipfile.ZIP_DEFLATED) as zf:
            # 1. ルートHTML
            root_html = """
            <html>
            <head><title>Root Page</title></head>
            <body>
              <header><h1 class="page-title">Root Page</h1></header>
              <div class="page-body"><p>Root page content</p></div>
            </body>
            </html>
            """
            zinfo_root = zipfile.ZipInfo("Root Page 00000000000000000000000000000001.html", (2026, 11, 7, 22, 46, 44))
            zf.writestr(zinfo_root, root_html.encode("utf-8"))

            # 2. プロパティ付き子ページHTML
            child_html = """
            <html>
            <head><title>Child Page</title></head>
            <body>
              <header><h1 class="page-title">Child Page</h1></header>
              <div class="page-body">
                <table class="properties">
                  <tr><th>カテゴリ</th><td>開発</td></tr>
                </table>
                <p>Child content</p>
              </div>
            </body>
            </html>
            """
            zinfo_child = zipfile.ZipInfo("Root Page/Child Page 00000000000000000000000000000002.html", (2026, 11, 7, 23, 0, 0))
            zf.writestr(zinfo_child, child_html.encode("utf-8"))

            # 3. データベースCSVおよび行HTML
            db_csv = "名前,オーナー,ステータス\nRow Item 1,PM_User_A,Done\n"
            zinfo_csv = zipfile.ZipInfo("Root Page/Sample DB 00000000000000000000000000000003.csv", (2026, 11, 7, 22, 50, 0))
            zf.writestr(zinfo_csv, db_csv.encode("utf-8-sig"))

            db_html = """
            <html><head><title>Sample DB</title></head><body><h1>Sample DB</h1></body></html>
            """
            zinfo_db = zipfile.ZipInfo("Root Page/Sample DB 00000000000000000000000000000003.html", (2026, 11, 7, 22, 50, 0))
            zf.writestr(zinfo_db, db_html.encode("utf-8"))

            row_html = """
            <html><head><title>Row Item 1</title></head><body><div class="page-body"><p>Row body</p></div></body></html>
            """
            zinfo_row = zipfile.ZipInfo("Root Page/Sample DB/Row Item 1 00000000000000000000000000000004.html", (2026, 11, 7, 22, 55, 0))
            zf.writestr(zinfo_row, row_html.encode("utf-8"))

        return tf_path

    def test_html_zip_no_synthetic_metadata_header(self):
        """HTMLエクスポートでは不正確なZIPタイムスタンプを補完せず、メタデータヘッダを出力しないことの検証"""
        zip_path = self._create_sample_zip_file()
        try:
            extractor = HtmlZipExtractor(zip_path)
            root = extractor.extract_tree()

            # ルートノードの作成日時は補完されない（None）
            self.assertEqual(root.title, "Root Page")
            self.assertIsNone(root.created_time)
            self.assertIsNone(root.created_by)

            # HTMLエクスポート移行モード（metadata_template=""）ではヘッダが空文字になること
            conv = NotionToConfluenceConverter(metadata_template="")
            header_html = conv._render_metadata_header(root)
            self.assertEqual(header_html, "")

            # デフォルトコンバータでも、作成者・作成日時が未設定のノードではメタデータヘッダが出力されないこと
            conv_default = NotionToConfluenceConverter()
            header_default = conv_default._render_metadata_header(root)
            self.assertEqual(header_default, "")
        finally:
            if os.path.exists(zip_path):
                os.remove(zip_path)

    def test_row_view_redundant_static_table_removed(self):
        """ネイティブ行ビューが利用可能な場合、重複する静的プロパティ一覧テーブルが出力されないことの検証"""
        conv = NotionToConfluenceConverter()
        row_node = PageNode(
            id="row-1",
            title="Sample Row",
            node_type="database_row",
            properties={"Status": {"type": "select", "value": "Done"}},
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": "Text"}}]}}],
        )
        setattr(row_node, "_entry_embed_url", "https://example.atlassian.net/wiki/database/123?entryId=456")

        content = conv.generate_page_content(row_node)
        self.assertIn("entryId=456", content)
        self.assertNotIn("📋 プロパティ一覧", content)
        self.assertNotIn('<table class="wrapped">', content)

    def test_sibling_pages_reordered_to_match_notion_definition_order(self):
        """兄弟ノード並行作成完了後、Notion元の定義順序に合わせてConfluenceのMove APIで整列されることの検証"""
        mock_client = MagicMock()
        mock_client.create_page.side_effect = [
            {"id": "cid-b", "title": "Block B"},
            {"id": "cid-a", "title": "Block A"},
            {"id": "cid-c", "title": "Block C"},
        ]
        mock_client.get_page_by_title.return_value = None
        mock_client.move_page_position.return_value = True

        importer = ConfluenceImporter(
            url="https://test.atlassian.net",
            username="test",
            token="token",
            space_key="TEST",
            page_workers=4,
        )
        importer.client = mock_client

        parent = PageNode(id="root", title="Parent", node_type="page")
        child_a = PageNode(id="a", title="Block A", node_type="page")
        child_b = PageNode(id="b", title="Block B", node_type="page")
        child_c = PageNode(id="c", title="Block C", node_type="page")

        # children は A, B, C の順
        importer._import_children_concurrently(
            parent_node=parent,
            children=[child_a, child_b, child_c],
            parent_id="parent-123",
            overwrite=True,
        )

        calls = mock_client.move_page_position.call_args_list
        self.assertEqual(len(calls), 2)
        # 1回目: B を A の後に移動
        self.assertEqual(calls[0][0], (importer.migration_map["b"]["confluence_id"], "after", importer.migration_map["a"]["confluence_id"]))
        # 2回目: C を B の後に移動
        self.assertEqual(calls[1][0], (importer.migration_map["c"]["confluence_id"], "after", importer.migration_map["b"]["confluence_id"]))

    def test_base64_embedded_image_extraction(self):
        """HTML内のBase64データURI形式の画像がデコードされ添付バイナリとして抽出されることを検証"""
        import base64
        sample_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRtest_data"
        b64_str = base64.b64encode(sample_bytes).decode("ascii")
        data_uri = f"data:image/png;base64,{b64_str}"

        html_content = f"""
        <html>
        <head><title>Base64 Image Page</title></head>
        <body>
          <h1 class="page-title">Base64 Image Page</h1>
          <div class="page-body">
            <figure class="image">
              <img src="{data_uri}" />
              <figcaption>Base64キャプション</figcaption>
            </figure>
            <p>本文テキスト</p>
            <img src="{data_uri}" />
          </div>
        </body>
        </html>
        """

        tf = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tf_path = tf.name
        tf.close()

        try:
            with zipfile.ZipFile(tf_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("Base64 Page 00000000000000000000000000000099.html", html_content.encode("utf-8"))

            extractor = HtmlZipExtractor(tf_path)
            root = extractor.extract_tree()
            self.assertEqual(len(root.blocks), 3)

            img_block1 = root.blocks[0]
            self.assertEqual(img_block1["type"], "image")
            self.assertEqual(img_block1["_attachment_bytes"], sample_bytes)
            self.assertTrue(img_block1["_attachment_filename"].startswith("embedded_image_"))
            self.assertTrue(img_block1["_attachment_filename"].endswith(".png"))

            img_block2 = root.blocks[2]
            self.assertEqual(img_block2["type"], "image")
            self.assertEqual(img_block2["_attachment_bytes"], sample_bytes)
        finally:
            if os.path.exists(tf_path):
                os.remove(tf_path)

    def test_attach_database_rows_handles_cr_only_csv(self):
        """CSVにCR単体改行が含まれても _attach_database_rows と軽量カウントが _csv.Error で落ちないことを検証"""
        from src.tree_planner import _count_csv_data_rows_fast

        db_html = """
        <html>
        <head><title>CR DB</title></head>
        <body>
          <h1 class="page-title">CR DB</h1>
          <div class="page-body"></div>
        </body>
        </html>
        """
        cr_csv = 'Name,Note\rRow 1,"line1\rline2"\rRow 2,plain\r'
        self.assertEqual(_count_csv_data_rows_fast(cr_csv.encode("utf-8")), 2)

        tf = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tf_path = tf.name
        tf.close()
        try:
            with zipfile.ZipFile(tf_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("CR DB 00000000000000000000000000000101.html", db_html.encode("utf-8"))
                zf.writestr("CR DB 00000000000000000000000000000101.csv", cr_csv.encode("utf-8"))

            extractor = HtmlZipExtractor(tf_path)
            root = extractor.extract_tree()
            db_node = root if root.node_type == "database" else root.children[0]
            self.assertEqual(db_node.node_type, "database")
            self.assertEqual(len(db_node.children), 2)
            self.assertEqual([c.title for c in db_node.children], ["Row 1", "Row 2"])
            self.assertEqual(db_node.children[0].properties.get("Note", {}).get("value"), "line1\rline2")
        finally:
            if os.path.exists(tf_path):
                os.remove(tf_path)

    def test_same_name_sibling_pages_use_id_suffixed_folder_first(self):
        """同名兄弟ページでID付きサブフォルダが存在する場合、無印フォルダではなくID付きフォルダを優先参照すること"""
        root_html = "<html><head><title>Root</title></head><body><h1 class='page-title'>Root</h1><div class='page-body'></div></body></html>"
        p1_html = "<html><head><title>Dup</title></head><body><h1 class='page-title'>Dup</h1><div class='page-body'><a href='Dup/ChildA%2011111111111111111111111111111111.html'>ChildA</a></div></body></html>"
        p2_html = "<html><head><title>Dup</title></head><body><h1 class='page-title'>Dup</h1><div class='page-body'><a href='Dup%20bbbb-bbbb/TargetDB%2022222222222222222222222222222222.html'>TargetDB</a></div></body></html>"
        child_a_html = "<html><head><title>ChildA</title></head><body><h1 class='page-title'>ChildA</h1><div class='page-body'><p>A</p></div></body></html>"
        db_html = "<html><head><title>TargetDB</title></head><body><h1 class='page-title'>TargetDB</h1><div class='page-body'></div></body></html>"
        db_csv = "Name\nRow1\n"

        tf = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tf_path = tf.name
        tf.close()
        try:
            with zipfile.ZipFile(tf_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("Root 00000000000000000000000000000001.html", root_html.encode("utf-8"))
                zf.writestr("Root/Dup aaaa000000000000000000000000aaaa.html", p1_html.encode("utf-8"))
                zf.writestr("Root/Dup bbbb000000000000000000000000bbbb.html", p2_html.encode("utf-8"))
                zf.writestr("Root/Dup/ChildA 11111111111111111111111111111111.html", child_a_html.encode("utf-8"))
                zf.writestr("Root/Dup bbbb-bbbb/TargetDB 22222222222222222222222222222222.html", db_html.encode("utf-8"))
                zf.writestr("Root/Dup bbbb-bbbb/TargetDB 22222222222222222222222222222222.csv", db_csv.encode("utf-8"))

            tree = HtmlZipExtractor(tf_path).extract_tree()
            by_id = {c.id: c for c in tree.children}
            p1 = by_id["aaaa0000-0000-0000-0000-00000000aaaa"]
            p2 = by_id["bbbb0000-0000-0000-0000-00000000bbbb"]
            self.assertEqual([c.title for c in p1.children], ["ChildA"])
            self.assertEqual([c.title for c in p2.children], ["TargetDB"])
        finally:
            if os.path.exists(tf_path):
                os.remove(tf_path)

    def test_same_name_sibling_pages_disambiguate_shared_unsuffixed_folder_by_links(self):
        """同名兄弟ページが無印サブフォルダを共有する場合、HTML内リンクを持つ親のみに子DBを紐付けること"""
        root_html = "<html><head><title>Root</title></head><body><h1 class='page-title'>Root</h1><div class='page-body'></div></body></html>"
        p1_html = "<html><head><title>Dup</title></head><body><h1 class='page-title'>Dup</h1><div class='page-body'><p>empty</p></div></body></html>"
        p2_html = "<html><head><title>Dup</title></head><body><h1 class='page-title'>Dup</h1><div class='page-body'><a href='Dup/TargetDB%2022222222222222222222222222222222.html'>TargetDB</a></div></body></html>"
        db_html = "<html><head><title>TargetDB</title></head><body><h1 class='page-title'>TargetDB</h1><div class='page-body'></div></body></html>"
        db_csv = "Name\nRow1\n"

        tf = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tf_path = tf.name
        tf.close()
        try:
            with zipfile.ZipFile(tf_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("Root 00000000000000000000000000000001.html", root_html.encode("utf-8"))
                zf.writestr("Root/Dup aaaa000000000000000000000000aaaa.html", p1_html.encode("utf-8"))
                zf.writestr("Root/Dup bbbb000000000000000000000000bbbb.html", p2_html.encode("utf-8"))
                zf.writestr("Root/Dup/TargetDB 22222222222222222222222222222222.html", db_html.encode("utf-8"))
                zf.writestr("Root/Dup/TargetDB 22222222222222222222222222222222.csv", db_csv.encode("utf-8"))

            tree = HtmlZipExtractor(tf_path).extract_tree()
            by_id = {c.id: c for c in tree.children}
            p1 = by_id["aaaa0000-0000-0000-0000-00000000aaaa"]
            p2 = by_id["bbbb0000-0000-0000-0000-00000000bbbb"]
            self.assertEqual(p1.children, [])
            self.assertEqual([c.title for c in p2.children], ["TargetDB"])
        finally:
            if os.path.exists(tf_path):
                os.remove(tf_path)

    def test_same_name_sibling_pages_disambiguate_inline_db_without_href(self):
        """同名兄弟ページでhrefリンクが無いインラインDB等でもタイトル一致等で片方のみに紐付き、両方に重複付与されないこと"""
        root_html = "<html><head><title>Root</title></head><body><h1 class='page-title'>Root</h1><div class='page-body'></div></body></html>"
        p1_html = "<html><head><title>Dup</title></head><body><h1 class='page-title'>Dup</h1><div class='page-body'><p>empty</p></div></body></html>"
        p2_html = "<html><head><title>Dup</title></head><body><h1 class='page-title'>Dup</h1><div class='page-body'><div class='collection-content'><h3>TargetDB</h3></div></div></body></html>"
        db_html = "<html><head><title>TargetDB</title></head><body><h1 class='page-title'>TargetDB</h1><div class='page-body'></div></body></html>"
        db_csv = "Name\nRow1\n"

        tf = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tf_path = tf.name
        tf.close()
        try:
            with zipfile.ZipFile(tf_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("Root 00000000000000000000000000000001.html", root_html.encode("utf-8"))
                zf.writestr("Root/Dup aaaa000000000000000000000000aaaa.html", p1_html.encode("utf-8"))
                zf.writestr("Root/Dup bbbb000000000000000000000000bbbb.html", p2_html.encode("utf-8"))
                zf.writestr("Root/Dup/TargetDB 22222222222222222222222222222222.html", db_html.encode("utf-8"))
                zf.writestr("Root/Dup/TargetDB 22222222222222222222222222222222.csv", db_csv.encode("utf-8"))

            tree = HtmlZipExtractor(tf_path).extract_tree()
            by_id = {c.id: c for c in tree.children}
            p1 = by_id["aaaa0000-0000-0000-0000-00000000aaaa"]
            p2 = by_id["bbbb0000-0000-0000-0000-00000000bbbb"]
            self.assertEqual(p1.children, [])
            self.assertEqual([c.title for c in p2.children], ["TargetDB"])
        finally:
            if os.path.exists(tf_path):
                os.remove(tf_path)

    def test_attach_database_rows_detects_custom_title_column_without_cell_title_class(self):
        """cell-titleクラスが無く、タイトル列が先頭列や既定名(名前/Title等)でなくても行HTMLと照合してキー列を特定できること"""
        from src.extractor import analyze_database_child_page_stats

        db_html = (
            "<html><head><title>Projects</title></head><body><h1 class='page-title'>Projects</h1>"
            "<div class='page-body'><table><tr><td>Open</td><td><a href='Projects/Alpha%2011111111111111111111111111111111.html'>Alpha</a></td></tr></table></div></body></html>"
        )
        db_csv = "ステータス,案件名\nOpen,Alpha\n"
        row_html = "<html><head><title>Alpha</title></head><body><h1 class='page-title'>Alpha</h1><div class='page-body'><p>Detail body</p></div></body></html>"

        tf = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tf_path = tf.name
        tf.close()
        try:
            with zipfile.ZipFile(tf_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("Projects 00000000000000000000000000000010.html", db_html.encode("utf-8"))
                zf.writestr("Projects 00000000000000000000000000000010.csv", db_csv.encode("utf-8"))
                zf.writestr("Projects/Alpha 11111111111111111111111111111111.html", row_html.encode("utf-8"))

            tree = HtmlZipExtractor(tf_path).extract_tree()
            db_node = tree if tree.node_type == "database" else tree.children[0]
            self.assertEqual(db_node.properties.get("title_column"), "案件名")
            self.assertEqual(len(db_node.children), 1)
            self.assertEqual(db_node.children[0].title, "Alpha")
            self.assertTrue(db_node.children[0].blocks)
            stats = analyze_database_child_page_stats(db_node)
            self.assertEqual(stats["body_rows"], 1)
            self.assertFalse(stats["skip_child_pages"])
        finally:
            if os.path.exists(tf_path):
                os.remove(tf_path)

    def test_extract_db_header_icon_cover_and_description_ignoring_verification(self):
        """DBのHTML内<header>にあるアイコン・カバー画像・説明(page-description)を抽出し、認証バッジは無視すること"""
        db_html = (
            "<html><head><title>MetaDB</title></head><body><article>"
            "<header>"
            "<img class='page-cover-image' src='MetaDB/cover.png'/>"
            "<div class='page-header-icon'><span class='icon'>🚀</span></div>"
            "<h1 class='page-title'>MetaDB</h1>"
            "<div class='verification-badge'>Verified by Admin</div>"
            "<p class='page-description'>This is DB description.\nLine 2</p>"
            "</header>"
            "<div class='page-body'></div>"
            "</article></body></html>"
        )
        db_csv = "Name\nRow1\n"

        tf = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tf_path = tf.name
        tf.close()
        try:
            with zipfile.ZipFile(tf_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("MetaDB 00000000000000000000000000000020.html", db_html.encode("utf-8"))
                zf.writestr("MetaDB 00000000000000000000000000000020.csv", db_csv.encode("utf-8"))
                zf.writestr("MetaDB/cover.png", b"fakepng")

            tree = HtmlZipExtractor(tf_path).extract_tree()
            db_node = tree if tree.node_type == "database" else tree.children[0]
            self.assertEqual(db_node.icon, "🚀")
            self.assertTrue(db_node.properties.get("_db_has_explicit_icon"))
            self.assertIsNotNone(db_node.cover)
            self.assertEqual(db_node.properties.get("_db_description"), "This is DB description.\nLine 2")
        finally:
            if os.path.exists(tf_path):
                os.remove(tf_path)

    def test_resolve_zip_attachment_path_uses_precomputed_o1_indexes(self):
        """extract_tree後の添付探索が事前構築インデックスを使い、zf.namelist()を都度呼ばずにNFC/NFD・attachment参照を解決すること。"""
        import unicodedata
        from unittest.mock import MagicMock
        from src.html_extractor import _BS4_PARSER

        self.assertEqual(_BS4_PARSER, "lxml")

        nfd_name = unicodedata.normalize("NFD", "フォルダ/添付ファイル.png")
        att_entry = "Root/sub/1234567890abcdef1234567890abcdef/report.pdf"

        tf = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tf_path = tf.name
        tf.close()
        try:
            with zipfile.ZipFile(tf_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("Root 00000000000000000000000000000030.html", b"<html><body><div class='page-body'></div></body></html>")
                zf.writestr(nfd_name, b"img")
                zf.writestr(att_entry, b"pdf")

            ext = HtmlZipExtractor(tf_path)
            ext.extract_tree()

            mock_zf = MagicMock()
            mock_zf.namelist.side_effect = AssertionError("zf.namelist() should not be called when indexes exist")

            nfc_query = unicodedata.normalize("NFC", "添付ファイル.png")
            self.assertEqual(ext._resolve_zip_attachment_path(mock_zf, "Root", nfc_query), nfd_name)
            self.assertEqual(
                ext._resolve_zip_attachment_path(mock_zf, "Root", "attachment:12345678-90ab-cdef-1234-567890abcdef:report.pdf"),
                att_entry,
            )
        finally:
            if os.path.exists(tf_path):
                os.remove(tf_path)


if __name__ == "__main__":
    unittest.main()
