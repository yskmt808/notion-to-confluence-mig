"""
Unit tests for Task B.8 (Mermaid diagram rendering & macro) and Task B.9 (Incoming links backlinks).
"""

import unittest
from src.extractor import PageNode
from src.converter import NotionToConfluenceConverter
from src.importer import ConfluenceImporter
from storage_xml_helper import assert_valid_storage_xml


class TestMermaidConverter(unittest.TestCase):
    def setUp(self):
        self.converter = NotionToConfluenceConverter()

    def test_mermaid_detection(self):
        # Explicit language
        is_m, code = NotionToConfluenceConverter.is_mermaid_code("mermaid", "graph TD\n  A-->B")
        self.assertTrue(is_m)
        self.assertEqual(code, "graph TD\n  A-->B")

        # Auto-detection from keyword
        is_m2, _ = NotionToConfluenceConverter.is_mermaid_code("", "sequenceDiagram\n  Alice->>Bob: Hello")
        self.assertTrue(is_m2)

        is_m3, _ = NotionToConfluenceConverter.is_mermaid_code("text", "flowchart LR\n  X --> Y")
        self.assertTrue(is_m3)

        # Non-mermaid code
        is_m4, _ = NotionToConfluenceConverter.is_mermaid_code("python", "def hello(): pass")
        self.assertFalse(is_m4)

    def test_mermaid_block_conversion(self):
        block = {
            "id": "11112222-3333-4444-5555-666677778888",
            "type": "code",
            "code": {
                "language": "mermaid",
                "rich_text": [{"type": "text", "plain_text": "graph TD\n  A-->B"}],
            },
        }
        res = self.converter.blocks_to_storage_format([block])
        assert_valid_storage_xml(self, res)
        # 方式②: Confluenceネイティブ codeマクロ (language: mermaid) の生成検証
        self.assertIn('<ac:structured-macro ac:name="code">', res)
        self.assertIn('<ac:parameter ac:name="language">mermaid</ac:parameter>', res)
        self.assertIn('<ac:parameter ac:name="title">📊 Mermaid ダイアグラム</ac:parameter>', res)
        self.assertIn("graph TD\n  A-->B", res)


