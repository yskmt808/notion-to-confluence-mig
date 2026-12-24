"""migrate.py 主要 CLI フローの結合スモークテスト (TCK_00004)。

--zip / --zip-dir / --dry-run / --resume / --no-verify / --no-overwrite /
--private / --generate-debug-report / --export-worksheet / --export-user-mapping /
異常系終了・中断ハンドリング・大規模サマリー出力関数を検証する。
"""

import contextlib
import io
import json
import logging
import os
import signal
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import MagicMock, patch

import migrate
from src.cancellation import MigrationCancelledException
from src.checkpoint import MigrationCheckpoint
from src.extractor import PageNode


def _create_minimal_zip(zip_path: str, page_title: str = "Sample Root", uid: str = "11111111111111111111111111111111"):
    html = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>{page_title}</title></head>
<body>
  <header><h1 class="page-title">{page_title}</h1></header>
  <div class="page-body"><p>Hello from {page_title}</p></div>
</body>
</html>"""
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{page_title} {uid}.html", html.encode("utf-8"))


class MigrateCliTestBase(unittest.TestCase):
    """一時ディレクトリ・環境変数・ロガー・シグナルハンドラをテスト毎に完全隔離する基底クラス。"""

    def setUp(self):
        self._orig_cwd = os.getcwd()
        self._tmpdir_obj = tempfile.TemporaryDirectory()
        self.tmpdir = self._tmpdir_obj.name
        os.chdir(self.tmpdir)

        root_logger = logging.getLogger()
        self._orig_handlers = list(root_logger.handlers)
        self._orig_level = root_logger.level
        self._orig_sigint = signal.getsignal(signal.SIGINT)
        self._orig_sigterm = signal.getsignal(signal.SIGTERM)

    def tearDown(self):
        signal.signal(signal.SIGINT, self._orig_sigint)
        signal.signal(signal.SIGTERM, self._orig_sigterm)

        root_logger = logging.getLogger()
        for h in list(root_logger.handlers):
            if h not in self._orig_handlers:
                try:
                    h.close()
                except Exception:
                    pass
        root_logger.handlers = self._orig_handlers
        root_logger.setLevel(self._orig_level)

        os.chdir(self._orig_cwd)
        self._tmpdir_obj.cleanup()

    def _run_main(self, argv, env=None):
        env_patch = env if env is not None else {}
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with patch.dict(os.environ, env_patch, clear=True), \
             patch.object(sys, "argv", ["migrate.py"] + argv), \
             contextlib.redirect_stdout(stdout_buf), \
             contextlib.redirect_stderr(stderr_buf):
            migrate.main()
        return stdout_buf.getvalue(), stderr_buf.getvalue()


class TestMigrateCliSmoke(MigrateCliTestBase):
    CONFLUENCE_ENV = {
        "CONFLUENCE_URL": "https://example.atlassian.net/wiki",
        "CONFLUENCE_USERNAME": "bot@example.com",
        "CONFLUENCE_API_TOKEN": "dummy-secret-token",
        "CONFLUENCE_SPACE_KEY": "DOCS",
    }

    def test_zip_dry_run_with_debug_report_skips_importer(self):
        zpath = os.path.join(self.tmpdir, "export.zip")
        _create_minimal_zip(zpath, "DryRun Page")
        report_dir = os.path.join(self.tmpdir, "reports")
        os.makedirs(report_dir, exist_ok=True)
        cp_path = os.path.join(self.tmpdir, "cp.json")

        with patch("migrate.ConfluenceImporter") as mock_importer_cls:
            out, _ = self._run_main([
                "--zip", zpath,
                "--dry-run",
                "--checkpoint", cp_path,
                "--generate-debug-report",
                "--debug-report-dir", report_dir,
            ])

        mock_importer_cls.assert_not_called()
        self.assertIn("DRY RUN モード", out)
        self.assertIn("DryRun Page", out)
        self.assertNotIn("[HTML] DryRun Page", out)
        self.assertTrue(os.path.exists(cp_path))
        self.assertTrue(os.path.exists(os.path.join(report_dir, "debug_report.json")))
        self.assertTrue(os.path.exists(os.path.join(report_dir, "debug_report.md")))

    def test_zip_dir_full_flow_with_mocked_importer_and_verifier(self):
        zip_dir = os.path.join(self.tmpdir, "zips")
        os.makedirs(zip_dir)
        _create_minimal_zip(os.path.join(zip_dir, "a.zip"), "Alpha", "11111111111111111111111111111111")
        _create_minimal_zip(os.path.join(zip_dir, "b.zip"), "Beta", "22222222222222222222222222222222")
        cp_path = os.path.join(self.tmpdir, "cp.json")

        mock_importer = MagicMock()
        mock_importer.client = MagicMock()
        mock_importer.import_tree.return_value = {
            "multi_block_root_page": {
                "title": "[HTML] 【統合移行】マルチブロック移行ルート",
                "node_type": "page",
                "confluence_id": "1001",
                "url": "https://example.atlassian.net/wiki/spaces/DOCS/pages/1001",
            }
        }
        mock_verifier = MagicMock()
        mock_verifier.verify_tree.return_value = [
            {
                "status": "PASS",
                "title": "[HTML] 【統合移行】マルチブロック移行ルート",
                "page_id": "1001",
                "checks_passed": ["ok"],
                "warnings": [],
                "issues": [],
            }
        ]

        with patch("migrate.validate_api_credentials"), \
             patch("migrate.ConfluenceImporter", return_value=mock_importer) as mock_imp_cls, \
             patch("migrate.MigrationVerifier", return_value=mock_verifier) as mock_ver_cls:
            out, _ = self._run_main(
                [
                    "--zip-dir", zip_dir,
                    "--no-dashboard",
                    "--confluence-parent-id", "999",
                    "--checkpoint", cp_path,
                ],
                env=self.CONFLUENCE_ENV,
            )

        self.assertIn("移行が正常に完了しました", out)
        # import_tree 呼び出し引数と importer オプションの検証
        imp_kwargs = mock_imp_cls.call_args.kwargs
        self.assertEqual(imp_kwargs["space_key"], "DOCS")
        self.assertFalse(imp_kwargs["private_mode"])
        self.assertFalse(imp_kwargs["prune_blocks_on_pass2"])

        call_kwargs = mock_importer.import_tree.call_args.kwargs
        self.assertEqual(call_kwargs["parent_id"], "999")
        self.assertTrue(call_kwargs["overwrite"])
        self.assertEqual(call_kwargs["root_node"].id, "multi_block_root_page")

        mock_ver_cls.assert_called_once_with(
            mock_importer.client,
            db_mode_overrides=None,
            individual_db_child_threshold=0,
        )
        mock_verifier.verify_tree.assert_called_once()

        # migration_result.json と checkpoint の完了状態を確認
        result_path = os.path.join(self.tmpdir, "migration_result.json")
        self.assertTrue(os.path.exists(result_path))
        with open(result_path, "r", encoding="utf-8") as f:
            res_data = json.load(f)
        self.assertEqual(res_data["space_key"], "DOCS")
        self.assertEqual(res_data["pages_count"], 1)

        with open(cp_path, "r", encoding="utf-8") as f:
            cp_data = json.load(f)
        self.assertEqual(cp_data["status"], "COMPLETED")

    def test_no_verify_no_overwrite_and_private_flags(self):
        zpath = os.path.join(self.tmpdir, "single.zip")
        _create_minimal_zip(zpath, "PrivatePage")
        cp_path = os.path.join(self.tmpdir, "cp.json")

        mock_importer = MagicMock()
        mock_importer.import_tree.return_value = {
            "11111111111111111111111111111111": {
                "title": "Custom: PrivatePage",
                "node_type": "page",
                "confluence_id": "2001",
                "url": "https://example.atlassian.net/wiki/pages/2001",
            }
        }

        with patch("migrate.validate_api_credentials"), \
             patch("migrate.ConfluenceImporter", return_value=mock_importer) as mock_imp_cls, \
             patch("migrate.MigrationVerifier") as mock_ver_cls:
            self._run_main(
                [
                    "--zip", zpath,
                    "--title-prefix", "Custom: ",
                    "--no-verify",
                    "--no-overwrite",
                    "--private",
                    "--no-dashboard",
                    "--checkpoint", cp_path,
                ],
                env=self.CONFLUENCE_ENV,
            )

        imp_kwargs = mock_imp_cls.call_args.kwargs
        self.assertTrue(imp_kwargs["private_mode"])
        self.assertTrue(imp_kwargs["prune_blocks_on_pass2"])
        self.assertFalse(mock_importer.import_tree.call_args.kwargs["overwrite"])
        mock_ver_cls.assert_not_called()

    def test_resume_restores_source_info_and_missing_checkpoint_exits(self):
        # 1) 存在しないチェックポイントでの --resume は終了コード 1
        with self.assertRaises(SystemExit) as cm:
            self._run_main(["--resume", "--checkpoint", "missing_cp.json"])
        self.assertEqual(cm.exception.code, 1)

        # 2) チェックポイントの source_info (--zip なし) から自動復元して dry-run 完了
        zpath = os.path.join(self.tmpdir, "saved.zip")
        _create_minimal_zip(zpath, "Resumed Page")
        cp_path = os.path.join(self.tmpdir, "saved_cp.json")

        cp = MigrationCheckpoint(checkpoint_path=cp_path)
        cp.status = "interrupted"
        cp.source_info = {
            "zip_paths": [zpath],
            "title_prefix": "[RESTORED] ",
            "confluence_parent_id": "777",
            "page_workers": 3,
        }
        cp.save()

        with patch("migrate.ConfluenceImporter") as mock_imp_cls:
            out, _ = self._run_main(["--resume", "--checkpoint", cp_path, "--dry-run"])

        mock_imp_cls.assert_not_called()
        self.assertIn("[RESTORED] Resumed Page", out)
        self.assertIn("チェックポイントから移行を再開します", out)

    def test_missing_env_or_token_exits_with_error(self):
        # --zip も NOTION_TOKEN もなし
        with self.assertRaises(SystemExit) as cm1:
            self._run_main(["--dry-run"], env={})
        self.assertEqual(cm1.exception.code, 1)

        # --enrich-via-api で NOTION_TOKEN なし
        zpath = os.path.join(self.tmpdir, "e.zip")
        _create_minimal_zip(zpath, "Enrich")
        with self.assertRaises(SystemExit) as cm2:
            self._run_main(["--zip", zpath, "--enrich-via-api", "--dry-run"], env={})
        self.assertEqual(cm2.exception.code, 1)

        # 非 dry-run で CONFLUENCE_* 不足
        with self.assertRaises(SystemExit) as cm3:
            self._run_main(["--zip", zpath], env={"CONFLUENCE_URL": "https://x"})
        self.assertEqual(cm3.exception.code, 1)

    def test_export_worksheet_and_user_mapping_exit_before_import(self):
        zpath = os.path.join(self.tmpdir, "ws.zip")
        _create_minimal_zip(zpath, "ExportOnly")
        ws_out = os.path.join(self.tmpdir, "out_ws.csv")
        um_out = os.path.join(self.tmpdir, "out_users.csv")

        with patch("migrate.validate_api_credentials"), \
             patch("migrate.WorksheetManager") as mock_ws_cls, \
             patch("migrate.ConfluenceImporter") as mock_imp_cls:
            self._run_main(
                ["--zip", zpath, "--export-worksheet", ws_out],
                env=self.CONFLUENCE_ENV,
            )
        mock_ws_cls.return_value.export_worksheet.assert_called_once()
        mock_imp_cls.assert_not_called()

        with patch("migrate.validate_api_credentials"), \
             patch("migrate.UserMappingManager.export_template", return_value=2) as mock_exp, \
             patch("migrate.ConfluenceImporter") as mock_imp_cls:
            self._run_main(
                ["--zip", zpath, "--export-user-mapping", um_out],
                env=self.CONFLUENCE_ENV,
            )
        mock_exp.assert_called_once()
        mock_imp_cls.assert_not_called()

    def test_cancellation_exception_error_halt_vs_graceful_interrupt(self):
        zpath = os.path.join(self.tmpdir, "cancel.zip")
        _create_minimal_zip(zpath, "CancelPage")
        cp_path = os.path.join(self.tmpdir, "cp_cancel.json")

        # 1) Fail-Fast (is_error_halt=True) -> exit(1) + debug report
        mock_imp_err = MagicMock()
        mock_imp_err.import_tree.side_effect = MigrationCancelledException("fatal")
        fake_cm_err = MagicMock()
        fake_cm_err.is_error_halt = True
        fake_cm_err.halt_reason = "409 conflict"

        with patch("migrate.validate_api_credentials"), \
             patch("migrate.ConfluenceImporter", return_value=mock_imp_err), \
             patch("migrate.CancellationManager", return_value=fake_cm_err):
            with self.assertRaises(SystemExit) as cm_err:
                self._run_main(
                    [
                        "--zip", zpath,
                        "--no-dashboard",
                        "--checkpoint", cp_path,
                        "--generate-debug-report",
                    ],
                    env=self.CONFLUENCE_ENV,
                )
        self.assertEqual(cm_err.exception.code, 1)
        self.assertTrue(os.path.exists(os.path.join(self.tmpdir, "debug_report.json")))

        # 2) Ctrl+C による通常中断 (is_error_halt=False) -> exit(0) + interrupted保存
        fake_cm_user = MagicMock()
        fake_cm_user.is_error_halt = False

        with patch("migrate.validate_api_credentials"), \
             patch("migrate.ConfluenceImporter", return_value=mock_imp_err), \
             patch("migrate.CancellationManager", return_value=fake_cm_user):
            with self.assertRaises(SystemExit) as cm_user:
                self._run_main(
                    ["--zip", zpath, "--no-dashboard", "--checkpoint", cp_path],
                    env=self.CONFLUENCE_ENV,
                )
        self.assertEqual(cm_user.exception.code, 0)
        with open(cp_path, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f)["status"], "INTERRUPTED")

    def test_api_mode_enrich_worksheet_and_repair_inpage_links(self):
        """Notion APIモード(--notion-page-id)と--enrich-via-api/--import-worksheet/--repair-inpage-links連携"""
        root_node = PageNode(
            id="root-api",
            title="API Root",
            node_type="page",
            blocks=[{"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "hello"}]}}],
        )
        mock_extractor = MagicMock()
        mock_extractor.extract_tree.return_value = root_node

        mock_enricher = MagicMock()
        mock_enricher.enrich_tree.return_value = {"databases_enriched": 1, "properties_mapped": 3}

        mock_ws_mgr = MagicMock()
        mock_ws_mgr.import_worksheet.return_value = []
        mock_ws_mgr.apply_worksheet_to_tree.return_value = {
            "databases_updated": 1,
            "columns_updated": 2,
            "views_updated": 1,
        }

        mock_importer = MagicMock()
        mock_importer.client = MagicMock()
        mock_importer.converter = MagicMock()
        mock_importer.import_tree.return_value = {
            "root-api": {
                "title": "API Root",
                "node_type": "page",
                "confluence_id": "3001",
                "url": "https://example.atlassian.net/wiki/pages/3001",
            }
        }

        env = dict(self.CONFLUENCE_ENV, NOTION_TOKEN="ntn_dummy")
        cp_path = os.path.join(self.tmpdir, "cp_api.json")

        blocks_seen_by_repair = []

        def _capture_repair(root_node=None, converter=None):
            blocks_seen_by_repair.append(len(getattr(root_node, "blocks", None) or []))

        with patch("migrate.validate_api_credentials"), \
             patch("migrate.NotionExtractor", return_value=mock_extractor) as mock_ext_cls, \
             patch("migrate.NotionApiEnricher", return_value=mock_enricher), \
             patch("migrate.WorksheetManager", return_value=mock_ws_mgr), \
             patch("migrate.ConfluenceImporter", return_value=mock_importer) as mock_imp_cls, \
             patch("src.inpage_link_repairer.InPageLinkRepairer") as mock_repair_cls, \
             patch("migrate.MigrationVerifier") as mock_ver_cls:
            mock_repair_cls.return_value.repair_pages.side_effect = _capture_repair
            mock_ver_cls.return_value.verify_tree.return_value = []
            self._run_main(
                [
                    "--notion-page-id", "notion-root-123",
                    "--enrich-via-api",
                    "--import-worksheet", "sheet.csv",
                    "--repair-inpage-links",
                    "--notion-token", "ntn_repair",
                    "--no-dashboard",
                    "--checkpoint", cp_path,
                ],
                env=env,
            )

        mock_ext_cls.assert_called_once_with(token="ntn_dummy")
        mock_extractor.extract_tree.assert_called_once_with(root_page_id="notion-root-123")
        mock_enricher.enrich_tree.assert_called_once_with(root_node)
        mock_ws_mgr.import_worksheet.assert_called_once_with("sheet.csv")
        # repair_inpage_links 指定時は prune_blocks_on_pass2=False
        self.assertFalse(mock_imp_cls.call_args.kwargs["prune_blocks_on_pass2"])
        mock_repair_cls.assert_called_once_with(
            confluence_client=mock_importer.client,
            notion_token="ntn_repair",
            space_key="DOCS",
        )
        mock_repair_cls.return_value.repair_pages.assert_called_once_with(
            root_node=root_node,
            converter=mock_importer.converter,
        )
        # repair_pages 実行時点では blocks が解放されておらず、その後解放されること
        self.assertEqual(blocks_seen_by_repair, [1])
        self.assertEqual(root_node.blocks, [])

    def test_large_tree_and_verification_summary_helpers(self):
        children = []
        for i in range(13):
            db = PageNode(
                id=f"db-{i}",
                title=f"DB {i}",
                node_type="database",
                children=[PageNode(id=f"row-{i}", title=f"Row {i}", node_type="database_row")],
            )
            p = PageNode(id=f"p-{i}", title=f"Page {i}", node_type="page", children=[db])
            children.append(p)
        root = PageNode(id="root", title="Large Root", node_type="page", children=children)

        stats = migrate.collect_tree_stats(root)
        # ノード数(total)はDBレコード(database_row)を含まない (pages=14 + databases=13 = 27)
        self.assertEqual(stats["total"], 27)
        self.assertEqual(stats["pages"], 14)
        self.assertEqual(stats["databases"], 13)
        self.assertEqual(stats["database_rows"], 13)
        self.assertEqual(stats["max_depth"], 4)

        verify_results = [
            {
                "status": "WARN" if i == 0 else "PASS",
                "title": f"Item {i}",
                "page_id": str(i),
                "checks_passed": ["c1"],
                "warnings": ["w1"] if i == 0 else [],
                "issues": [],
            }
            for i in range(30)
        ]
        mapping = {
            f"n{i}": {
                "title": f"Item {i}",
                "node_type": "database" if i == 0 else ("database_row" if i == 1 else "page"),
                "url": f"https://example.invalid/{i}",
            }
            for i in range(30)
        }

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            migrate.print_tree_summary(root, verbose=False, show_all=False)
            migrate.print_verification_results(verify_results, verbose=False, show_all=False)
            migrate.print_result_summary(mapping, "migration_result.json", show_all=False, verbose=False)
        output = buf.getvalue()
        self.assertIn("合計: 27 ノード", output)
        self.assertIn("他 5 件の主要ページ・セクション", output)
        self.assertIn("確認・対応が必要なページ (1 件)", output)
        self.assertIn("移行成果サマリー (合計: 30 件)", output)

    def test_zip_open_failure_halts_with_error_without_api_fallback(self):
        """TCK_00015: --zip / --zip-dir で指定したZIPが開けない場合、Notion APIへフォールバックせず ERROR 終了すること"""
        api_env = dict(
            self.CONFLUENCE_ENV,
            NOTION_TOKEN="ntn_should_never_be_used",
            NOTION_PARENT_PAGE_ID="page-should-never-be-used",
        )
        valid_zip = os.path.join(self.tmpdir, "valid.zip")
        _create_minimal_zip(valid_zip, "Valid Page")
        missing_zip = os.path.join(self.tmpdir, "missing.zip")
        corrupt_zip = os.path.join(self.tmpdir, "corrupt.zip")
        with open(corrupt_zip, "wb") as f:
            f.write(b"not-a-zip")
        empty_dir = os.path.join(self.tmpdir, "empty_zips")
        os.makedirs(empty_dir, exist_ok=True)
        missing_dir = os.path.join(self.tmpdir, "missing_zips")

        cases = [
            (["--zip", missing_zip, "--dry-run"], "not found / missing --zip"),
            (["--zip", corrupt_zip, "--dry-run"], "corrupted --zip"),
            (["--zip", valid_zip, missing_zip, "--dry-run"], "mixed valid and missing --zip"),
            (["--zip", empty_dir, "--dry-run"], "directory passed to --zip"),
            (["--zip-dir", missing_dir, "--dry-run"], "missing --zip-dir"),
            (["--zip-dir", empty_dir, "--dry-run"], "empty --zip-dir"),
        ]

        for argv, label in cases:
            with self.subTest(case=label):
                with patch("migrate.NotionExtractor") as mock_notion_ext, \
                     patch("migrate.ConfluenceImporter") as mock_importer:
                    with self.assertRaises(SystemExit) as cm:
                        self._run_main(argv, env=api_env)
                    self.assertEqual(cm.exception.code, 1)
                    mock_notion_ext.assert_not_called()
                    mock_importer.assert_not_called()

        # chmod 000 による権限エラー (非root環境)
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            unreadable_zip = os.path.join(self.tmpdir, "unreadable.zip")
            _create_minimal_zip(unreadable_zip, "Secret")
            os.chmod(unreadable_zip, 0o000)
            try:
                with patch("migrate.NotionExtractor") as mock_notion_ext:
                    with self.assertRaises(SystemExit) as cm:
                        self._run_main(["--zip", unreadable_zip, "--dry-run"], env=api_env)
                    self.assertEqual(cm.exception.code, 1)
                    mock_notion_ext.assert_not_called()
            finally:
                os.chmod(unreadable_zip, 0o600)

        # --resume で復元された zip_paths が消滅している場合も API フォールバックせず ERROR 停止
        cp_path = os.path.join(self.tmpdir, "cp_missing_zip.json")
        cp = MigrationCheckpoint(checkpoint_path=cp_path)
        cp.status = "interrupted"
        cp.source_info = {"zip_paths": [missing_zip]}
        cp.save()

        with patch("migrate.NotionExtractor") as mock_notion_ext:
            with self.assertRaises(SystemExit) as cm:
                self._run_main(["--resume", "--checkpoint", cp_path, "--dry-run"], env=api_env)
            self.assertEqual(cm.exception.code, 1)
            mock_notion_ext.assert_not_called()

    def test_resume_persists_and_restores_all_cli_options(self):
        """--low-rate-db-text-key を含む全CLIオプションがチェックポイントに保存され、--resume で復元・上書きできること。"""
        zpath = os.path.join(self.tmpdir, "export.zip")
        _create_minimal_zip(zpath, "Resume Opts Page")
        cp_path = os.path.join(self.tmpdir, "cp_opts.json")

        # 1. 初回実行（途中で中断した想定でチェックポイントに cli_options を保存）
        with patch("migrate.validate_api_credentials"), \
             patch("migrate.ConfluenceImporter") as mock_importer_cls:
            mock_importer = mock_importer_cls.return_value
            mock_importer.migration_map = {}
            mock_importer.import_tree.side_effect = MigrationCancelledException("interrupted")

            with self.assertRaises(SystemExit) as cm:
                self._run_main([
                    "--zip", zpath,
                    "--checkpoint", cp_path,
                    "--individual-db-child-threshold", "25",
                    "--new-tree",
                    "--no-overwrite",
                    "--no-verify",
                    "--no-dashboard",
                    "--show-all-pages",
                    "--show-external-warnings",
                    "--timezone", "UTC",
                    "--metadata-template", "none",
                    "--page-workers", "4",
                    "--notion-token", "ntn_secret_must_not_be_saved",
                ], env=self.CONFLUENCE_ENV)
            self.assertEqual(cm.exception.code, 0)

        with open(cp_path, "r", encoding="utf-8") as f:
            cp_data = json.load(f)
        cli_opts = cp_data.get("source_info", {}).get("cli_options", {})
        self.assertEqual(cli_opts.get("individual_db_child_threshold"), 25)
        self.assertTrue(cli_opts.get("new_tree"))
        self.assertTrue(cli_opts.get("no_overwrite"))
        self.assertTrue(cli_opts.get("no_verify"))
        self.assertTrue(cli_opts.get("no_dashboard"))
        self.assertTrue(cli_opts.get("show_all_pages"))
        self.assertTrue(cli_opts.get("show_external_warnings"))
        self.assertEqual(cli_opts.get("timezone"), "UTC")
        self.assertEqual(cli_opts.get("metadata_template"), "none")
        self.assertEqual(cli_opts.get("page_workers"), 4)
        self.assertNotIn("notion_token", cli_opts)
        self.assertNotIn("ntn_secret_must_not_be_saved", json.dumps(cp_data))

        # 2. --resume 実行（オプション再指定なしで復元され、--page-workers のみ上書き可能）
        with patch("migrate.validate_api_credentials"), \
             patch("migrate.ConfluenceImporter") as mock_importer_cls:
            mock_importer = mock_importer_cls.return_value
            mock_importer.migration_map = {
                "11111111111111111111111111111111": {
                    "confluence_id": "999",
                    "title": "Resume Opts Page",
                    "url": "https://example.atlassian.net/wiki/spaces/DOCS/pages/999",
                    "node_type": "page",
                }
            }
            mock_importer.import_tree.return_value = mock_importer.migration_map

            out, _ = self._run_main([
                "--resume",
                "--checkpoint", cp_path,
                "--page-workers", "2",
            ], env=self.CONFLUENCE_ENV)

            self.assertIn("individual_db_child_threshold", out)
            self.assertEqual(mock_importer_cls.call_args.kwargs["page_workers"], 2)
            self.assertEqual(mock_importer_cls.call_args.kwargs["metadata_template"], "")
            self.assertEqual(str(mock_importer_cls.call_args.kwargs["timezone"]), "UTC")
            self.assertEqual(mock_importer_cls.call_args.kwargs["individual_db_child_threshold"], 25)
            self.assertFalse(mock_importer_cls.call_args.kwargs["verify_resume_remote"])
            self.assertFalse(mock_importer.import_tree.call_args.kwargs["overwrite"])
            self.assertIsNone(mock_importer.import_tree.call_args.kwargs["parent_id"])

    def test_verify_only_runs_step3_without_import_even_after_no_verify(self):
        """--no-verify 完了後のチェックポイントに対し、--verify-only が Step 2 をスキップして Step 3 検証のみを実行すること。"""
        zpath = os.path.join(self.tmpdir, "export.zip")
        _create_minimal_zip(zpath, "Verify Only Page")
        cp_path = os.path.join(self.tmpdir, "cp_verify_only.json")

        # 1. --no-verify で移行完了したチェックポイントを模擬作成
        cp = MigrationCheckpoint(checkpoint_path=cp_path)
        cp.source_info = {
            "use_zip": True,
            "zip_paths": [zpath],
            "cli_options": {
                "zip_paths": [zpath],
                "no_verify": True,
                "db_child_rate_threshold": 12.5,
                "new_tree": True,
            },
        }
        cp.record_pass1("11111111111111111111111111111111", "88888", "[HTML] Verify Only Page", "https://example/88888", "page")
        cp.mark_completed()

        # 2. --verify-only 実行: ConfluenceImporter は呼ばれず、MigrationVerifier.verify_tree が呼ばれること
        with patch("migrate.validate_api_credentials"), \
             patch("migrate.ConfluenceImporter") as mock_importer_cls, \
             patch("migrate.MigrationVerifier") as mock_verifier_cls, \
             patch("src.importer.ConfluenceClient") as mock_client_cls:
            mock_verifier = mock_verifier_cls.return_value
            mock_verifier.verify_tree.return_value = [
                {"title": "[HTML] Verify Only Page", "node_type": "page", "status": "OK", "details": ""}
            ]

            out, _ = self._run_main([
                "--verify-only",
                "--checkpoint", cp_path,
            ], env=self.CONFLUENCE_ENV)

            mock_importer_cls.assert_not_called()
            mock_client_cls.assert_called_once()
            mock_verifier_cls.assert_called_once_with(
                mock_client_cls.return_value,
                db_mode_overrides=None,
                individual_db_child_threshold=0,
            )
            mock_verifier.verify_tree.assert_called_once()
            _, page_id_map, parent_id = mock_verifier.verify_tree.call_args.args
            self.assertEqual(page_id_map, {"11111111111111111111111111111111": "88888"})
            self.assertIsNone(parent_id)
            self.assertIn("検証のみモード完了", out)

        # チェックポイントの no_verify=True 等が上書きされていないこと
        with open(cp_path, "r", encoding="utf-8") as f:
            after_cp = json.load(f)
        self.assertTrue(after_cp["source_info"]["cli_options"]["no_verify"])

        # 3. チェックポイント未存在時はエラー終了
        with self.assertRaises(SystemExit) as cm:
            self._run_main(["--verify-only", "--checkpoint", os.path.join(self.tmpdir, "missing.json")], env=self.CONFLUENCE_ENV)
        self.assertEqual(cm.exception.code, 1)

    def test_invalid_api_keys_fail_upfront_before_step1(self):
        """NOTION_TOKEN または Confluence API キーが無効な場合、Step 1 開始前にエラー終了すること"""
        zpath = os.path.join(self.tmpdir, "api_check.zip")
        _create_minimal_zip(zpath, "Root", "11111111111111111111111111111111")

        # 1. 無効な NOTION_TOKEN (--enrich-via-api --dry-run: /v1/users/me と /v1/search の両方が 401)
        bad_notion_res = MagicMock(ok=False, status_code=401, text="unauthorized")
        with patch("requests.get", return_value=bad_notion_res), \
             patch("requests.post", return_value=bad_notion_res), \
             patch("migrate.MultiZipExtractor") as mock_ext:
            with self.assertRaises(SystemExit) as cm:
                self._run_main(
                    ["--zip", zpath, "--enrich-via-api", "--dry-run"],
                    env={"NOTION_TOKEN": "bad_notion_tok"},
                )
            self.assertEqual(cm.exception.code, 1)
            mock_ext.assert_not_called()

        # 1b. Personal Access Token (/v1/users/me が 401 または 403 でも /v1/search が 200 なら通過すること)
        for status_code in (401, 403):
            res_user_err = MagicMock(ok=False, status_code=status_code, text="restricted")
            res_search_ok = MagicMock(ok=True, status_code=200)
            with patch("requests.get", return_value=res_user_err), \
                 patch("requests.post", return_value=res_search_ok), \
                 patch("migrate.MultiZipExtractor") as mock_ext, \
                 patch("migrate.NotionApiEnricher") as mock_enricher:
                mock_ext.return_value.extract_tree.return_value = PageNode(id="r", title="Root", node_type="page")
                mock_enricher.return_value.enrich_tree.return_value = {"databases_enriched": 0, "properties_mapped": 0}
                self._run_main(
                    ["--zip", zpath, "--enrich-via-api", "--dry-run", "--no-step1-cache"],
                    env={"NOTION_TOKEN": "pat_valid_without_user_scope"},
                )
                mock_ext.assert_called_once()

        # 2. 無効な Confluence API キー (通常実行)
        with patch("src.importer.ConfluenceClient") as mock_client_cls, \
             patch("requests.get", return_value=MagicMock(ok=False, status_code=401)), \
             patch("migrate.MultiZipExtractor") as mock_ext:
            mock_client_cls.return_value.get_current_user.return_value = None
            mock_client_cls.return_value.get_space_id.return_value = None
            with self.assertRaises(SystemExit) as cm:
                self._run_main(
                    ["--zip", zpath, "--no-dashboard"],
                    env=self.CONFLUENCE_ENV,
                )
            self.assertEqual(cm.exception.code, 1)
            mock_ext.assert_not_called()

    def test_write_failures_and_warnings_report_includes_all_items_and_avoids_overwrite(self):
        """失敗・警告レポートが全件を出力し、日時付きファイル名で上書きされないこと"""
        from datetime import datetime
        dt = datetime(2026, 11, 30, 16, 38, 0, 123456)
        out_dir = os.path.join(self.tmpdir, "issues_reports")
        p1 = migrate.write_failures_and_warnings_report(
            finished_at=dt,
            pass2_errors=[{"title": f"ErrPage{i}", "confluence_id": f"c{i}", "error": f"err-{i}"} for i in range(7)],
            telemetry_warnings=[
                f"warn-{i}" for i in range(12)
            ] + [
                "Unresolved external database reference detected in page aaa, db_id=bbb",
                "Unresolved external page reference via synced_block detected in page ccc, target_id=ddd",
            ],
            verify_results=[
                {"status": "PASS", "title": "OkP", "page_id": "9", "issues": [], "warnings": []},
                {"status": "FAIL", "title": "FailP", "page_id": "10", "issues": ["missing body"], "warnings": []},
                {"status": "WARN", "title": "WarnP", "page_id": "11", "issues": [], "warnings": ["ext link warn"]},
            ],
            mapping={
                "n1": {"node_type": "page", "title": "OkP", "confluence_id": "9", "url": "https://example.atlassian.net/wiki/spaces/S/pages/9"},
                "n2": {"node_type": "database", "title": "FailDB", "confluence_id": "10", "url": "https://example.atlassian.net/wiki/spaces/S/database/10"},
            },
            total_elapsed=12.5,
            step1_elapsed=2.0,
            step2_elapsed=8.0,
            step3_elapsed=2.5,
            output_dir=out_dir,
            confluence_base_url="https://example.atlassian.net",
            space_key="S",
            migrated_roots=[("Subtree A", "sub-a-id", "page")],
            subtree_ids=["sub-a-id"],
            exclude_child_subtrees=True,
            only_unmigrated=True,
        )
        p2 = migrate.write_failures_and_warnings_report(
            finished_at=dt,
            pass2_errors=[],
            telemetry_warnings=[],
            verify_results=[],
            output_dir=out_dir,
        )
        self.assertNotEqual(p1, p2)
        self.assertIn("migration_issues_20261130_163800", os.path.basename(p1))
        self.assertTrue(os.path.exists(p1))
        self.assertTrue(os.path.exists(p2))
        with open(p1, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("移行済み総数**: 2 件（database: 1, page: 1）", content)
        self.assertIn("合計 3 ページ | 正常(PASS): 1 | 警告(WARN): 1 | 失敗(FAIL): 1", content)
        self.assertIn("合計 12.50s / 抽出 2.00s / 移行 8.00s / 検証 2.50s", content)
        self.assertIn("ErrPage6", content)
        self.assertIn("warn-11", content)
        self.assertNotIn("Unresolved external database reference", content)
        self.assertNotIn("Unresolved external page reference", content)
        self.assertIn("移行中の警告**: 12 件", content)
        self.assertIn("missing body", content)
        self.assertIn("ext link warn", content)
        self.assertIn("[10](https://example.atlassian.net/wiki/spaces/S/database/10)", content)
        self.assertIn("[11](https://example.atlassian.net/wiki/spaces/S/pages/11)", content)
        self.assertIn("[c6](https://example.atlassian.net/wiki/spaces/S/pages/c6)", content)
        self.assertIn("移行対象ルート**: [Subtree A] (`page` / Notion ID: `sub-a-id`)", content)
        self.assertIn("サブツリー指定 (`--subtree-id`)**: `sub-a-id`", content)
        self.assertIn("`--exclude-child-subtrees`, `--only-unmigrated`", content)
        self.assertIn("## 5. 移行済みページ・DB 一覧 (2 件)", content)
        self.assertIn("| 1 | `page` | OkP | `n1` | [9](https://example.atlassian.net/wiki/spaces/S/pages/9) |", content)
        self.assertIn("| 2 | `database` | FailDB | `n2` | [10](https://example.atlassian.net/wiki/spaces/S/database/10) |", content)

        # SanitizedTelemetry が raw_warnings に生ID/タイトルを保持し、warnings は [UUID] へサニタイズすること
        from src.telemetry import SanitizedTelemetry
        tel = SanitizedTelemetry()
        tel.record_warning("External/unexpanded synced_block detected in page [テスト頁] (4137be77-284d-8041-89c8-d080073331b4)")
        tel.record_warning("Unresolved external page reference detected in page [テスト頁] (4137be77-284d-8041-89c8-d080073331b4), target_id=4157be77-284d-8021-b09e-f9e9a1a7475d")
        self.assertIn("[UUID]", tel.warnings[0])
        self.assertIn("4137be77-284d-8041-89c8-d080073331b4", tel.raw_warnings[0])
        filtered = migrate._filter_report_telemetry_warnings(tel.raw_warnings)
        self.assertEqual(len(filtered), 1)
        self.assertIn("テスト頁", filtered[0])

    def test_debug_create_db_dry_run_and_live_mock(self):
        """--debug-create-db で対象DBのみCSV生成・API単発実行でき、チェックポイントを作成しないこと"""
        from unittest.mock import MagicMock, patch
        import zipfile

        root_id = "11111111-1111-1111-1111-111111111111"
        db_id = "22222222-2222-2222-2222-222222222222"
        zpath = os.path.join(self.tmpdir, "debug_db.zip")
        root_html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Root</title></head>
<body><article id="{root_id}" class="page sans"><header><h1 class="page-title">Root</h1></header>
<div class="page-body"><div class="collection-content" id="v1"><h4 class="collection-title">🔍 課題DB</h4></div></div>
</article></body></html>"""
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr(f"Root {root_id.replace('-', '')}.html", root_html)
            zf.writestr(f"Root/🔍 課題DB {db_id.replace('-', '')}.csv", "名前,🔍 検索\n項目A,テスト\n")

        cp_path = os.path.join(self.tmpdir, "should_not_exist_cp.json")
        out_dir = os.path.join(self.tmpdir, "dbg_reports")

        # 1. --dry-run 併用時は CSV 生成と表示のみで API を呼ばず、--title-prefix も適用される
        out_dry, _ = self._run_main([
            "--zip", zpath,
            "--dry-run",
            "--no-dashboard",
            "--title-prefix", "[DBG] ",
            "--debug-create-db", "課題DB",
            "--debug-report-dir", out_dir,
            "--checkpoint", cp_path,
        ])
        self.assertIn("[DEBUG CREATE DB]", out_dry)
        self.assertIn("サニタイズ後      : '[DBG] 🔍 課題DB'", out_dry)
        self.assertIn("DRY RUN", out_dry)
        self.assertFalse(os.path.exists(cp_path))

        # 2. 実APIモード（モック）では create_database と --debug-create-db-cleanup で delete_database が呼ばれる
        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_space_id.return_value = "sp-123"
        mock_client.create_database.return_value = {"id": "9988", "title": "課題DB", "_links": {"webui": "/spaces/S/database/9988"}}
        mock_client.delete_database.return_value = True

        with (
            patch("src.importer.ConfluenceClient", return_value=mock_client),
            patch("migrate.validate_api_credentials", return_value=None),
        ):
            out_live, _ = self._run_main(
                [
                    "--zip", zpath,
                    "--no-dashboard",
                    "--title-prefix", "[DBG] ",
                    "--debug-create-db", db_id,
                    "--debug-create-db-cleanup",
                    "--debug-report-dir", out_dir,
                    "--checkpoint", cp_path,
                ],
                env=self.CONFLUENCE_ENV,
            )
        mock_client.create_database.assert_called_once()
        self.assertEqual(mock_client.create_database.call_args.kwargs["title"], "[DBG] 🔍 課題DB")
        mock_client.delete_database.assert_called_once_with("9988")
        self.assertIn("DB作成成功! ID=9988", out_live)
        self.assertFalse(os.path.exists(cp_path))

    def test_debug_create_db_bisect_pinpoints_bad_row_and_bad_views(self):
        """--debug-create-db-bisect が二分探索で原因行および<views>原因を自動特定し、テストDBを削除すること"""
        from unittest.mock import MagicMock

        csv_body = (
            "<fields>\nfield_name,type,configuration\n名前,text,\n値,text,\n</fields>\n"
            "<views>\nview_name,layout,filters,sorts,hidden_fields\n"
            'すべてのデータ,table,"","",""\n'
            'カンバン,board,"","",""\n'
            "</views>\n"
            "<data>\n名前,値\n"
            "row1,ok1\n"
            "row2,ok2\n"
            "row3,POISON\n"
            "row4,ok4\n"
            "row5,ok5\n"
            "</data>\n"
        )

        # 1. row3 ("POISON") が含まれると 500 エラーになるケース
        mock_client = MagicMock()
        seq = [0]

        def fake_create_row_poison(space_id, title, parent_id, csv_body):
            if "POISON" in csv_body:
                raise RuntimeError("500 internal error")
            seq[0] += 1
            return {"id": f"tmp-{seq[0]}"}

        mock_client.create_database.side_effect = fake_create_row_poison
        mock_client.delete_database.return_value = True

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = migrate.run_debug_create_db_bisect(
                client=mock_client,
                space_id="sp-1",
                base_title="TestDB",
                parent_id=None,
                csv_body=csv_body,
            )
        out = buf.getvalue()
        self.assertEqual(rc, 1)
        self.assertIn("先頭 2 行は成功し、3 行目を追加した時点で失敗しました", out)
        self.assertIn("行 #3 は単体でも失敗するため、この行の内容自体が原因です", out)
        self.assertEqual(mock_client.delete_database.call_count, seq[0])

        # 2. 0件でも失敗するが、デフォルトViewのみにすると成功するケース (<views> 原因)
        mock_client2 = MagicMock()

        def fake_create_bad_views(space_id, title, parent_id, csv_body):
            if "カンバン" in csv_body:
                raise RuntimeError("500 view error")
            return {"id": "tmp-min"}

        mock_client2.create_database.side_effect = fake_create_bad_views
        mock_client2.delete_database.return_value = True

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = migrate.run_debug_create_db_bisect(
                client=mock_client2,
                space_id="sp-1",
                base_title="TestDB",
                parent_id=None,
                csv_body=csv_body,
            )
        out2 = buf2.getvalue()
        self.assertEqual(rc2, 1)
        self.assertIn("<views> 定義（ビュー/フィルタ/ソート/非表示列等）に原因があります", out2)
        mock_client2.delete_database.assert_called_once_with("tmp-min")

    def test_recover_db_deletes_old_db_reuses_checkpoint_and_recreates(self):
        """--recover-db が既存チェックポイントの親/子情報を再利用しつつ旧DB削除→再作成→検証まで行うこと"""
        from unittest.mock import MagicMock, patch
        import zipfile
        from src.checkpoint import MigrationCheckpoint

        root_id = "11111111-1111-1111-1111-111111111111"
        db_id = "22222222-2222-2222-2222-222222222222"
        zpath = os.path.join(self.tmpdir, "recover_db.zip")
        root_html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Root</title></head>
