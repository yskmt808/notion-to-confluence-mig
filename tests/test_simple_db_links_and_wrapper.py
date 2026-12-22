import io
import os
import tempfile
import unittest
import zipfile
from unittest.mock import MagicMock

from src.checkpoint import MigrationCheckpoint
from src.converter import NotionToConfluenceConverter
from src.extractor import PageNode
from src.html_extractor import HtmlZipExtractor
from src.importer import ConfluenceImporter
from tests.storage_xml_helper import assert_valid_storage_xml


class TestSimpleDbLinksAndWrapper(unittest.TestCase):
    """ページ内の単純DBリンク（分割カラム内含む）およびラッパーページ優先リンクを検証するテスト。"""

    def test_html_column_link_to_page_db_renders_simple_link_and_prefers_wrapper(self):
        """HTMLの <figure class='link-to-page'> のDBリンクがカラム内でも埋め込みにならず、ラッパーページをリンクすること"""
        root_id = "11111111111111111111111111111111"
        db_wrap_id = "22222222222222222222222222222222"
        db_plain_id = "33333333333333333333333333333333"
        db_embed_id = "44444444444444444444444444444444"

        root_html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Top</title></head>
<body><article id="{root_id}" class="page sans"><header><h1 class="page-title">Top</h1></header>
<div class="page-body">
  <div class="column-list">
    <div class="column">
      <figure class="link-to-page"><a href="WrappedDB%20{db_wrap_id}.html">WrappedDB</a></figure>
    </div>
    <div class="column">
      <figure class="link-to-page"><a href="PlainDB%20{db_plain_id}.html">PlainDB</a></figure>
    </div>
  </div>
  <div class="collection-content" id="view-embed"><h4 class="collection-title">EmbedDB</h4></div>