class TestIncomingLinksBacklinks(unittest.TestCase):
    def setUp(self):
        self.converter = NotionToConfluenceConverter()

    def test_extract_referenced_node_ids(self):
        importer = ConfluenceImporter(
            url="https://mock.atlassian.net",
            username="test@example.com",
            token="dummy",
            space_key="TEST",
        )
        target_uuid = "12345678-1234-5678-9abc-def012345678"
        blocks = [
            {
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [
                        {
                            "type": "text",
                            "text": {
                                "content": "Link to target",
                                "link": {"url": f"https://notion.so/{target_uuid}"},
                            },
                        }
                    ]
                },
            },
            {
                "type": "link_to_page",
                "link_to_page": {
                    "page_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
                },
            },
        ]
        refs = importer._extract_referenced_node_ids(blocks)
        self.assertIn("12345678123456789abcdef012345678", refs)
        self.assertIn("aaaaaaaabbbbccccddddeeeeeeeeeeee", refs)

    def test_build_incoming_links_map(self):
        importer = ConfluenceImporter(
            url="https://mock.atlassian.net",
            username="test@example.com",
            token="dummy",
            space_key="TEST",
        )
        node_b_id = "bbbbbbbb-1111-2222-3333-444444444444"
        node_b = PageNode(id=node_b_id, title="Target Page B", node_type="page", blocks=[])

        # Page A links to Page B
        node_a = PageNode(
            id="aaaaaaaa-1111-2222-3333-444444444444",
            title="Source Page A",
            node_type="page",
            blocks=[
                {
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [
                            {
                                "type": "text",
                                "text": {
                                    "content": "Check Page B",
                                    "link": {"url": f"https://notion.so/{node_b_id}"},
                                },
                            }
                        ]
                    },
                }
            ],
        )

        root = PageNode(id="root-node-id", title="Root", node_type="page", children=[node_a, node_b])
        importer.migration_map = {
            node_a.id: {"confluence_id": "1001", "url": "https://mock.atlassian.net/wiki/pages/1001"},
            node_b.id: {"confluence_id": "1002", "url": "https://mock.atlassian.net/wiki/pages/1002"},
        }

        inc_map = importer._build_incoming_links_map(root)
        self.assertIn(node_b_id, inc_map)
        self.assertEqual(len(inc_map[node_b_id]), 1)
        self.assertEqual(inc_map[node_b_id][0]["title"], "Source Page A")

    def test_build_incoming_links_map_skips_unresolved_and_resolves_norm_and_skipped_rows(self):
        importer = ConfluenceImporter(
            url="https://mock.atlassian.net",
            username="test@example.com",
            token="dummy",
            space_key="TEST",
        )
        node_target_id = "bbbbbbbb-1111-2222-3333-444444444444"
        node_target = PageNode(id=node_target_id, title="Target", node_type="page", blocks=[])

        def _link_block(target_id: str):
            return [
                {
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [
                            {
                                "type": "text",
                                "text": {"content": "ref", "link": {"url": f"https://notion.so/{target_id}"}},
                            }
                        ]
                    },
                }
            ]

        src_missing = PageNode(id="11111111-1111-2222-3333-444444444444", title="Missing", node_type="page", blocks=_link_block(node_target_id))
        src_no_url = PageNode(id="22222222-1111-2222-3333-444444444444", title="NoURL", node_type="page", blocks=_link_block(node_target_id))
        src_norm = PageNode(id="33333333-1111-2222-3333-444444444444", title="NormRaw", node_type="page", blocks=_link_block(node_target_id))
        src_skipped = PageNode(id="44444444-1111-2222-3333-444444444444", title="DBRow", node_type="database_row", blocks=_link_block(node_target_id))

        root = PageNode(
            id="root-node-id",
            title="Root",
            node_type="page",
            children=[node_target, src_missing, src_no_url, src_norm, src_skipped],
        )
        importer.migration_map = {
            src_no_url.id: {"confluence_id": "2002", "title": "NoURL (2)", "url": None},
            src_norm.id.replace("-", "").lower(): {
                "confluence_id": "3003",
                "title": "NormResolved (2)",
                "url": "https://mock.atlassian.net/wiki/spaces/TEST/pages/3003",
                "space_key": "TEST",
            },
        }
        importer.converter.skipped_db_rows = {
            src_skipped.id.replace("-", "").lower(): {
                "title": "DBRow",
                "url": "https://mock.atlassian.net/wiki/spaces/TEST/database/999?entryId=e1",
            }
        }

        inc_map = importer._build_incoming_links_map(root)
        self.assertEqual(len(inc_map[node_target_id]), 2)
        by_id = {e["id"]: e for e in inc_map[node_target_id]}
        self.assertNotIn(src_missing.id, by_id)
        self.assertNotIn(src_no_url.id, by_id)
        self.assertEqual(by_id[src_norm.id]["title"], "NormResolved (2)")
        self.assertEqual(by_id[src_norm.id]["url"], "https://mock.atlassian.net/wiki/spaces/TEST/pages/3003")
        self.assertEqual(by_id[src_skipped.id]["url"], "https://mock.atlassian.net/wiki/spaces/TEST/database/999?entryId=e1")

    def test_generate_page_content_with_incoming_links(self):
        node = PageNode(
            id="test-node-id",
            title="Target Page",
            node_type="page",
            blocks=[
                {
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [{"type": "text", "text": {"content": "Page body content."}}],
                    },
                }
            ],
        )
        incoming = [
            {"id": "source-1", "title": "Source Page 1", "url": "https://example.com/p1"},
            {"id": "source-2", "title": "Source Page 2", "url": None},
        ]
        html_out = self.converter.generate_page_content(node, incoming_links=incoming)
        assert_valid_storage_xml(self, html_out)

        # Check body text
        self.assertIn("Page body content.", html_out)
        # Check incoming links expand container
        self.assertIn("🔗 このページへのリンク元 (受信リンク: 2件)", html_out)
        self.assertIn("Source Page 1", html_out)
        self.assertIn("Source Page 2", html_out)
        self.assertIn('<ri:page ri:content-title="Source Page 2"', html_out)


