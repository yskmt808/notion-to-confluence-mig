"""MultiZipExtractor の統合抽出テスト (TCK_00004)。

単一ZIP委譲、複数ZIP並行抽出とタイトル順ソート、仮想統合ルート構築、
複数ZIP横断のグローバルDB CSVマップ解決、不正入力時のエラー処理を検証する。
"""

import os
import tempfile
import unittest
import zipfile

from src.html_extractor import MultiZipExtractor


def _write_notion_zip(
    zip_path: str,
    root_html_name: str,
    root_title: str,
    body_html: str = "<p>Body content</p>",
    extra_entries: dict = None,
):
    """テスト用の最小限 Notion HTML エクスポート ZIP を作成する。"""
    root_html = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>{root_title}</title></head>
<body>
  <header><h1 class="page-title">{root_title}</h1></header>
  <div class="page-body">{body_html}</div>
</body>
</html>"""
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(root_html_name, root_html.encode("utf-8"))
        for entry_name, content in (extra_entries or {}).items():
            if isinstance(content, str):
                zf.writestr(entry_name, content.encode("utf-8"))
            else:
                zf.writestr(entry_name, content)


class TestMultiZipExtractor(unittest.TestCase):
    def test_no_existing_zips_raises_file_not_found(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = os.path.join(tmpdir, "missing.zip")
            with self.assertRaises(FileNotFoundError):
                MultiZipExtractor([missing])

    def test_single_zip_delegates_directly_without_virtual_root(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            _write_notion_zip(
                z1,
                "Solo Root 11111111111111111111111111111111.html",
                "Solo Root",
            )

            extractor = MultiZipExtractor([z1])
            self.assertEqual(extractor.zip_paths, [z1])

            root = extractor.extract_tree()
            self.assertEqual(root.title, "Solo Root")
            self.assertNotEqual(root.id, "multi_block_root_page")

    def test_missing_or_corrupted_zip_raises_error_instead_of_ignoring(self):
        """TCK_00015: 存在しないZIP・破損ZIP・ディレクトリ混在時は無視せず明示的に例外送出すること"""
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            _write_notion_zip(
                z1,
                "Solo Root 11111111111111111111111111111111.html",
                "Solo Root",
            )
            missing = os.path.join(tmpdir, "does_not_exist.zip")
            corrupted = os.path.join(tmpdir, "corrupted.zip")
            with open(corrupted, "wb") as f:
                f.write(b"this is not a valid zip archive")

            with self.assertRaises(FileNotFoundError):
                MultiZipExtractor([z1, missing])

            with self.assertRaises(zipfile.BadZipFile):
                MultiZipExtractor([corrupted])

            with self.assertRaises(zipfile.BadZipFile):
                MultiZipExtractor([z1, corrupted])

            with self.assertRaises(IsADirectoryError):
                MultiZipExtractor([tmpdir])

    def test_multiple_zips_build_sorted_integrated_tree_and_summary_blocks(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            z_b = os.path.join(tmpdir, "zip_b.zip")
            z_a = os.path.join(tmpdir, "zip_a.zip")
            _write_notion_zip(
                z_b,
                "Block B 22222222222222222222222222222222.html",
                "Block B",
            )
            _write_notion_zip(
                z_a,
                "Block A 11111111111111111111111111111111.html",
                "Block A",
            )

            custom_title = "カスタム統合ルート"
            extractor = MultiZipExtractor([z_b, z_a], root_title=custom_title)
            root = extractor.extract_tree()

            self.assertEqual(root.id, "multi_block_root_page")
            self.assertEqual(root.title, custom_title)
            self.assertEqual(root.node_type, "page")
            self.assertEqual(root.icon, "🌐")

            # 入力順 (B, A) に関わらずタイトル昇順 (Block A, Block B) に並ぶこと
            self.assertEqual([c.title for c in root.children], ["Block A", "Block B"])

            # 仮想ルートのブロック構成: callout + heading_2 + 各ブロックへの child_page
            block_types = [b["type"] for b in root.blocks]
            self.assertEqual(block_types, ["callout", "heading_2", "child_page", "child_page"])
            self.assertEqual(
                [b["child_page"]["title"] for b in root.blocks if b["type"] == "child_page"],
                ["Block A", "Block B"],
            )

    def test_cross_zip_global_db_csv_map_resolves_child_database_link(self):
        """別ZIPに定義されたDB CSVへのリンクが child_database として解決されること"""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_id = "aaaaaaaaaaaaaaaa1111111111111199"
            z_a = os.path.join(tmpdir, "block_a.zip")
            z_b = os.path.join(tmpdir, "block_b.zip")

            # ZIP A: ZIP B 側にある DB へのリンク (<figure class="link-to-page">) を含む
            link_body = (
                f'<figure class="link-to-page">'
                f'<a href="SharedTasks {db_id}.html">SharedTasks</a>'
                f"</figure>"
            )
            _write_notion_zip(
                z_a,
                "Block A 11111111111111111111111111111111.html",
                "Block A",
                body_html=link_body,
            )

            # ZIP B: SharedTasks DB (HTML + CSV) を保持
            db_html = (
                "<!DOCTYPE html><html><head><title>SharedTasks</title></head>"
                "<body><header><h1 class='page-title'>SharedTasks</h1></header></body></html>"
            )
            _write_notion_zip(
                z_b,
                "Block B 22222222222222222222222222222222.html",
                "Block B",
                extra_entries={
                    f"Block B/SharedTasks {db_id}.csv": "名前,状態\nTask 1,Open\n".encode("utf-8-sig"),
                    f"Block B/SharedTasks {db_id}.html": db_html,
                },
            )

            root = MultiZipExtractor([z_a, z_b]).extract_tree()
            block_a = next(c for c in root.children if c.title == "Block A")
            block_b = next(c for c in root.children if c.title == "Block B")

            # ZIP A 側のリンクブロックが global_db_csv_map により child_database と判定されること
            db_link_blocks = [b for b in block_a.blocks if b.get("type") == "child_database"]
            self.assertEqual(len(db_link_blocks), 1)
            self.assertEqual(db_link_blocks[0]["id"], "aaaaaaaa-aaaa-aaaa-1111-111111111199")
            self.assertEqual(db_link_blocks[0]["database_title"], "SharedTasks")

            # ZIP B 側では実DBノードと行が構築されていること
            shared_db = next(c for c in block_b.children if c.title == "SharedTasks")
            self.assertEqual(shared_db.node_type, "database")
            self.assertEqual([r.title for r in shared_db.children], ["Task 1"])

    def test_multi_zip_root_is_virtual_container_and_children_placed_at_space_root(self):
        """MultiZipExtractor の統合ルート自体は作成されず、各ZIPのルートページがスペース直下に配置されること"""
        from unittest.mock import MagicMock
        from src.importer import ConfluenceImporter
        from src.step1_cache import load_step1_cache, save_step1_cache

        with tempfile.TemporaryDirectory() as tmpdir:
            z_a = os.path.join(tmpdir, "a.zip")
            z_b = os.path.join(tmpdir, "b.zip")
            _write_notion_zip(z_a, "Block A 11111111111111111111111111111111.html", "Block A")
            _write_notion_zip(z_b, "Block B 22222222222222222222222222222222.html", "Block B")

            root = MultiZipExtractor([z_a, z_b]).extract_tree()
            self.assertTrue(getattr(root, "_is_virtual_container", False))

            # 旧キャッシュ（_is_virtual_container未付与）を復元しても仮想コンテナ扱いになること
            delattr(root, "_is_virtual_container")
            cache_path = os.path.join(tmpdir, "step1.pkl")
            save_step1_cache(cache_path, [z_a, z_b], root)
            restored = load_step1_cache(cache_path, [z_a, z_b])
            self.assertTrue(getattr(restored, "_is_virtual_container", False))

            # import_tree(parent_id=None) で Block A / Block B のみが parent_id=None で作成されること
            client = MagicMock()
            client.base_url = "https://example.atlassian.net/wiki"
            client.get_page_by_title.return_value = None
            client.get_database_by_title.return_value = None
            client.get_page_by_id.return_value = {"id": "p", "version": {"number": 1}}
            created = []
            seq = {"n": 100}

            def _create_page(space_key, title, body, parent_id=None):
                seq["n"] += 1
                pid = str(seq["n"])
                created.append((title, parent_id))
                return {"id": pid, "_links": {"webui": f"/spaces/{space_key}/pages/{pid}"}}

            client.create_page.side_effect = _create_page
            client.update_page.side_effect = lambda page_id, space_key, title, body, current_version, parent_id=None: {
                "id": page_id,
                "_links": {"webui": f"/spaces/{space_key}/pages/{page_id}"},
            }

            importer = ConfluenceImporter(
                url="https://example.atlassian.net/wiki",
                username="u",
                token="t",
                space_key="DOCS",
                page_workers=2,
            )
            importer.client = client
            mapping = importer.import_tree(restored, parent_id=None, overwrite=False)

            self.assertNotIn("multi_block_root_page", mapping)
            self.assertEqual(sorted(created), [("Block A", None), ("Block B", None)])

    def test_split_export_zips_reattach_orphan_subpages_under_parent(self):
        """分割エクスポートZIP(Part2)に親HTML無しで入った複数下位ページがルートに迷い込まず本来の親配下に差し込まれること"""
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")

            folder_a_html = (
                "<!DOCTYPE html><html><head><title>Folder A</title></head>"
                "<body><header><h1 class='page-title'>Folder A</h1></header>"
                "<div class='page-body'></div></body></html>"
            )
            _write_notion_zip(
                z1,
                "Root 11111111111111111111111111111111.html",
                "Root",
                extra_entries={
                    "Root/Folder A 22222222222222222222222222222222.html": folder_a_html,
                },
            )

            sub2_html = (
                "<!DOCTYPE html><html><head><title>Sub 2</title></head>"
                "<body><header><h1 class='page-title'>Sub 2</h1></header></body></html>"
            )
            sub3_html = (
                "<!DOCTYPE html><html><head><title>Sub 3</title></head>"
                "<body><header><h1 class='page-title'>Sub 3</h1></header></body></html>"
            )
            with zipfile.ZipFile(z2, "w") as zf:
                zf.writestr("Root/Folder A/Sub 2 33333333333333333333333333333333.html", sub2_html)
                zf.writestr("Root/Folder A/Sub 3 44444444444444444444444444444444.html", sub3_html)

            root = MultiZipExtractor([z1, z2]).extract_tree()
            self.assertEqual(root.title, "Root")
            self.assertFalse(getattr(root, "_is_virtual_container", False))
            self.assertEqual([c.title for c in root.children], ["Folder A"])
            folder_a = root.children[0]
            self.assertEqual(sorted(c.title for c in folder_a.children), ["Sub 2", "Sub 3"])

    def test_split_export_zips_merge_duplicate_intermediate_node_and_child_ref(self):
        """Part2側が途中階層ノードから始まる場合や相対child_dir参照のみの場合でも親配下へ統合されること"""
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")
            z3 = os.path.join(tmpdir, "part3.zip")

            # Part1: Root -> Folder A (Folder A 内に Child X への相対リンクあり)
            folder_a_html = (
                "<!DOCTYPE html><html><head><title>Folder A</title></head>"
                "<body><header><h1 class='page-title'>Folder A</h1></header>"
                "<div class='page-body'>"
                "<figure class='link-to-page'><a href='Folder A/Child X 55555555555555555555555555555555.html'>Child X</a></figure>"
                "</div></body></html>"
            )
            _write_notion_zip(
                z1,
                "Root 11111111111111111111111111111111.html",
                "Root",
                extra_entries={
                    "Root/Folder A 22222222222222222222222222222222.html": folder_a_html,
                },
            )
            # Part2: 途中階層 Folder A 自身がルートになっている
            _write_notion_zip(
                z2,
                "Folder A 22222222222222222222222222222222.html",
                "Folder A",
                extra_entries={
                    "Folder A/Sub from Part2 44444444444444444444444444444444.html": (
                        "<!DOCTYPE html><html><head><title>Sub from Part2</title></head><body></body></html>"
                    )
                },
            )
            # Part3: パス階層を失った Child X が単体ルートになっている（Folder A からの相対参照で親特定）
            _write_notion_zip(
                z3,
                "Child X 55555555555555555555555555555555.html",
                "Child X",
            )

            root = MultiZipExtractor([z1, z2, z3]).extract_tree()
            self.assertEqual(root.title, "Root")
            self.assertFalse(getattr(root, "_is_virtual_container", False))
            self.assertEqual([c.title for c in root.children], ["Folder A"])
            folder_a = root.children[0]
            self.assertEqual(sorted(c.title for c in folder_a.children), ["Child X", "Sub from Part2"])

    def test_independent_subtree_zips_with_external_link_remain_separate_roots(self):
        """別サブツリーZIP間で外部 link-to-page があっても親子に誤統合されず並列ルートのまま維持されること"""
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "sub_a.zip")
            z2 = os.path.join(tmpdir, "sub_b.zip")
            _write_notion_zip(
                z1,
                "Subtree A 11111111111111111111111111111111.html",
                "Subtree A",
                body_html="<figure class='link-to-page'><a href='https://www.notion.so/22222222222222222222222222222222'>Subtree B</a></figure>",
            )
            _write_notion_zip(
                z2,
                "Subtree B 22222222222222222222222222222222.html",
                "Subtree B",
            )

            root = MultiZipExtractor([z1, z2]).extract_tree()
            self.assertTrue(getattr(root, "_is_virtual_container", False))
            self.assertEqual([c.title for c in root.children], ["Subtree A", "Subtree B"])

    def test_split_export_zips_hydrate_database_row_htmls_from_second_zip(self):
        """DBフォルダが複数ZIPにまたがった際、後半ZIP内のレコードHTML群がルートに迷い込まず全件DB行の本文/子ページへ統合されること"""
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")

            db_id = "22222222222222222222222222222222"
            db_html = (
                "<!DOCTYPE html><html><head><title>Tasks</title></head>"
                "<body><header><h1 class='page-title'>Tasks</h1></header></body></html>"
            )
            db_csv = "名前,状態\nRow 1,Open\nRow 2,WIP\nRow 3,Done\n".encode("utf-8-sig")
            row1_html = (
                "<!DOCTYPE html><html><head><title>Row 1</title></head>"
                "<body><header><h1 class='page-title'>Row 1</h1></header>"
                "<div class='page-body'><p>Body for Row 1</p></div></body></html>"
            )
            _write_notion_zip(
                z1,
                "Root 11111111111111111111111111111111.html",
                "Root",
                extra_entries={
                    f"Root/Tasks {db_id}.csv": db_csv,
                    f"Root/Tasks {db_id}.html": db_html,
                    "Root/Tasks/Row 1 aaaa1111111111111111111111111111.html": row1_html,
                },
            )

            row2_html = (
                "<!DOCTYPE html><html><head><title>Row 2</title></head>"
                "<body><header><h1 class='page-title'>Row 2</h1></header>"
                "<div class='page-body'><p>Body for Row 2</p></div></body></html>"
            )
            row2_sub_html = (
                "<!DOCTYPE html><html><head><title>Nested Sub</title></head>"
                "<body><header><h1 class='page-title'>Nested Sub</h1></header></body></html>"
            )
            row3_html = (
                "<!DOCTYPE html><html><head><title>Row 3</title></head>"
                "<body><header><h1 class='page-title'>Row 3</h1></header>"
                "<div class='page-body'><p>Body for Row 3</p></div></body></html>"
            )
            with zipfile.ZipFile(z2, "w") as zf:
                zf.writestr("Root/Tasks/Row 2 bbbb2222222222222222222222222222.html", row2_html)
                zf.writestr("Root/Tasks/Row 2/Nested Sub cccc3333333333333333333333333333.html", row2_sub_html)
                zf.writestr("Root/Tasks/Row 3 dddd4444444444444444444444444444.html", row3_html)

            root = MultiZipExtractor([z1, z2]).extract_tree()
            self.assertEqual(root.title, "Root")
            self.assertFalse(getattr(root, "_is_virtual_container", False))
            self.assertEqual([c.title for c in root.children], ["Tasks"])

            db_node = root.children[0]
            self.assertEqual(db_node.node_type, "database")
            self.assertEqual([r.title for r in db_node.children], ["Row 1", "Row 2", "Row 3"])
            self.assertTrue(all(r.node_type == "database_row" for r in db_node.children))

            r2 = db_node.children[1]
            r3 = db_node.children[2]
            self.assertEqual(r2.id, "bbbb2222-2222-2222-2222-222222222222")
            self.assertEqual(r3.id, "dddd4444-4444-4444-4444-444444444444")
            self.assertTrue(any("Body for Row 2" in str(b) for b in r2.blocks))
            self.assertTrue(any("Body for Row 3" in str(b) for b in r3.blocks))
            self.assertEqual([c.title for c in r2.children], ["Nested Sub"])

    def test_single_or_split_zip_with_db_csv_shallower_than_row_html_builds_database_root(self):
        """DBのHTMLが存在せず、CSVだけが最浅階層にありレコードHTMLがその配下にある場合でもDBが無視されず正しく構築されること"""
        from src.html_extractor import HtmlZipExtractor

        with tempfile.TemporaryDirectory() as tmpdir:
            z_single = os.path.join(tmpdir, "db_only.zip")
            db_id = "22222222222222222222222222222222"
            db_csv = "名前,状態\nRow 1,Open\nRow 2,Done\n".encode("utf-8-sig")
            r1_html = (
                "<!DOCTYPE html><html><head><title>Row 1</title></head>"
                "<body><header><h1 class='page-title'>Row 1</h1></header>"
                "<div class='page-body'><p>R1</p></div></body></html>"
            )
            r2_html = (
                "<!DOCTYPE html><html><head><title>Row 2</title></head>"
                "<body><header><h1 class='page-title'>Row 2</h1></header>"
                "<div class='page-body'><p>R2</p></div></body></html>"
            )
            with zipfile.ZipFile(z_single, "w") as zf:
                zf.writestr(f"Tasks {db_id}.csv", db_csv)
                zf.writestr("Tasks/Row 1 aaaa1111111111111111111111111111.html", r1_html)
                zf.writestr("Tasks/Row 2 bbbb2222222222222222222222222222.html", r2_html)

            tree = HtmlZipExtractor(z_single).extract_tree()
            self.assertEqual(tree.node_type, "database")
            self.assertEqual(tree.title, "Tasks")
            self.assertEqual([r.title for r in tree.children], ["Row 1", "Row 2"])
            self.assertTrue(all(r.node_type == "database_row" for r in tree.children))

            # 分割ZIPのPart2側にCSV+レコードHTMLのみ（DBのHTML無し）が入った場合もPart1のRoot配下にDBとして差し込まれること
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")
            _write_notion_zip(z1, "Root 11111111111111111111111111111111.html", "Root")
            with zipfile.ZipFile(z2, "w") as zf:
                zf.writestr(f"Root/Tasks {db_id}.csv", db_csv)
                zf.writestr("Root/Tasks/Row 1 aaaa1111111111111111111111111111.html", r1_html)
                zf.writestr("Root/Tasks/Row 2 bbbb2222222222222222222222222222.html", r2_html)

            merged = MultiZipExtractor([z1, z2]).extract_tree()
            self.assertEqual(merged.title, "Root")
            self.assertEqual(len(merged.children), 1)
            db_child = merged.children[0]
            self.assertEqual(db_child.node_type, "database")
            self.assertEqual(db_child.title, "Tasks")
            self.assertEqual([r.title for r in db_child.children], ["Row 1", "Row 2"])

    def test_unparented_shallower_mystery_folder_does_not_shadow_deeper_real_root_in_same_zip(self):
        """親HTML/CSV無しの謎フォルダ内の浅いHTMLがあっても、同ZIP内のより深い実ルート/サブツリーが無視されないこと"""
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")

            folder_a_html = (
                "<!DOCTYPE html><html><head><title>Folder A</title></head>"
                "<body><header><h1 class='page-title'>Folder A</h1></header></body></html>"
            )
            _write_notion_zip(
                z1,
                "RealRoot 11111111111111111111111111111111.html",
                "RealRoot",
                extra_entries={
                    "RealRoot/Folder A 22222222222222222222222222222222.html": folder_a_html,
                },
            )

            orphan_html = (
                "<!DOCTYPE html><html><head><title>Mystery Child</title></head>"
                "<body><header><h1 class='page-title'>Mystery Child</h1></header></body></html>"
            )
            sub_html = (
                "<!DOCTYPE html><html><head><title>Real Subpage</title></head>"
                "<body><header><h1 class='page-title'>Real Subpage</h1></header></body></html>"
            )
            with zipfile.ZipFile(z2, "w") as zf:
                # 謎フォルダ配下に depth=1 のHTMLがある一方、本来のページは depth=2 に存在する
                zf.writestr("MysteryFolder/Mystery Child 99999999999999999999999999999999.html", orphan_html)
                zf.writestr("RealRoot/Folder A/Real Subpage 33333333333333333333333333333333.html", sub_html)

            root = MultiZipExtractor([z1, z2]).extract_tree()
            self.assertTrue(getattr(root, "_is_virtual_container", False))
            self.assertEqual([c.title for c in root.children], ["Mystery Child", "RealRoot"])
            real_root = next(c for c in root.children if c.title == "RealRoot")
            self.assertEqual([c.title for c in real_root.children], ["Folder A"])
            self.assertEqual([c.title for c in real_root.children[0].children], ["Real Subpage"])

    def test_db_html_and_csv_in_different_zips_does_not_fail(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")
            root_html = (
                "<!DOCTYPE html><html><head><title>Root</title></head>"
                "<body><header><h1 class='page-title'>Root</h1></header>"
                "<a href='Root/Tasks%2022222222222222222222222222222222.html'>Tasks</a>"
                "</body></html>"
            )
            db_html = (
                "<!DOCTYPE html><html><head><title>Tasks</title></head>"
                "<body><header><h1 class='page-title'>Tasks</h1></header></body></html>"
            )
            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", root_html)
                zf.writestr("Root/Tasks 22222222222222222222222222222222.html", db_html)
            with zipfile.ZipFile(z2, "w") as zf:
                zf.writestr("Root/Tasks 22222222222222222222222222222222.csv", "Name,Status\nItem 1,Open\n")

            root = MultiZipExtractor([z1, z2]).extract_tree()
            self.assertEqual(root.title, "Root")
            self.assertEqual(len(root.children), 1)
            db_node = root.children[0]
            self.assertEqual(db_node.node_type, "database")
            self.assertEqual([r.title for r in db_node.children], ["Item 1"])

    def test_attachment_in_companion_zip_is_resolved(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")
            root_html = (
                "<!DOCTYPE html><html><head><title>Root</title></head>"
                "<body><header><h1 class='page-title'>Root</h1></header>"
                "<div class='page-body'>"
                "<figure class='image'><a href='Root/photo.png'><img src='Root/photo.png'/></a></figure>"
                "</div></body></html>"
            )
            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", root_html)
            with zipfile.ZipFile(z2, "w") as zf:
                zf.writestr("Root/photo.png", b"\x89PNG\r\n\x1a\nfake")

            root = MultiZipExtractor([z1, z2]).extract_tree()
            self.assertEqual(root.title, "Root")
            self.assertEqual(root.missing_zip_attachments, [])
            img_blocks = [b for b in root.blocks if b.get("type") == "image"]
            self.assertEqual(len(img_blocks), 1)
            self.assertEqual(img_blocks[0].get("_attachment_zip_path"), os.path.abspath(z2))
            self.assertEqual(img_blocks[0].get("_attachment_zip_entry"), "Root/photo.png")

    def test_multiprocess_parse_matches_single_process_and_logs_progress(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")

            def _page(title: str, body: str = "<p>hello</p>", props: str = "") -> str:
                return (
                    f"<!DOCTYPE html><html><head><title>{title}</title></head>"
                    f"<body><header><h1 class='page-title'>{title}</h1></header>"
                    f"{props}<div class='page-body'>{body}</div></body></html>"
                )

            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr(
                    "Root 11111111111111111111111111111111.html",
                    _page(
                        "Root",
                        "<figure class='image'><img src='Root/pic.png'/></figure>"
                        "<figure class='image'><img src='Root/missing.png'/></figure>",
                    ),
                )
                zf.writestr(
                    "Root/Tasks 22222222222222222222222222222222.html",
                    _page("Tasks", ""),
                )
                zf.writestr(
                    "Root/Tasks 22222222222222222222222222222222.csv",
                    "Name,Tags\nRow 1,Alpha\n",
                )
                zf.writestr(
                    "Root/Tasks/Row 1 33333333333333333333333333333333.html",
                    _page(
                        "Row 1",
                        "<p>row body</p>",
                        "<table class='properties'><tr class='property-row-multi_select'>"
                        "<th>Tags</th><td><span class='selected-value'>Alpha</span></td></tr></table>",
                    ),
                )
            with zipfile.ZipFile(z2, "w") as zf:
                zf.writestr("Root/pic.png", b"\x89PNG\r\n\x1a\nfake")
                for idx in range(4, 10):
                    uid = f"{idx}" * 32
                    zf.writestr(
                        f"Root/Child {idx} {uid}.html",
                        _page(f"Child {idx}"),
                    )

            prev_min = os.environ.get("NOTION_MIG_ZIP_MP_MIN_FILES")
            prev_workers = os.environ.get("NOTION_MIG_ZIP_WORKERS")
            try:
                os.environ["NOTION_MIG_ZIP_MP_MIN_FILES"] = "2"
                os.environ["NOTION_MIG_ZIP_WORKERS"] = "1"
                seq_root = MultiZipExtractor([z1, z2]).extract_tree()

                os.environ["NOTION_MIG_ZIP_WORKERS"] = "2"
                with self.assertLogs("src.html_extractor", level="INFO") as cm:
                    mp_root = MultiZipExtractor([z1, z2], max_workers=2).extract_tree()
            finally:
                if prev_min is None:
                    os.environ.pop("NOTION_MIG_ZIP_MP_MIN_FILES", None)
                else:
                    os.environ["NOTION_MIG_ZIP_MP_MIN_FILES"] = prev_min
                if prev_workers is None:
                    os.environ.pop("NOTION_MIG_ZIP_WORKERS", None)
                else:
                    os.environ["NOTION_MIG_ZIP_WORKERS"] = prev_workers

            joined_logs = "\n".join(cm.output)
            self.assertIn("HTMLマルチコア並列パース開始", joined_logs)
            self.assertIn("HTML解析進捗", joined_logs)
            self.assertIn("HTMLマルチコア並列パース完了", joined_logs)
            self.assertEqual(len(mp_root.missing_zip_attachments), 1)
            self.assertEqual(mp_root.missing_zip_attachments[0]["src"], "Root/missing.png")

            def _snapshot(node):
                return {
                    "id": node.id,
                    "title": node.title,
                    "node_type": node.node_type,
                    "schema": (node.properties or {}).get("schema"),
                    "block_types": [b.get("type") for b in (node.blocks or [])],
                    "att_paths": [
                        (b.get("_attachment_zip_path"), b.get("_attachment_zip_entry"))
                        for b in (node.blocks or [])
                        if b.get("_attachment_zip_entry")
                    ],
                    "children": sorted(
                        (_snapshot(c) for c in (node.children or [])),
                        key=lambda x: x["id"],
                    ),
                }

            self.assertEqual(_snapshot(mp_root), _snapshot(seq_root))

    def test_single_zip_multiprocess_matches_single_process_and_validates_workers(self):
        from src.html_extractor import HtmlZipExtractor

        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "single.zip")

            def _page(title: str, body: str = "<p>hello</p>") -> str:
                return (
                    f"<!DOCTYPE html><html><head><title>{title}</title></head>"
                    f"<body><header><h1 class='page-title'>{title}</h1></header>"
                    f"<div class='page-body'>{body}</div></body></html>"
                )

            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", _page("Root"))
                for idx in range(2, 8):
                    uid = f"{idx}" * 32
                    zf.writestr(f"Root/Sub {idx} {uid}.html", _page(f"Sub {idx}"))

            with self.assertRaises(ValueError):
                HtmlZipExtractor(z1, max_workers=0)
            with self.assertRaises(ValueError):
                MultiZipExtractor([z1], max_workers=0)

            prev_min = os.environ.get("NOTION_MIG_ZIP_MP_MIN_FILES")
            try:
                os.environ["NOTION_MIG_ZIP_MP_MIN_FILES"] = "2"
                seq_root = HtmlZipExtractor(z1, max_workers=1).extract_tree()
                mp_root = HtmlZipExtractor(z1, max_workers=2).extract_tree()
            finally:
                if prev_min is None:
                    os.environ.pop("NOTION_MIG_ZIP_MP_MIN_FILES", None)
                else:
                    os.environ["NOTION_MIG_ZIP_MP_MIN_FILES"] = prev_min

            self.assertEqual(seq_root.id, mp_root.id)
            self.assertEqual(
                sorted(c.id for c in seq_root.children),
                sorted(c.id for c in mp_root.children),
            )

    def test_deeper_descendant_in_same_zip_as_root_with_intermediate_in_other_zip(self):
        from scripts.verify_split_zip_coverage import inspect_split_zips

        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")

            def _page(title: str) -> str:
                return (
                    f"<!DOCTYPE html><html><head><title>{title}</title></head>"
                    f"<body><header><h1 class='page-title'>{title}</h1></header></body></html>"
                )

            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", _page("Root"))
                zf.writestr("Root/Middle/Leaf 33333333333333333333333333333333.html", _page("Leaf"))
                # 余剰ルート(Mystery)も入れて multi_block_root_page が返るケースを検証
                zf.writestr("MysteryFolder/Mystery 99999999999999999999999999999999.html", _page("Mystery"))
            with zipfile.ZipFile(z2, "w") as zf:
                zf.writestr("Root/Middle 22222222222222222222222222222222.html", _page("Middle"))

            tree = MultiZipExtractor([z1, z2]).extract_tree()
            self.assertTrue(getattr(tree, "_is_virtual_container", False))
            real_root = next(c for c in tree.children if c.title == "Root")
            self.assertEqual([c.title for c in real_root.children], ["Middle"])
            self.assertEqual([c.title for c in real_root.children[0].children], ["Leaf"])

            report = inspect_split_zips([z1, z2], "Root")
            self.assertTrue(report["extracted"]["target_root_found"])
            self.assertEqual(report["coverage"]["missing_under_root"], [])
            self.assertEqual(report["coverage"]["misplaced_under_root"], [])

    def test_duplicate_named_dbs_sharing_folder_with_duplicate_row_titles_do_not_leak_orphans(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "single.zip")

            def _page(title: str) -> str:
                return (
                    f"<!DOCTYPE html><html><head><title>{title}</title></head>"
                    f"<body><header><h1 class='page-title'>{title}</h1></header></body></html>"
                )

            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", _page("Root"))
                zf.writestr("Root/SameDB aaaa1111111111111111111111111111.csv", "Name,V\nWeekly,1\nWeekly,2\n")
                zf.writestr("Root/SameDB bbbb2222222222222222222222222222.csv", "Name,V\nWeekly,3\n")
                zf.writestr("Root/SameDB/Weekly cccc0001000000000000000000000001.html", _page("Weekly"))
                zf.writestr("Root/SameDB/Weekly cccc0002000000000000000000000002.html", _page("Weekly"))
                zf.writestr("Root/SameDB/Weekly cccc0003000000000000000000000003.html", _page("Weekly"))

            from src.html_extractor import HtmlZipExtractor

            root = HtmlZipExtractor(z1).extract_tree()
            self.assertEqual(root.id, "11111111-1111-1111-1111-111111111111")
            self.assertEqual(len(root.children), 2)
            row_ids = sorted(r.id for db in root.children for r in db.children)
            self.assertEqual(
                row_ids,
                [
                    "cccc0001-0000-0000-0000-000000000001",
                    "cccc0002-0000-0000-0000-000000000002",
                    "cccc0003-0000-0000-0000-000000000003",
                ],
            )

    def test_deeper_csv_db_under_existing_root_with_missing_mid_folder_is_kept(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")

            def _page(title: str) -> str:
                return (
                    f"<!DOCTYPE html><html><head><title>{title}</title></head>"
                    f"<body><header><h1 class='page-title'>{title}</h1></header></body></html>"
                )

            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", _page("Root"))
            with zipfile.ZipFile(z2, "w") as zf:
                # 謎フォルダ(depth=1)があり、本来のDBは MissingMid 経由で depth=2
                zf.writestr("Mystery/M 99999999999999999999999999999999.html", _page("M"))
                zf.writestr("Root/MissingMid/MyDB 22222222222222222222222222222222.csv", "Name\nRow1\n")
                zf.writestr("Root/MissingMid/MyDB/Row1 33333333333333333333333333333333.html", _page("Row1"))

            tree = MultiZipExtractor([z1, z2]).extract_tree()
            real_root = next(c for c in tree.children if c.title == "Root")
            self.assertEqual([c.title for c in real_root.children], ["MyDB"])
            self.assertEqual([r.id for r in real_root.children[0].children], ["33333333-3333-3333-3333-333333333333"])

    def test_split_db_with_identical_title_empty_body_rows_does_not_collapse_ids(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")

            def _page(title: str) -> str:
                return (
                    f"<!DOCTYPE html><html><head><title>{title}</title></head>"
                    f"<body><header><h1 class='page-title'>{title}</h1></header></body></html>"
                )

            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", _page("Root"))
                zf.writestr("Root/Logs 22222222222222222222222222222222.csv", "Name,V\nSame,1\nSame,2\nSame,3\n")
                zf.writestr("Root/Logs/Same aaaa0001000000000000000000000001.html", _page("Same"))
            with zipfile.ZipFile(z2, "w") as zf:
                zf.writestr("Root/Logs/Same aaaa0002000000000000000000000002.html", _page("Same"))
                zf.writestr("Root/Logs/Same aaaa0003000000000000000000000003.html", _page("Same"))

            tree = MultiZipExtractor([z1, z2]).extract_tree()
            self.assertEqual(tree.title, "Root")
            db_node = tree.children[0]
            self.assertEqual(
                sorted(r.id for r in db_node.children),
                [
                    "aaaa0001-0000-0000-0000-000000000001",
                    "aaaa0002-0000-0000-0000-000000000002",
                    "aaaa0003-0000-0000-0000-000000000003",
                ],
            )

    def test_real_page_is_not_swallowed_by_external_deeper_csv_root(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")

            def _page(title: str) -> str:
                return (
                    f"<!DOCTYPE html><html><head><title>{title}</title></head>"
                    f"<body><header><h1 class='page-title'>{title}</h1></header></body></html>"
                )

            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", _page("Root"))
                # 謎フォルダ配下の外部DB CSV（depth=2 > min_depth=0）が、実ページのID(3333...)を行として参照している
                zf.writestr("ExtTop/ExtMid/ExtDB 99999999999999999999999999999999.csv", "Name\nSharedTarget\n")
                zf.writestr("ExtTop/ExtMid/ExtDB/SharedTarget 33333333333333333333333333333333.html", _page("SharedTarget"))
            with zipfile.ZipFile(z2, "w") as zf:
                zf.writestr("Root/SharedTarget 33333333333333333333333333333333.html", _page("SharedTarget"))

            tree = MultiZipExtractor([z1, z2]).extract_tree()
            self.assertEqual(tree.title, "Root")
            self.assertEqual([c.id for c in tree.children], ["33333333-3333-3333-3333-333333333333"])

    def test_real_page_attached_via_ref_to_external_deeper_csv_is_not_dropped(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")

            def _page(title: str, body: str = "") -> str:
                return (
                    f"<!DOCTYPE html><html><head><title>{title}</title></head>"
                    f"<body><header><h1 class='page-title'>{title}</h1></header>{body}</body></html>"
                )

            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", _page("Root"))
                # 外部謎フォルダ配下のDBが、Root配下の子ページ(4444...)へのリンクを伴うか、あるいはフォルダ階層一致で参照している
                zf.writestr("ExtTop/ExtMid/ExtDB 99999999999999999999999999999999.csv", "Name\nRow1\n")
                zf.writestr(
                    "ExtTop/ExtMid/ExtDB/Row1 88888888888888888888888888888888.html",
                    _page("Row1", "<a href='Row1/ChildPage%2044444444444444444444444444444444.html'>Child</a>"),
                )
            with zipfile.ZipFile(z2, "w") as zf:
                zf.writestr("Root/ChildPage 44444444444444444444444444444444.html", _page("ChildPage"))

            tree = MultiZipExtractor([z1, z2]).extract_tree()
            self.assertEqual(tree.title, "Root")
            self.assertEqual([c.id for c in tree.children], ["44444444-4444-4444-4444-444444444444"])

    def test_step2_redirect_preserves_descendants_when_parent_merges_into_csv_row_stub(self):
        """Step 2 同一パス内で DB レコードHTMLが既存 CSV スタブへ統合された後、その配下の子DB/子ページがゾンビノードへ吸い込まれず生存すること。"""
        from src.html_extractor import normalize_id

        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")
            z3 = os.path.join(tmpdir, "part3.zip")

            def _page(title: str, body: str = "") -> str:
                return (
                    f"<!DOCTYPE html><html><head><title>{title}</title></head>"
                    f"<body><header><h1 class='page-title'>{title}</h1></header>{body}</body></html>"
                )

            # Part 1: Root -> ParentDB (CSVのみ。RowAlphaは未補完の合成ID _row_0)
            #         さらに別パスの孫DB (SubDB) が Part 1 に含まれる（deeper_csv=True で ordered_roots 後半に並ぶ）
            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", _page("Root"))
                zf.writestr("Root/ParentDB 22222222222222222222222222222222.csv", "Name\nRowAlpha\n")
                zf.writestr(
                    "Root/ParentDB/RowAlpha/SubDB 44444444444444444444444444444444.csv",
                    "Name\nGrandChildTask\n",
                )
            # Part 2: RowAlpha の HTML 本体（Part 1 の ParentDB の _row_0 スタブと Step 2 で統合される）
            with zipfile.ZipFile(z2, "w") as zf:
                zf.writestr(
                    "Root/ParentDB/RowAlpha 33333333333333333333333333333333.html",
                    _page("RowAlpha", "<p>Body of RowAlpha</p>"),
                )
            # Part 3: SubDB 配下のレコード HTML と RowAlpha 直下の子ページ HTML
            with zipfile.ZipFile(z3, "w") as zf:
                zf.writestr(
                    "Root/ParentDB/RowAlpha/SubDB/GrandChildTask 55555555555555555555555555555555.html",
                    _page("GrandChildTask", "<p>Deep task body</p>"),
                )
                zf.writestr(
                    "Root/ParentDB/RowAlpha/SiblingNote 66666666666666666666666666666666.html",
                    _page("SiblingNote", "<p>Note body</p>"),
                )

            tree = MultiZipExtractor([z1, z2, z3]).extract_tree()
            self.assertEqual(tree.title, "Root")

            collected_ids = {}
            def _walk(n):
                collected_ids[normalize_id(n.id)] = n
                for c in n.children:
                    _walk(c)
            _walk(tree)

            self.assertIn("22222222-2222-2222-2222-222222222222", collected_ids)
            self.assertIn("33333333-3333-3333-3333-333333333333", collected_ids)
            self.assertIn("44444444-4444-4444-4444-444444444444", collected_ids)
            self.assertIn("55555555-5555-5555-5555-555555555555", collected_ids)
            self.assertIn("66666666-6666-6666-6666-666666666666", collected_ids)

            sub_db = collected_ids["44444444-4444-4444-4444-444444444444"]
            self.assertEqual(sub_db.node_type, "database")
            self.assertEqual([c.id for c in sub_db.children], ["55555555-5555-5555-5555-555555555555"])

    def test_normalize_id_preserves_synthetic_row_suffix_and_prevents_db_row_collision(self):
        """合成レコードID (<db_uuid>_row_N) が DB 本体の UUID と衝突して DB が database_row に潰されないこと。"""
        from src.html_extractor import normalize_id

        db_id = "12345678-1234-1234-1234-1234567890ab"
        row0_id = f"{db_id}_row_0"
        row1_id = f"{db_id}_row_1"
        self.assertEqual(normalize_id(db_id), db_id)
        self.assertEqual(normalize_id(row0_id), row0_id)
        self.assertEqual(normalize_id(row1_id), row1_id)
        self.assertNotEqual(normalize_id(db_id), normalize_id(row0_id))

        # Step 1 で DB の子 _row_0 が nested_by_id[db_id] を乗っ取らないことを直接検証
        from src.extractor import PageNode

        parent_root = PageNode(id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", title="Parent", node_type="page")
        db_in_parent = PageNode(id=db_id, title="ChecklistDB", node_type="database")
        db_in_parent.children.append(PageNode(id=row0_id, title="Item 0", node_type="database_row"))
        db_in_parent.children.append(PageNode(id=row1_id, title="Item 1", node_type="database_row"))
        parent_root.children.append(db_in_parent)

        dup_db_root = PageNode(id=db_id, title="ChecklistDB", node_type="database")
        dup_db_root.children.append(PageNode(id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", title="Item 2", node_type="database_row"))

        merged = MultiZipExtractor._merge_split_zip_roots([parent_root, dup_db_root])
        self.assertEqual(len(merged), 1)
        merged_db = merged[0].children[0]
        self.assertEqual(merged_db.node_type, "database")
        child_ids = [c.id for c in merged_db.children]
        self.assertIn(row0_id, child_ids)
        self.assertIn(row1_id, child_ids)
        self.assertIn("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", child_ids)

    def test_untitled_html_with_leading_space_uuid_does_not_claim_parent_directory(self):
        """先頭スペース+UUIDの無題HTML (` <uuid>.html`) が親ディレクトリ自身を子フォルダとして誤認・乗っ取りしないこと。"""
        from src.html_extractor import HtmlZipExtractor

        cands = HtmlZipExtractor._compute_child_dir_candidates(
            "Root/ParentSub/ 33333333333333333333333333333333.html"
        )
        self.assertNotIn("Root/ParentSub/", cands)
        self.assertNotIn("Root/ParentSub", [c.rstrip("/") for c in cands])

        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")

            def _page(title: str, body: str = "") -> str:
                return (
                    f"<!DOCTYPE html><html><head><title>{title}</title></head>"
                    f"<body><header><h1 class='page-title'>{title}</h1></header>{body}</body></html>"
                )

            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", _page("Root"))
                zf.writestr("Root/ParentSub 22222222222222222222222222222222.html", _page("ParentSub"))
                zf.writestr(
                    "Root/ParentSub/ 33333333333333333333333333333333.html",
                    _page("Untitled"),
                )
            with zipfile.ZipFile(z2, "w") as zf:
                zf.writestr("Root/ParentSub/SiblingDB 44444444444444444444444444444444.csv", "Name\nRow1\n")
                zf.writestr(
                    "Root/ParentSub/SiblingPage 55555555555555555555555555555555.html",
                    _page("SiblingPage"),
                )

            tree = MultiZipExtractor([z1, z2]).extract_tree()
            self.assertEqual(tree.title, "Root")
            self.assertFalse(getattr(tree, "_is_virtual_container", False))
            self.assertEqual([c.id for c in tree.children], ["22222222-2222-2222-2222-222222222222"])
            parent_sub = tree.children[0]
            child_ids = {c.id for c in parent_sub.children}
            self.assertEqual(
                child_ids,
                {
                    "33333333-3333-3333-3333-333333333333",
                    "44444444-4444-4444-4444-444444444444",
                    "55555555-5555-5555-5555-555555555555",
                },
            )
            untitled_node = next(
                c for c in parent_sub.children if c.id == "33333333-3333-3333-3333-333333333333"
            )
            self.assertEqual(untitled_node.children, [])

    def test_ancestor_short_uuid_mismatch_between_split_zips_reattaches_safely(self):
        """分割ZIP間で途中階層の短縮UUID有無が異なっても結合され、異なる短縮UUID同士は誤結合しないこと。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")

            def _page(title: str, body: str = "") -> str:
                return (
                    f"<!DOCTYPE html><html><head><title>{title}</title></head>"
                    f"<body><header><h1 class='page-title'>{title}</h1></header>{body}</body></html>"
                )

            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", _page("Root"))
                zf.writestr(
                    "Root/MeetDB aaaa1111aaaa1111aaaa1111aaaa1111.csv",
                    "Name\nMeet\nMeet\n",
                )
                zf.writestr(
                    "Root/MeetDB aaaa-1111/Meet bbbb2222bbbb2222bbbb2222bbbb2222.html",
                    _page("Meet"),
                )
                zf.writestr(
                    "Root/MeetDB aaaa-1111/Meet bbbb-2222/Cases cccc3333cccc3333cccc3333cccc3333.csv",
                    "Name\nCaseA\n",
                )
                zf.writestr(
                    "Root/MeetDB aaaa-1111/Meet dddd4444dddd4444dddd4444dddd4444.html",
                    _page("Meet"),
                )
                zf.writestr(
                    "Root/MeetDB aaaa-1111/Meet dddd-4444/Cases eeee5555eeee5555eeee5555eeee5555.csv",
                    "Name\nCaseB\n",
                )

            with zipfile.ZipFile(z2, "w") as zf:
                # 1) 途中階層 MeetDB の短縮UUID (aaaa-1111) が欠落しているが Meet bbbb-2222 は一致 -> Cases(cccc) 配下へ
                zf.writestr(
                    "Root/MeetDB/Meet bbbb-2222/Cases/CaseA 11112222333344445555666677778888.html",
                    _page("CaseA", "<p>BodyA</p>"),
                )
                # 2) MeetDB・Meet 両方の短縮UUIDが欠落しているが、CSV行タイトル一致 (CaseB) で Cases(eeee) 配下へ解決
                zf.writestr(
                    "Root/MeetDB/Meet/Cases/CaseB 99990000111122223333444455556666.html",
                    _page("CaseB", "<p>BodyB</p>"),
                )
                # 3) 同一階層に異なる短縮UUID (ffff-9999) を持つ別フォルダは bbbb-2222 / dddd-4444 と誤結合されない
                zf.writestr(
                    "Root/MeetDB/Meet ffff-9999/Cases/OtherCase 77778888999900001111222233334444.html",
                    _page("OtherCase", "<p>Other</p>"),
                )

            tree = MultiZipExtractor([z1, z2]).extract_tree()
            self.assertTrue(getattr(tree, "_is_virtual_container", False))
            root_node = next(c for c in tree.children if c.id == "11111111-1111-1111-1111-111111111111")

            by_id = {}
            def _walk(n):
                by_id[n.id] = n
                for c in n.children:
                    _walk(c)
            _walk(root_node)

            cases_c = by_id["cccc3333-cccc-3333-cccc-3333cccc3333"]
            cases_e = by_id["eeee5555-eeee-5555-eeee-5555eeee5555"]
            self.assertEqual([c.id for c in cases_c.children], ["11112222-3333-4444-5555-666677778888"])
            self.assertEqual([c.id for c in cases_e.children], ["99990000-1111-2222-3333-444455556666"])
            # ffff-9999 配下の OtherCase は Meet bbbb-2222 / dddd-4444 に誤結合されていないこと
            self.assertNotIn("77778888-9999-0000-1111-222233334444", by_id)

    def test_trailing_space_dir_and_actual_ancestor_short_uid_tiebreak(self):
        """ディレクトリ名末尾スペースの吸収、および先祖フォルダ無印時にツリー上の実先祖 Short-UUID で正しい親DBを選ぶこと。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            z1 = os.path.join(tmpdir, "part1.zip")
            z2 = os.path.join(tmpdir, "part2.zip")

            def _page(title: str, body: str = "") -> str:
                return (
                    f"<!DOCTYPE html><html><head><title>{title}</title></head>"
                    f"<body><header><h1 class='page-title'>{title}</h1></header>{body}</body></html>"
                )

            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", _page("Root"))
                # 1) 末尾スペースを含むタイトル（CSVファイル名は空白が剥がれるがフォルダ名には末尾スペースが残るケース）
                zf.writestr(
                    "Root/Service 7900  aaaa1111aaaa1111aaaa1111aaaa1111.csv",
                    "Name\nItemA\n",
                )
                # 2) 同名タスク行配下の同名 Progress DB（両方とも Part1 内では親フォルダが無印 Task/）
                zf.writestr(
                    "Root/Tasks bbbb2222bbbb2222bbbb2222bbbb2222.csv",
                    "Name\nTask\nTask\n",
                )
                zf.writestr(
                    "Root/Tasks/Task 1a1a0001111111111111111111110001.html",
                    _page("Task"),
                )
                zf.writestr(
                    "Root/Tasks/Task 1a1a-0001/Progress cccc1111cccc1111cccc1111cccc0001.csv",
                    "Name\nLog\n",
                )
                zf.writestr(
                    "Root/Tasks/Task 2b2b0002222222222222222222220002.html",
                    _page("Task"),
                )
                zf.writestr(
                    "Root/Tasks/Task 2b2b-0002/Progress cccc2222cccc2222cccc2222cccc0002.csv",
                    "Name\nLog\n",
                )

            with zipfile.ZipFile(z2, "w") as zf:
                zf.writestr(
                    "Root/Service 7900 /ItemA dddd1111dddd1111dddd1111dddd1111.html",
                    _page("ItemA", "<p>BodyA</p>"),
                )
                # Part2 では Part1 と同じタスクに所属するが、親側の Progress DB パスは親フォルダの Short-UUID で区別が必要
                # （Step2 内の canon_dir 上はどちらも Root/Tasks/Task/Progress になる状況を先祖短縮UUIDを消して再現するため、
                #  さらに1階層挟んで Task 1a1a-0001 側 vs Task 2b2b-0002 側を分岐させる）
                zf.writestr(
                    "Root/Tasks/Task 2b2b-0002/Progress/Log eeee2222eeee2222eeee2222eeee0002.html",
                    _page("Log", "<p>LogB</p>"),
                )

            # さらに Task 側の親フォルダが無印だった場合を検証するため、Progress CSV を無印 Task フォルダに置いた追加ケース
            z3 = os.path.join(tmpdir, "part3.zip")
            z4 = os.path.join(tmpdir, "part4.zip")
            with zipfile.ZipFile(z3, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", _page("Root"))
                zf.writestr(
                    "Root/Parent 1a1a0001111111111111111111110001.html",
                    _page("Parent", "<a href='Parent/Progress%201a1a1111111111111111111111110001.html'>P1</a>"),
                )
                zf.writestr(
                    "Root/Parent 2b2b0002222222222222222222220002.html",
                    _page("Parent", "<a href='Parent/Progress%202b2b2222222222222222222222220002.html'>P2</a>"),
                )
                zf.writestr(
                    "Root/Parent/Progress 1a1a1111111111111111111111110001.csv",
                    "Name\nSameTitle\n",
                )
                zf.writestr(
                    "Root/Parent/Progress 2b2b2222222222222222222222220002.csv",
                    "Name\nSameTitle\n",
                )
            with zipfile.ZipFile(z4, "w") as zf:
                zf.writestr(
                    "Root/Parent 2b2b-0002/Progress/SameTitle ffff2222ffff2222ffff2222ffff0002.html",
                    _page("SameTitle", "<p>Match2</p>"),
                )

            tree = MultiZipExtractor([z1, z2]).extract_tree()
            self.assertFalse(getattr(tree, "_is_virtual_container", False))
            by_id = {}
            def _walk(n):
                by_id[n.id] = n
                for c in n.children:
                    _walk(c)
            _walk(tree)
            self.assertIn("dddd1111-dddd-1111-dddd-1111dddd1111", by_id)
            self.assertIn("eeee2222-eeee-2222-eeee-2222eeee0002", by_id)

            tree2 = MultiZipExtractor([z3, z4]).extract_tree()
            self.assertFalse(getattr(tree2, "_is_virtual_container", False))
            by_id2 = {}
            def _walk2(n):
                by_id2[n.id] = n
                for c in n.children:
                    _walk2(c)
            _walk2(tree2)
            prog2 = by_id2["2b2b2222-2222-2222-2222-222222220002"]
            self.assertEqual([c.id for c in prog2.children], ["ffff2222-ffff-2222-ffff-2222ffff0002"])

    def test_bundle_zip_wrapping_split_zips_is_unpacked_cached_and_integrated(self):
        """分割エクスポートZIPをまとめた外側ZIPをそのまま渡しても透過展開・キャッシュ・統合抽出できること。"""
        from src.html_extractor import HtmlZipExtractor, expand_bundle_zips
        from scripts.verify_split_zip_coverage import inspect_split_zips
        import plan_tree

        with tempfile.TemporaryDirectory() as tmpdir:
            p1 = os.path.join(tmpdir, "ExportBlock-1111-Part-1.zip")
            p2 = os.path.join(tmpdir, "ExportBlock-1111-Part-2.zip")
            outer_zip = os.path.join(tmpdir, "notion_bundle_export.zip")

            def _page(title: str, body: str = "") -> str:
                return (
                    f"<!DOCTYPE html><html><head><title>{title}</title></head>"
                    f"<body><header><h1 class='page-title'>{title}</h1></header>{body}</body></html>"
                )

            with zipfile.ZipFile(p1, "w") as zf:
                zf.writestr("Root 11111111111111111111111111111111.html", _page("Root"))
            with zipfile.ZipFile(p2, "w") as zf:
                zf.writestr(
                    "Root/ChildPage 22222222222222222222222222222222.html",
                    _page("ChildPage", "<p>Hello</p>"),
                )

            with zipfile.ZipFile(outer_zip, "w") as zf:
                zf.write(p1, arcname="ExportBlock-1111-Part-1.zip")
                zf.write(p2, arcname="nested/ExportBlock-1111-Part-2.zip")
                # macOS リソースフォークや .DS_Store が混在してもまとめZIPとして扱えること
                zf.writestr("__MACOSX/._ExportBlock-1111-Part-1.zip", b"junk")
                zf.writestr(".DS_Store", b"junk")

            # 元パートファイルを消しても外側ZIPのみで動くことを確認
            os.remove(p1)
            os.remove(p2)

            unpacked_1 = expand_bundle_zips([outer_zip])
            self.assertEqual(len(unpacked_1), 2)
            self.assertTrue(all(os.path.isfile(p) for p in unpacked_1))
            mtime_first = os.stat(unpacked_1[0]).st_mtime_ns

            # 2回目はキャッシュ再利用（再書き込みされない）
            unpacked_2 = expand_bundle_zips([outer_zip])
            self.assertEqual(unpacked_1, unpacked_2)
            self.assertEqual(os.stat(unpacked_2[0]).st_mtime_ns, mtime_first)

            # MultiZipExtractor / HtmlZipExtractor どちらに直接渡しても統合抽出できること
            tree_multi = MultiZipExtractor([outer_zip]).extract_tree()
            self.assertEqual(tree_multi.title, "Root")
            self.assertEqual([c.id for c in tree_multi.children], ["22222222-2222-2222-2222-222222222222"])

            tree_single = HtmlZipExtractor(outer_zip).extract_tree()
            self.assertEqual(tree_single.title, "Root")
            self.assertEqual([c.id for c in tree_single.children], ["22222222-2222-2222-2222-222222222222"])

            # verify_split_zip_coverage もまとめZIPをそのまま検査できること
            cov_report = inspect_split_zips([outer_zip], "Root")
            self.assertTrue(cov_report["extracted"]["target_root_found"])
            self.assertEqual(cov_report["coverage"]["missing_under_root"], [])
            self.assertEqual(cov_report["coverage"]["misplaced_under_root"], [])

            # plan_tree --stats-only もまとめZIPで動作すること
            out_dir = os.path.join(tmpdir, "plan_stats")
            rc = plan_tree.main(["--zip", outer_zip, "--stats-only", "--output-dir", out_dir])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.isfile(os.path.join(out_dir, "zip_stats.md")))

    def test_bundle_zip_does_not_misidentify_attachment_archives_or_regular_exports(self):
        """添付アーカイブのみが入ったZIPや通常のHTML入りZIPはまとめZIPとして展開されないこと。"""
        from src.html_extractor import expand_bundle_zips

        with tempfile.TemporaryDirectory() as tmpdir:
            # 1) HTMLと添付ZIPが両方入った通常エクスポートZIP
            regular_zip = os.path.join(tmpdir, "regular.zip")
            att_inner = os.path.join(tmpdir, "att_inner.zip")
            with zipfile.ZipFile(att_inner, "w") as zf:
                zf.writestr("readme.txt", "attachment content")
            with zipfile.ZipFile(regular_zip, "w") as zf:
                zf.writestr("Page 11111111111111111111111111111111.html", "<html><title>Page</title></html>")
                zf.write(att_inner, arcname="Page/attachment.zip")

            self.assertEqual(expand_bundle_zips([regular_zip]), [regular_zip])

            # 2) 中身がすべて .zip だが HTML/CSV を一切含まない純粋な添付アーカイブ集
            att_only_bundle = os.path.join(tmpdir, "attachments_archive.zip")
            with zipfile.ZipFile(att_only_bundle, "w") as zf:
                zf.write(att_inner, arcname="part_a.zip")
                zf.write(att_inner, arcname="part_b.zip")

            self.assertEqual(expand_bundle_zips([att_only_bundle]), [att_only_bundle])

    def test_non_utf8_and_utf16_bom_html_decodes_cleanly(self):
        """UTF-16 LE BOM (0xff 0xfe) や不正バイト列 (0xff) を含む HTML が例外なく抽出できること。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            zp = os.path.join(tmpdir, "encoding.zip")
            root_html = (
                "<html><head><title>Root Page</title></head>"
                "<body><div class='page-body'><p>hello</p></div></body></html>"
            )
            utf16_html = (
                "<html><head><title>UTF16 Page</title></head>"
                "<body><div class='page-body'><p>日本語</p></div></body></html>"
            ).encode("utf-16")
            bad_bytes_html = b"\xff<html><head><title>Raw 0xFF</title></head><body><div class='page-body'><p>ok</p></div></body></html>"
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr("Root Page 11111111111111111111111111111111.html", root_html)
                zf.writestr("Root Page/UTF16 Page 22222222222222222222222222222222.html", utf16_html)
                zf.writestr("Root Page/Raw FF 33333333333333333333333333333333.html", bad_bytes_html)

            tree = MultiZipExtractor([zp]).extract_tree()
            child_titles = {c.title for c in tree.children}
            self.assertIn("UTF16 Page", child_titles)
            self.assertIn("Raw 0xFF", child_titles)

    def test_merge_split_zip_roots_disambiguates_same_name_sibling_dbs_with_unsuffixed_folder(self):
        """同名兄弟DBが同一の無印フォルダを共有していても、先着1件へ誤投入せず ID/ref/CSVタイトルで振り分けること。"""
        from src.extractor import PageNode

        id_2025 = "1c6d000000000000000000000000a393"
        id_2024 = "1f87000000000000000000000000fcd4"
        parent = PageNode(id="00000000000000000000000000000001", title="Parent", node_type="page")

        db_2025 = PageNode(id=id_2025, title="同名DB", node_type="database")
        setattr(db_2025, "_child_dir_candidates", ["Parent/同名DB 1c6d-a393/", "Parent/同名DB/"])
        db_2025.children.append(PageNode(id=f"{id_2025}_row_0", title="Row2025A", node_type="database_row"))

        db_2024 = PageNode(id=id_2024, title="同名DB", node_type="database")
        setattr(db_2024, "_child_dir_candidates", ["Parent/同名DB 1f87-fcd4/", "Parent/同名DB/"])
        setattr(db_2024, "_child_dir_ref_ids", {"aaaa0000000000000000000000000002"})
        db_2024.children.append(PageNode(id=f"{id_2024}_row_0", title="Row2024B", node_type="database_row"))
        db_2024.children.append(PageNode(id=f"{id_2024}_row_1", title="Row2024C", node_type="database_row"))

        parent.children = [db_2025, db_2024]

        # 分割ZIPの無印フォルダ (Parent/同名DB/) に置かれた各DB行HTML
        orphan_2025a = PageNode(id="aaaa0000000000000000000000000001", title="Row2025A", node_type="page")
        setattr(orphan_2025a, "_source_html_path", "Parent/同名DB/Row2025A aaaa0000000000000000000000000001.html")

        orphan_2024b = PageNode(id="aaaa0000000000000000000000000002", title="Row2024B", node_type="page")
        setattr(orphan_2024b, "_source_html_path", "Parent/同名DB/Row2024B aaaa0000000000000000000000000002.html")

        orphan_2024c = PageNode(id="aaaa0000000000000000000000000003", title="Row2024C", node_type="page")
        setattr(orphan_2024c, "_source_html_path", "Parent/同名DB/Row2024C aaaa0000000000000000000000000003.html")

        merged = MultiZipExtractor._merge_split_zip_roots([parent, orphan_2025a, orphan_2024b, orphan_2024c])
        self.assertEqual(len(merged), 1)
        out_2025, out_2024 = merged[0].children
        self.assertEqual([c.id for c in out_2025.children], ["aaaa0000000000000000000000000001"])
        self.assertEqual(
            [c.id for c in out_2024.children],
            ["aaaa0000000000000000000000000002", "aaaa0000000000000000000000000003"],
        )

    def test_single_zip_same_name_sibling_dbs_do_not_steal_rows_in_shared_unsuffixed_folder(self):
        """単独ZIPで同名兄弟DBが無印フォルダを共有しても、他方DBの行HTMLを部分一致や二重消費で奪わないこと。"""
        id_db1 = "1c6d000000000000000000000000a393"
        id_db2 = "1f87000000000000000000000000fcd4"
        row_db2_id = "bbbb0000000000000000000000000002"
        row_db1_id = "bbbb0000000000000000000000000001"
        with tempfile.TemporaryDirectory() as tmpdir:
            zp = os.path.join(tmpdir, "single.zip")
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr(
                    "Parent 00000000000000000000000000000001.html",
                    "<html><head><title>Parent</title></head><body><div class='page-body'></div></body></html>",
                )
                # DB1 は短いタイトル「テスト」を持ち、DB2 は「テスト計画」を持つ
                zf.writestr(f"Parent/同名DB {id_db1}.csv", "Name\nテスト\n")
                zf.writestr(f"Parent/同名DB {id_db2}.csv", "Name\nテスト計画\n")
                zf.writestr(
                    f"Parent/同名DB {id_db1}.html",
                    (
                        "<html><head><title>同名DB</title></head><body><table>"
                        f"<tr><td class='cell-title'><a data-notion-page-id='{row_db1_id}' href='同名DB/テスト {row_db1_id}.html'>テスト</a></td></tr>"
                        "</table></body></html>"
                    ),
                )
                zf.writestr(
                    f"Parent/同名DB {id_db2}.html",
                    (
                        "<html><head><title>同名DB</title></head><body><table>"
                        f"<tr><td class='cell-title'><a data-notion-page-id='{row_db2_id}' href='同名DB/テスト計画 {row_db2_id}.html'>テスト計画</a></td></tr>"
                        "</table></body></html>"
                    ),
                )
                zf.writestr(
                    f"Parent/同名DB/テスト {row_db1_id}.html",
                    "<html><head><title>テスト</title></head><body><div class='page-body'><p>DB1本文</p></div></body></html>",
                )
                zf.writestr(
                    f"Parent/同名DB/テスト計画 {row_db2_id}.html",
                    "<html><head><title>テスト計画</title></head><body><div class='page-body'><p>DB2本文</p></div></body></html>",
                )

            tree = MultiZipExtractor([zp]).extract_tree()
            db_map = {c.id.replace("-", "").lower(): c for c in tree.children}
            self.assertIn(id_db1, db_map)
            self.assertIn(id_db2, db_map)
            self.assertEqual([r.id.replace("-", "").lower() for r in db_map[id_db1].children], [row_db1_id])
            self.assertEqual([r.id.replace("-", "").lower() for r in db_map[id_db2].children], [row_db2_id])
            # それぞれの本文が正しく独立していること
            self.assertIn("DB1本文", str(db_map[id_db1].children[0].blocks))
            self.assertIn("DB2本文", str(db_map[id_db2].children[0].blocks))

    def test_single_zip_competing_sibling_pages_do_not_duplicate_consumed_child_db(self):
        """同名兄弟ページが無印フォルダを共有しても、消費済み子DBファイルを二重構築しないこと。"""
        shared_db_id = "aaaa1111222233334444555566667777"
        with tempfile.TemporaryDirectory() as tmpdir:
            zp = os.path.join(tmpdir, "dup_child_db.zip")
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr(
                    "Root 00000000000000000000000000000001.html",
                    "<html><head><title>Root</title></head><body><div class='page-body'></div></body></html>",
                )
                # 両方の兄弟ページ本文に「無題」という文字が含まれており、共有フォルダ Root/新宿オフィス/ を走査する
                for sid in ("11111111111111111111111111111111", "22222222222222222222222222222222"):
                    zf.writestr(
                        f"Root/新宿オフィス {sid}.html",
                        "<html><head><title>新宿オフィス</title></head><body><div class='page-body'><p>無題を参照</p></div></body></html>",
                    )
                zf.writestr(f"Root/新宿オフィス/無題 {shared_db_id}.csv", "Name\nRow1\n")
                zf.writestr(
                    f"Root/新宿オフィス/無題 {shared_db_id}.html",
                    "<html><head><title>新宿オフィス</title></head><body><div class='page-body'></div></body></html>",
                )

            tree = MultiZipExtractor([zp]).extract_tree()
            found_dbs = []

            def _walk(n):
                if getattr(n, "node_type", "") == "database":
                    found_dbs.append(n)
                for c in (getattr(n, "children", None) or []):
                    _walk(c)

            _walk(tree)
            self.assertEqual(len(found_dbs), 1)


if __name__ == "__main__":
    unittest.main()