</div>
</article></body></html>"""

        with tempfile.TemporaryDirectory() as tmpdir:
            zpath = os.path.join(tmpdir, "col_db_links.zip")
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr(f"Top {root_id}.html", root_html)
                zf.writestr(f"Top/WrappedDB {db_wrap_id}.html", "<html><head><title>WrappedDB</title></head><body></body></html>")
                zf.writestr(f"Top/WrappedDB {db_wrap_id}.csv", "Name\nRow1\n")
                zf.writestr(f"Top/PlainDB {db_plain_id}.html", "<html><head><title>PlainDB</title></head><body></body></html>")
                zf.writestr(f"Top/PlainDB {db_plain_id}.csv", "Name\nRow1\n")
                zf.writestr(f"Top/EmbedDB {db_embed_id}.csv", "Name\nRow1\n")

            tree = HtmlZipExtractor(zpath).extract_tree()

        cols = [b for b in tree.blocks if b.get("type") == "column_list"][0]["children_blocks"]
        blk_wrap = cols[0]["children_blocks"][0]
        blk_plain = cols[1]["children_blocks"][0]
        self.assertTrue(blk_wrap.get("_is_simple_link"))
        self.assertTrue(blk_plain.get("_is_simple_link"))
        self.assertFalse(blk_wrap.get("is_linked_database"))

        conv = NotionToConfluenceConverter()
        conv.migration_map = {
            db_wrap_id: {
                "confluence_id": "conf-db-wrap",
                "title": "WrappedDB (DB)",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/database/conf-db-wrap",
                "node_type": "database",
                "wrapper_page_id": "conf-wrap-page",
                "views": {"すべてのデータ": "v-w"},
            },
            f"{db_wrap_id}__wrapper": {
                "confluence_id": "conf-wrap-page",
                "title": "WrappedDB",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/conf-wrap-page",
                "node_type": "page",
            },
            db_plain_id: {
                "confluence_id": "conf-db-plain",
                "title": "PlainDB",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/database/conf-db-plain",
                "node_type": "database",
                "views": {"すべてのデータ": "v-p"},
            },
            db_embed_id: {
                "confluence_id": "conf-db-embed",
                "title": "EmbedDB",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/database/conf-db-embed",
                "node_type": "database",
                "views": {"すべてのデータ": "v-e"},
            },
        }

        storage = conv.generate_page_content(tree)
        assert_valid_storage_xml(self, storage, label="column simple db links")

        # 埋め込みマクロは実際の collection-content (EmbedDB) の1つだけであること
        self.assertEqual(storage.count('ac:name="native-embed:database"'), 1)
        self.assertIn("https://example.atlassian.net/wiki/spaces/TEST/database/conf-db-embed?savedViewId=v-e", storage)

        # ラッパーページ付きDBへの単純リンクはラッパーページの ac:link になること
        self.assertIn('<ri:page ri:content-title="WrappedDB" />', storage)
        self.assertNotIn("https://example.atlassian.net/wiki/spaces/TEST/database/conf-db-wrap", storage)

        # ラッパーページ無しDBへの単純リンクは埋め込みではなく inline スマートリンクになること
        self.assertIn(
            '<p><a href="https://example.atlassian.net/wiki/spaces/TEST/database/conf-db-plain" data-card-appearance="inline">'
            'https://example.atlassian.net/wiki/spaces/TEST/database/conf-db-plain</a></p>',
            storage,
        )

    def test_inline_links_mentions_properties_and_cross_group_db_prefer_wrapper(self):
        """本文インラインリンク・DBメンション・URLプロパティ・外部child_page型DBリンクがいずれもラッパーページをリンクすること"""
        db_id = "aaaa1111222233334444555566667777"
        db_id_hyphen = "aaaa1111-2222-3333-4444-555566667777"
        db_url_only_id = "bbbb1111222233334444555566667777"

        conv = NotionToConfluenceConverter()
        conv.migration_map = {
            db_id: {
                "notion_id": db_id,
                "confluence_id": "conf-db-1",
                "title": "マスタDB (DB)",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/database/conf-db-1",
                "node_type": "database",
                "wrapper_page_id": "conf-wrap-1",
            },
            f"{db_id}__wrapper": {
                "confluence_id": "conf-wrap-1",
                "title": "マスタDB",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/conf-wrap-1",
                "node_type": "page",
            },
        }
        conv.external_migration_map = {
            db_url_only_id: {
                "notion_id": db_url_only_id,
                "confluence_id": "conf-db-2",
                "title": "外部DB (DB)",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/database/conf-db-2",
                "node_type": "database",
                "wrapper_page_id": "conf-wrap-2",
            }
        }

        # 1. rich_text インライン<a>リンク
        rt_link = conv.convert_rich_text([
            {
                "type": "text",
                "text": {"content": "マスタを見る", "link": {"url": f"https://www.notion.so/{db_id}"}},
                "plain_text": "マスタを見る",
                "annotations": {},
            }
        ])
        self.assertIn('<ri:page ri:content-title="マスタDB" />', rt_link)
        self.assertIn('<ac:link-body>マスタを見る</ac:link-body>', rt_link)

        # 2. database mention (ハイフン付きUUID)
        rt_mention = conv.convert_rich_text([
            {
                "type": "mention",
                "mention": {"type": "database", "database": {"id": db_id_hyphen}},
                "plain_text": "@マスタDB",
            }
        ])
        self.assertIn('<ri:page ri:content-title="マスタDB" />', rt_mention)

        # 3. url プロパティ
        prop_html = conv.format_property_for_confluence(
            {"type": "url", "url": f"https://www.notion.so/{db_id}"}
        )
        self.assertIn('<ri:page ri:content-title="マスタDB" />', prop_html)

        # 4. 外部グループDB（__wrapper エントリ未登録・wrapper_page_id のみ）への child_page ブロック
        ext_html = conv.blocks_to_storage_format([
            {"id": db_url_only_id, "type": "child_page", "child_page": {"title": "外部DB"}}
        ])
        self.assertIn("https://example.atlassian.net/wiki/spaces/TEST/pages/conf-wrap-2", ext_html)
        self.assertIn('data-card-appearance="inline"', ext_html)

    def test_backward_resolve_simple_db_link_and_checkpoint_resume_wrapper(self):
        """未解決単純DBリンクの後続解決とチェックポイント再開時のラッパー情報復元が正しく動作すること"""
        db_id = "cccc1111222233334444555566667777"

        importer = ConfluenceImporter(
            url="https://example.atlassian.net/wiki",
            username="user",
            token="token",
            space_key="TEST",
            page_workers=1,
        )
        importer.client = MagicMock()
        importer.client.base_url = "https://example.atlassian.net/wiki"
        importer.client.web_url = "https://example.atlassian.net/wiki"
        importer.migration_map = {
            db_id: {
                "notion_id": db_id,
                "confluence_id": "conf-db-c",
                "title": "課題DB (DB)",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/database/conf-db-c",
                "node_type": "database",
                "wrapper_page_id": "conf-wrap-c",
            },
            f"{db_id}__wrapper": {
                "confluence_id": "conf-wrap-c",
                "title": "課題DB",
                "url": "https://example.atlassian.net/wiki/spaces/TEST/pages/conf-wrap-c",
                "node_type": "page",
            },
        }
        importer.converter.migration_map = importer.migration_map

        # link_to_page_db + is_simple_link=True は埋め込みではなくラッパーページへの単純リンクに解決されること
        resolved_simple = importer._render_resolved_reference_html(
            {
                "ref_type": "link_to_page_db",
                "target_notion_id": db_id,
                "target_raw_title": "課題DB",
                "link_label": "課題DB",
                "is_simple_link": True,
            },
            importer.migration_map[db_id],
        )
        self.assertNotIn("native-embed:database", resolved_simple)
        self.assertIn('<ri:page ri:content-title="課題DB" />', resolved_simple)

        # チェックポイント再開で DB ノードの __wrapper 情報も migration_map に復元されること
        with tempfile.TemporaryDirectory() as tmpdir:
            cp = MigrationCheckpoint(os.path.join(tmpdir, "cp.json"))
            cp.record_pass1(
                node_id=f"{db_id}__wrapper",
                confluence_id="conf-wrap-c",
                title="課題DB",
                url="https://example.atlassian.net/wiki/spaces/TEST/pages/conf-wrap-c",
                node_type="page",
            )
            cp.record_pass1(
                node_id=db_id,
                confluence_id="conf-db-c",
                title="課題DB (DB)",
                url="https://example.atlassian.net/wiki/spaces/TEST/database/conf-db-c",
                node_type="database",
            )
            importer.checkpoint = cp
            importer.verify_resume_remote = False
            importer.migration_map = {}

            db_node = PageNode(id=db_id, title="課題DB", node_type="database", children=[])
            importer._import_node_recursive(db_node, parent_id="parent-1", overwrite=False)

            self.assertEqual(importer.migration_map[db_id]["wrapper_page_id"], "conf-wrap-c")
            self.assertEqual(importer.migration_map[f"{db_id}__wrapper"]["title"], "課題DB")


if __name__ == "__main__":
    unittest.main()