class TestCaptionedCodeBlockAndUuidSafety(unittest.TestCase):
    def test_html_figure_wrapped_vb_code_with_caption_and_uuid_extracts_and_converts(self):
        import tempfile
        import zipfile
        from pathlib import Path
        from src.extractor import mark_unresolved_external_references
        from src.html_extractor import HtmlZipExtractor

        page_id = "11112222333344445555666677778888"
        code_uuid = "9999aaaabbbbccccddddeeeeffff0000"
        html_doc = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>VB Code Test</title></head>
<body>
<article id="{page_id}" class="page sans">
  <header><h1 class="page-title">VB Code Test</h1></header>
  <div class="page-body">
    <figure id="aaaaaaaa-1111-2222-3333-444455556666" class="block-color-default">
      <pre class="code" data-notion-code-syntax="visual basic"><code>Dim targetId As String
targetId = "{code_uuid}"
' <a href="https://www.notion.so/{code_uuid}">https://www.notion.so/{code_uuid}</a>
MsgBox targetId</code></pre>
      <figcaption>VBサンプル &amp; 確認</figcaption>
    </figure>
  </div>
</article>
</body>
</html>"""

        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "vb_code.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr(f"VB Code Test {page_id}.html", html_doc)

            extractor = HtmlZipExtractor(str(zip_path))
            tree = extractor.extract_tree()

        self.assertEqual(len(tree.blocks), 1)
        blk = tree.blocks[0]
        self.assertEqual(blk["type"], "code")
        self.assertEqual(blk["code"]["language"], "visual basic")
        code_text = "".join(t.get("plain_text", "") for t in blk["code"]["rich_text"])
        self.assertIn(code_uuid, code_text)
        self.assertIn("MsgBox targetId", code_text)
        self.assertEqual("".join(t.get("plain_text", "") for t in blk["code"]["caption"]), "VBサンプル & 確認")

        # コード内の UUID / Notion URL が外部ページ未収録警告として誤検知されないこと
        mark_unresolved_external_references(tree, extra_known_node_ids={page_id})
        self.assertEqual(tree.unresolved_external_pages, [])

        conv = NotionToConfluenceConverter(metadata_template="")
        storage_xml = conv.blocks_to_storage_format(tree.blocks)
        assert_valid_storage_xml(self, storage_xml)
        self.assertNotIn("未対応ページ要素", storage_xml)
        self.assertIn('<ac:parameter ac:name="language">vb</ac:parameter>', storage_xml)
        self.assertNotIn('<ac:parameter ac:name="title">', storage_xml)
        self.assertIn('</ac:structured-macro><p><em>VBサンプル &amp; 確認</em></p>', storage_xml)
        self.assertIn("MsgBox targetId", storage_xml)

    def test_mark_unresolved_ignores_code_rich_text_link_but_keeps_paragraph_scan(self):
        from src.extractor import mark_unresolved_external_references

        page_id = "11112222333344445555666677778888"
        ext_in_code = "aaaa0000111122223333444455556666"
        ext_in_para = "bbbb0000111122223333444455556666"
        node = PageNode(
            id=page_id,
            title="Code Link Scan Test",
            node_type="page",
            blocks=[
                {
                    "id": "code-1",
                    "type": "code",
                    "code": {
                        "language": "visual basic",
                        "rich_text": [
                            {
                                "type": "text",
                                "plain_text": f"https://www.notion.so/{ext_in_code}",
                                "text": {
                                    "content": f"https://www.notion.so/{ext_in_code}",
                                    "link": {"url": f"https://www.notion.so/{ext_in_code}"},
                                },
                            }
                        ],
                    },
                },
                {
                    "id": "para-1",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [
                            {
                                "type": "text",
                                "plain_text": "外部ページ参照",
                                "text": {
                                    "content": "外部ページ参照",
                                    "link": {"url": f"https://www.notion.so/{ext_in_para}"},
                                },
                            }
                        ],
                    },
                },
            ],
        )
        mark_unresolved_external_references(node, extra_known_node_ids={page_id})
        self.assertEqual(len(node.unresolved_external_pages), 1)
        self.assertEqual(node.unresolved_external_pages[0]["block_id"], "para-1")
        self.assertIn(ext_in_para, node.unresolved_external_pages[0]["href"])


if __name__ == "__main__":
    unittest.main()
