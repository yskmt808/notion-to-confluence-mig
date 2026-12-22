import os
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from src.extractor import PageNode
from src.step1_cache import (
    default_step1_cache_path,
    load_step1_cache,
    save_step1_cache,
)


class TestStep1Cache(unittest.TestCase):
    def test_save_and_load_cache_and_invalidate_on_zip_change(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = os.path.join(tmpdir, "export.zip")
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html><title>Root</title></html>")

            cache_path = default_step1_cache_path([zip_path])
            tree = PageNode(id="root-1", title="Root", node_type="page", children=[
                PageNode(id="child-1", title="Child 1", node_type="page"),
            ])

            self.assertTrue(save_step1_cache(cache_path, [zip_path], tree))
            loaded = load_step1_cache(cache_path, [zip_path])
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.title, "Root")
            self.assertEqual(loaded.children[0].id, "child-1")

            # Modify ZIP -> cache must invalidate
            time.sleep(0.01)
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html><title>Root Modified</title><body>updated</body></html>")
            self.assertIsNone(load_step1_cache(cache_path, [zip_path]))

    def test_migrate_cli_reuses_step1_cache_across_runs_and_respects_flags(self):
        import migrate

        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "sample.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            cache_path = Path(tmpdir) / "custom_step1.pkl"

            full_tree = PageNode(
                id="root-000",
                title="Workspace Root",
                node_type="page",
                children=[
                    PageNode(id="sub-a", title="Subtree A", node_type="page"),
                    PageNode(id="sub-b", title="Subtree B", node_type="page"),
                ],
            )

            extract_calls = {"count": 0}

            class _FakeExtractor:
                def __init__(self, zip_paths):
                    self.zip_paths = zip_paths

                def extract_tree(self):
                    extract_calls["count"] += 1
                    return full_tree

            with patch("migrate.MultiZipExtractor", _FakeExtractor):
                # Run 1: extracts ZIP and writes cache
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--subtree-id", "sub-a", "--step1-cache", str(cache_path),
                ]):
                    migrate.main()
                self.assertEqual(extract_calls["count"], 1)
                self.assertTrue(cache_path.exists())

                # Run 2: hits cache -> extract_tree NOT called!
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--subtree-id", "sub-b", "--step1-cache", str(cache_path),
                ]):
                    migrate.main()
                self.assertEqual(extract_calls["count"], 1)

                # Run 3: --refresh-step1-cache forces re-extraction
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--subtree-id", "sub-a", "--step1-cache", str(cache_path), "--refresh-step1-cache",
                ]):
                    migrate.main()
                self.assertEqual(extract_calls["count"], 2)

                # Run 4: --no-step1-cache bypasses cache
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--subtree-id", "sub-a", "--no-step1-cache",
                ]):
                    migrate.main()
                self.assertEqual(extract_calls["count"], 3)

    def test_migrate_cli_caches_enrich_via_api_across_runs(self):
        import migrate

        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "sample.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html></html>")

            full_tree = PageNode(
                id="root-000",
                title="Workspace Root",
                node_type="page",
                children=[
                    PageNode(id="sub-a", title="Subtree A", node_type="page"),
                    PageNode(id="sub-b", title="Subtree B", node_type="page"),
                ],
            )
            calls = {"extract": 0, "enrich": 0}

            class _FakeExtractor:
                def __init__(self, zip_paths):
                    self.zip_paths = zip_paths

                def extract_tree(self):
                    calls["extract"] += 1
                    return full_tree

            enriched_targets = []

            class _FakeEnricher:
                def __init__(self, token):
                    self.workspace_users = [{"id": "u1", "name": "Alice"}]

                def enrich_tree(self, tree, dump_path=None):
                    calls["enrich"] += 1
                    enriched_targets.append(tree.id)
                    return {"databases_enriched": 2, "properties_mapped": 5, "users_fetched": 1, "users_enriched": 3}

            ok_resp = type("Resp", (), {"ok": True, "status_code": 200, "text": "{}"})()
            with patch("migrate.MultiZipExtractor", _FakeExtractor), \
                 patch("migrate.NotionApiEnricher", _FakeEnricher), \
                 patch("requests.get", return_value=ok_resp), \
                 patch.dict("os.environ", {"NOTION_TOKEN": "secret_tok"}):
                # Run 1: extracts ZIP, filters to sub-a, and enriches ONLY sub-a
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--enrich-via-api", "--subtree-id", "sub-a",
                ]):
                    migrate.main()
                self.assertEqual(calls["extract"], 1)
                self.assertEqual(calls["enrich"], 1)
                self.assertEqual(enriched_targets, ["sub-a"])

                # Run 2: same --subtree-id sub-a hits scoped enriched cache -> neither extract_tree nor enrich_tree is called!
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--enrich-via-api", "--subtree-id", "sub-a",
                ]):
                    migrate.main()
                self.assertEqual(calls["extract"], 1)
                self.assertEqual(calls["enrich"], 1)

                # Run 3: different --subtree-id sub-b reuses raw Step 1 cache (extract stays 1) and enriches ONLY sub-b
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--enrich-via-api", "--subtree-id", "sub-b",
                ]):
                    migrate.main()
                self.assertEqual(calls["extract"], 1)
                self.assertEqual(calls["enrich"], 2)
                self.assertEqual(enriched_targets, ["sub-a", "sub-b"])

                # Run 4: same --subtree-id sub-b hits sub-b's scoped enriched cache
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--enrich-via-api", "--subtree-id", "sub-b",
                ]):
                    migrate.main()
                self.assertEqual(calls["extract"], 1)
                self.assertEqual(calls["enrich"], 2)

                # Run 5: full-workspace --enrich-via-api enriches full tree and satisfies any subsequent --subtree-id
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--enrich-via-api",
                ]):
                    migrate.main()
                self.assertEqual(calls["extract"], 1)
                self.assertEqual(calls["enrich"], 3)
                self.assertEqual(enriched_targets[-1], "root-000")

                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--enrich-via-api", "--subtree-id", "sub-a",
                ]):
                    migrate.main()
                self.assertEqual(calls["extract"], 1)
                self.assertEqual(calls["enrich"], 3)

    def test_plan_tree_shares_step1_cache_with_migrate(self):
        import migrate
        import plan_tree

        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "shared.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html></html>")
            out_dir = Path(tmpdir) / "plan_out"

            full_tree = PageNode(
                id="00001111222233334444555566667777",
                title="Top",
                node_type="page",
                children=[PageNode(id="aaaa1111222233334444555566667777", title="Sub A", node_type="page")],
            )
            calls = {"html": 0, "multi": 0}

            class _FakeHtml:
                def __init__(self, zp):
                    pass

                def extract_tree(self):
                    calls["html"] += 1
                    return full_tree

            class _FakeMulti:
                def __init__(self, zip_paths):
                    pass

                def extract_tree(self):
                    calls["multi"] += 1
                    return full_tree

            with patch("src.tree_planner.HtmlZipExtractor", _FakeHtml), \
                 patch("migrate.MultiZipExtractor", _FakeMulti):
                # 1. plan_tree creates the Step 1 cache
                rc = plan_tree.main(["--zip", str(zip_path), "--output-dir", str(out_dir)])
                self.assertEqual(rc, 0)
                self.assertEqual(calls["html"], 1)

                # 2. migrate.py reuses the exact same Step 1 cache!
                with patch.object(sys, "argv", ["migrate.py", "--zip", str(zip_path), "--dry-run"]):
                    migrate.main()
                self.assertEqual(calls["multi"], 0)

    def test_enrich_via_api_respects_exclude_child_subtrees_and_cache_scope(self):
        import migrate

        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "exclude_enrich.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html></html>")

            leaf = PageNode(id="leaf-001", title="Leaf", node_type="page")
            child_db = PageNode(id="db-001", title="Child DB", node_type="database")
            sub_a = PageNode(id="sub-a", title="Sub A", node_type="page", children=[leaf, child_db])
            full_tree = PageNode(id="root-000", title="Root", node_type="page", children=[sub_a])

            calls = {"extract": 0, "enrich": 0}
            enriched_child_counts = []

            class _FakeExtractor:
                def __init__(self, zip_paths):
                    pass

                def extract_tree(self):
                    calls["extract"] += 1
                    return full_tree

            class _FakeEnricher:
                def __init__(self, token):
                    self.workspace_users = []

                def enrich_tree(self, tree, dump_path=None):
                    calls["enrich"] += 1
                    enriched_child_counts.append([c.id for c in tree.children])
                    return {"databases_enriched": 0, "properties_mapped": 0}

            ok_resp = type("Resp", (), {"ok": True, "status_code": 200, "text": "{}"})()
            with patch("migrate.MultiZipExtractor", _FakeExtractor), \
                 patch("migrate.NotionApiEnricher", _FakeEnricher), \
                 patch("requests.get", return_value=ok_resp), \
                 patch.dict("os.environ", {"NOTION_TOKEN": "secret_tok"}):
                # 1. --exclude-child-subtrees: enrich_tree only sees Leaf (Child DB is already pruned!)
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--enrich-via-api", "--subtree-id", "sub-a", "--exclude-child-subtrees",
                ]):
                    migrate.main()
                self.assertEqual(calls["extract"], 1)
                self.assertEqual(calls["enrich"], 1)
                self.assertEqual(enriched_child_counts[0], ["leaf-001"])

                # 2. Same --exclude-child-subtrees reuses pruned enriched cache
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--enrich-via-api", "--subtree-id", "sub-a", "--exclude-child-subtrees",
                ]):
                    migrate.main()
                self.assertEqual(calls["enrich"], 1)

                # 3. Without --exclude-child-subtrees: must NOT reuse pruned cache; enriches both Leaf and Child DB
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--enrich-via-api", "--subtree-id", "sub-a",
                ]):
                    migrate.main()
                self.assertEqual(calls["extract"], 1)
                self.assertEqual(calls["enrich"], 2)
                self.assertEqual(enriched_child_counts[1], ["leaf-001", "db-001"])

    def test_enrich_skip_row_query_cache_isolation_and_cli_config(self):
        import migrate

        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = Path(tmpdir) / "skip_row.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html></html>")

            sub_a = PageNode(id="sub-a", title="Sub A", node_type="page")
            full_tree = PageNode(id="root-000", title="Root", node_type="page", children=[sub_a])
            calls = {"extract": 0, "enrich": 0}
            configured = []

            class _FakeExtractor:
                def __init__(self, zip_paths):
                    pass

                def extract_tree(self):
                    calls["extract"] += 1
                    return full_tree

            class _FakeConfigEnricher:
                def __init__(self, token):
                    self.workspace_users = []
                    self.skip_row_query = False
                    self.max_workers = 4
                    self.rate_limit = 3.0
                    self.cache_path = None
                    self.force_refresh_cache = False

                def configure(self, **kwargs):
                    for k, v in kwargs.items():
                        if v is not None:
                            setattr(self, k, v)
                    configured.append(dict(kwargs))

                def enrich_tree(self, tree, dump_path=None):
                    calls["enrich"] += 1
                    return {
                        "databases_enriched": 0,
                        "properties_mapped": 0,
                        "skip_row_query": bool(self.skip_row_query),
                    }

            ok_resp = type("Resp", (), {"ok": True, "status_code": 200, "text": "{}"})()
            with patch("migrate.MultiZipExtractor", _FakeExtractor), \
                 patch("migrate.NotionApiEnricher", _FakeConfigEnricher), \
                 patch("requests.get", return_value=ok_resp), \
                 patch.dict("os.environ", {"NOTION_TOKEN": "secret_tok"}):
                # 1. --enrich-skip-row-query builds skip-row cache and passes workers/rate-limit
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--enrich-via-api", "--enrich-skip-row-query",
                    "--enrich-workers", "6", "--enrich-rate-limit", "5.0",
                ]):
                    migrate.main()
                self.assertEqual(calls["extract"], 1)
                self.assertEqual(calls["enrich"], 1)
                self.assertTrue(configured[-1]["skip_row_query"])
                self.assertEqual(configured[-1]["max_workers"], 6)
                self.assertEqual(configured[-1]["rate_limit"], 5.0)
                self.assertTrue(str(configured[-1]["cache_path"]).endswith(".sqlite"))

                # 2. Second --enrich-skip-row-query run hits skip-row cache
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--enrich-via-api", "--enrich-skip-row-query",
                ]):
                    migrate.main()
                self.assertEqual(calls["enrich"], 1)

                # 3. Full run (without --enrich-skip-row-query) MUST NOT reuse skip-row cache
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--enrich-via-api",
                ]):
                    migrate.main()
                self.assertEqual(calls["enrich"], 2)
                self.assertFalse(configured[-1]["skip_row_query"])

                # 4. Subsequent --enrich-skip-row-query reuses full-query cache as superset
                with patch.object(sys, "argv", [
                    "migrate.py", "--zip", str(zip_path), "--dry-run",
                    "--enrich-via-api", "--enrich-skip-row-query",
                ]):
                    migrate.main()
                self.assertEqual(calls["enrich"], 2)

    def test_cache_invalidates_when_parser_fingerprint_changes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = os.path.join(tmpdir, "export.zip")
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("index.html", "<html><title>Root</title></html>")

            cache_path = default_step1_cache_path([zip_path])
            tree = PageNode(id="root-1", title="Root", node_type="page")

            with patch("src.step1_cache.compute_parser_fingerprint", return_value="fp_v1"):
                self.assertTrue(save_step1_cache(cache_path, [zip_path], tree))
                loaded = load_step1_cache(cache_path, [zip_path])
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded.id, "root-1")

            # Parser fingerprint changed -> cache must invalidate automatically
            with patch("src.step1_cache.compute_parser_fingerprint", return_value="fp_v2"):
                self.assertIsNone(load_step1_cache(cache_path, [zip_path]))


if __name__ == "__main__":
    unittest.main()