<body><article id="{root_id}" class="page sans"><header><h1 class="page-title">Root</h1></header>
<div class="page-body"><div class="collection-content" id="v1"><h4 class="collection-title">課題DB</h4></div></div>
</article></body></html>"""
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr(f"Root {root_id.replace('-', '')}.html", root_html)
            zf.writestr(f"Root/課題DB {db_id.replace('-', '')}.csv", "名前,メモ\n項目A,テスト\n")

        cp_path = os.path.join(self.tmpdir, "recover_cp.json")
        cp = MigrationCheckpoint(checkpoint_path=cp_path)
        cp.record_pass1(root_id, "conf-root-10", "Root", "https://example.atlassian.net/wiki/spaces/DOCS/pages/conf-root-10", "page")
        cp.record_pass1(db_id, "conf-old-db-99", "課題DB", "https://example.atlassian.net/wiki/spaces/DOCS/database/conf-old-db-99", "database")
        cp.save(force=True)

        mock_client = MagicMock()
        mock_client.base_url = "https://example.atlassian.net/wiki"
        mock_client.get_space_id.return_value = "sp-1"
        mock_client.get_database_by_title.return_value = None
        mock_client.delete_database.return_value = True
        mock_client.create_database.return_value = {
            "id": "conf-new-db-100",
            "title": "課題DB",
            "_links": {"webui": "/spaces/DOCS/database/conf-new-db-100"},
        }
        mock_client.get_database_by_id.return_value = {
            "id": "conf-new-db-100",
            "title": "課題DB",
            "parentId": "conf-root-10",
        }
        mock_client.get_database_views.return_value = [{"id": "v1", "name": "すべてのデータ", "type": "table"}]
        mock_client.get_database_entries.return_value = [{"id": "e1"}]
        mock_client.get_database_fields.return_value = [{"name": "名前", "type": "text"}, {"name": "メモ", "type": "text"}]
        mock_client.get_page_by_id.return_value = {
            "id": "conf-root-10",
            "title": "Root",
            "version": {"number": 1},
            "body": {"storage": {"value": "<p>old</p>"}},
            "space": {"key": "DOCS"},
        }

        with (
            patch("src.importer.ConfluenceClient", return_value=mock_client),
            patch("migrate.validate_api_credentials", return_value=None),
            patch("src.verifier.requests.get", return_value=MagicMock(ok=True, json=lambda: {"id": "conf-new-db-100", "title": "課題DB", "parentId": "conf-root-10"})),
        ):
            out, _ = self._run_main(
                [
                    "--zip", zpath,
                    "--no-dashboard",
                    "--recover-db", "課題DB",
                    "--checkpoint", cp_path,
                ],
                env=self.CONFLUENCE_ENV,
            )

        mock_client.delete_database.assert_called_once_with("conf-old-db-99")
        mock_client.create_database.assert_called_once()
        self.assertEqual(mock_client.create_database.call_args.kwargs["parent_id"], "conf-root-10")
        mock_client.update_page.assert_called()
        self.assertIn("conf-new-db-100", mock_client.update_page.call_args.kwargs["body"])
        self.assertIn("DBリカバリ完了! ID=conf-new-db-100", out)

        cp_after = MigrationCheckpoint(checkpoint_path=cp_path)
        cp_after.load()
        self.assertEqual(cp_after.get_node_info(db_id)["confluence_id"], "conf-new-db-100")

    def test_validate_api_credentials_falls_back_to_space_for_scoped_token(self):
        """read:user:confluence がないスコープ付きトークンでも get_space_id 成功時は認証チェックを通過すること"""
        from unittest.mock import MagicMock, patch

        mock_client = MagicMock()
        mock_client.base_url = "https://api.atlassian.com/ex/confluence/cloud-1/wiki"
        mock_client.auth = ("u", "tok")
        mock_client.get_current_user.return_value = None
        mock_client.get_space_id.return_value = "65899"

        with patch("src.importer.ConfluenceClient", return_value=mock_client):
            migrate.validate_api_credentials(
                conf_url="https://api.atlassian.com/ex/confluence/cloud-1/wiki",
                conf_user="u",
                conf_token="tok",
                conf_space="S",
            )
        mock_client.get_space_id.assert_called_once_with("S")

        # get_space_id も /rest/api/content も失敗する場合（v2/spaces が 200 でも）は SystemExit(1)
        mock_client.get_space_id.return_value = None
        with (
            patch("src.importer.ConfluenceClient", return_value=mock_client),
            patch("requests.get", side_effect=[MagicMock(ok=False, status_code=401), MagicMock(ok=True, status_code=200)]),
            self.assertRaises(SystemExit) as cm,
        ):
            migrate.validate_api_credentials(
                conf_url="https://api.atlassian.com/ex/confluence/cloud-1/wiki",
                conf_user="u",
                conf_token="tok",
                conf_space="S",
            )
        self.assertEqual(cm.exception.code, 1)

        # allow_v2_only=True (--verify-only) の場合は v2/spaces 200 で通過すること
        with (
            patch("src.importer.ConfluenceClient", return_value=mock_client),
            patch("requests.get", side_effect=[MagicMock(ok=False, status_code=401), MagicMock(ok=True, status_code=200)]),
        ):
            migrate.validate_api_credentials(
                conf_url="https://api.atlassian.com/ex/confluence/cloud-1/wiki",
                conf_user="u",
                conf_token="tok",
                conf_space="S",
                allow_v2_only=True,
            )

        # ユーザー取得は成功しても Space ID が取得できない場合は開始時に安全停止 (SystemExit(1)) すること
        mock_client.get_current_user.return_value = {"accountId": "acc-1"}
        mock_client.get_space_id.return_value = None
        with (
            patch("src.importer.ConfluenceClient", return_value=mock_client),
            self.assertRaises(SystemExit) as cm_sp,
        ):
            migrate.validate_api_credentials(
                conf_url="https://api.atlassian.com/ex/confluence/cloud-1/wiki",
                conf_user="u",
                conf_token="tok",
                conf_space="MISSING_SP",
            )
        self.assertEqual(cm_sp.exception.code, 1)

    def test_repair_inpage_links_only_with_subtree_id(self):
        """--repair-inpage-links-only が --subtree-id と組み合わせて Step 2 をスキップし、候補再検出と修復のみ実行すること。"""
        import zipfile
        zpath = os.path.join(self.tmpdir, "repair_only.zip")
        root_html = "<html><head><title>Root</title></head><body><h1 class='page-title'>Root</h1><div class='page-body'></div></body></html>"
        suba_html = (
            "<html><head><title>SubA</title></head><body><h1 class='page-title'>SubA</h1>"
            "<div class='page-body'>"
            "<p id='blk-1111'>See <a href='SubA%20aaaa000000000000000000000000aaaa.html'>See details</a></p>"
            "<h2 id='sec-2222'>TargetSec</h2>"
            "</div></body></html>"
        )
        subb_html = (
            "<html><head><title>SubB</title></head><body><h1 class='page-title'>SubB</h1>"
            "<div class='page-body'>"
            "<p id='blk-3333'>See <a href='SubB%20bbbb000000000000000000000000bbbb.html'>OtherSec</a></p>"
            "</div></body></html>"
        )
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Root 00000000000000000000000000000001.html", root_html.encode("utf-8"))
            zf.writestr("Root/SubA aaaa000000000000000000000000aaaa.html", suba_html.encode("utf-8"))
            zf.writestr("Root/SubB bbbb000000000000000000000000bbbb.html", subb_html.encode("utf-8"))

        reg_path = os.path.join(self.tmpdir, "reg.json")
        with open(reg_path, "w", encoding="utf-8") as f:
            json.dump({
                "nodes": {
                    "aaaa0000-0000-0000-0000-00000000aaaa": {
                        "confluence_id": "conf-suba",
                        "title": "SubA",
                        "node_type": "page",
                    }
                }
            }, f)

        cp_path = os.path.join(self.tmpdir, "cp_empty.json")
        with (
            patch("migrate.validate_api_credentials"),
            patch("src.importer.ConfluenceImporter.import_tree") as mock_import_tree,
            patch("src.importer.ConfluenceClient.get_page_by_id", return_value={"id": "conf-suba", "title": "SubA", "version": {"number": 1}, "space": {"key": "DOCS"}}),
            patch("src.importer.ConfluenceClient.update_page") as mock_update_page,
            patch("src.inpage_link_repairer.InPageLinkRepairer.fetch_notion_block", return_value={
                "type": "paragraph",
                "paragraph": {"rich_text": [{"plain_text": "TargetSec", "href": "https://www.notion.so/aaaa000000000000000000000000aaaa#sec2222"}]},
            }),
            patch("src.inpage_link_repairer.InPageLinkRepairer.extract_anchor_target_from_block", return_value="TargetSec"),
        ):
            out, _ = self._run_main([
                "--zip", zpath,
                "--checkpoint", cp_path,
                "--no-step1-cache",
                "--subtree-id", "aaaa0000-0000-0000-0000-00000000aaaa",
                "--registry", reg_path,
                "--repair-inpage-links-only",
                "--notion-token", "ntn_dummy",
                "--debug-report-dir", self.tmpdir,
            ], env=self.CONFLUENCE_ENV)

            mock_import_tree.assert_not_called()
            mock_update_page.assert_called_once()
            self.assertEqual(mock_update_page.call_args.kwargs["page_id"], "conf-suba")
            self.assertIn("事後修復のみモード完了", out)

    def test_write_failures_and_warnings_report_records_sanitized_cli_options(self):
        """移行レポートに指定オプションが記録され、トークン値がマスクされること。"""
        from datetime import datetime, timezone
        sanitized = migrate._sanitize_cli_args_for_report([
            "--zip", "export.zip",
            "--subtree-id", "aaaa-bbbb",
            "--notion-token", "ntn_secret_123",
            "--repair-inpage-links-only",
        ])
        self.assertIn("--zip export.zip", sanitized)
        self.assertIn("--subtree-id aaaa-bbbb", sanitized)
        self.assertIn("--notion-token ***", sanitized)
        self.assertNotIn("ntn_secret_123", sanitized)

        report_path = migrate.write_failures_and_warnings_report(
            finished_at=datetime(2026, 12, 9, 11, 40, 0, tzinfo=timezone.utc),
            output_dir=self.tmpdir,
            cli_options=sanitized,
        )
        with open(report_path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("- **指定オプション**:", content)
        self.assertIn("--repair-inpage-links-only", content)
        self.assertNotIn("ntn_secret_123", content)


if __name__ == "__main__":
    unittest.main()
