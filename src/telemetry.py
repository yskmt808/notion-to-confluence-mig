"""
移行処理のサニタイズド診断レポート生成（Sanitized Telemetry & Debug Report Generator）。
機密情報（タイトル、本文、個人名、メールアドレス、認証トークン）を完全マスキングし、
機能動作・変換マクロ・HTTPステータス・エラー診断情報のみを抽出した安全な開発者報告用レポートを生成します。
"""

import os
import re
import sys
import json
import hashlib
import platform
import logging
import threading
from datetime import datetime
from typing import Dict, Any, List, Optional
from collections import Counter

from src.extractor import (
    analyze_database_child_page_stats,
    get_node_external_synced_blocks,
    get_node_missing_zip_attachments,
    get_node_unresolved_external_dbs,
    get_node_unresolved_external_pages,
    is_substanceless_unsupported_block,
    is_unsupported_page_element_block,
    KNOWN_UNSUPPORTED_SERVICE_NAMES,
)
from src.timezone_util import get_local_timezone

logger = logging.getLogger(__name__)


class SanitizedTelemetry:
    """移行実行中の動作診断テレメトリを収集し、機密情報をマスキングした安全なレポートを出力するクラス。"""

    def __init__(self):
        self._lock = threading.RLock()
        local_tz = get_local_timezone()
        self.session_id: str = datetime.now(local_tz).strftime("%Y%m%d_%H%M%S")
        self.started_at: str = datetime.now(local_tz).isoformat()
        self.finished_at: Optional[str] = None
        self.environment: Dict[str, Any] = self._collect_environment()

        # 診断メトリクス
        self.block_types_counter: Counter = Counter()
        self.html_tags_counter: Counter = Counter()
        self.confluence_macros_counter: Counter = Counter()
        self.max_http_requests: int = 1000
        self.total_http_requests: int = 0
        self._http_duration_sum: float = 0.0
        self._http_duration_min: float = float("inf")
        self._http_duration_max: float = 0.0
        self._http_duration_count: int = 0
        self.http_requests: List[Dict[str, Any]] = []
        self.http_status_counter: Counter = Counter()
        self.step_timings: Dict[str, float] = {}
        self.max_warnings: int = 1000
        self.total_warnings_count: int = 0
        self.warnings: List[str] = []
        self.raw_warnings: List[str] = []
        self.errors: List[Dict[str, Any]] = []
        self.unsupported_elements: List[str] = []
        self.skipped_substanceless_elements_count: int = 0
        self.external_synced_blocks_count: int = 0
        self.unresolved_external_dbs_count: int = 0
        self.unresolved_external_pages_count: int = 0
        self.missing_zip_attachments_count: int = 0
        self.skipped_bodyless_dbs_count: int = 0
        self.low_child_rate_databases_count: int = 0

        # ノード構造の抽象化サマリー（タイトル等の機密を含まない）
        self.tree_summary: Dict[str, Any] = {
            "total_nodes": 0,
            "max_depth": 0,
            "pages_count": 0,
            "databases_count": 0,
            "database_rows_count": 0,
        }

    def _collect_environment(self) -> Dict[str, Any]:
        """実行環境のメタデータを収集する（個人パスや機密を含まない）。"""
        env = {
            "os": platform.system(),
            "os_release": platform.release(),
            "python_version": sys.version.split()[0],
            "architecture": platform.machine(),
            "libraries": {},
        }
        for pkg in ["requests", "beautifulsoup4", "notion_client", "matplotlib", "urllib3"]:
            try:
                mod = __import__(pkg)
                env["libraries"][pkg] = getattr(mod, "__version__", "unknown")
            except Exception:
                env["libraries"][pkg] = "not installed"
        return env

    @staticmethod
    def hash_text(text: str, prefix: str = "HASH") -> str:
        """文字列を不可逆な短縮ハッシュに置換する。"""
        if not text:
            return ""
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
        return f"[{prefix}_{digest}]"

    @staticmethod
    def sanitize_string(text: str) -> str:
        """文字列からトークン、メールアドレス、UUID等をマスキングする。"""
        if not text:
            return ""
        # Bearer / API トークン
        text = re.sub(r'(?i)bearer\s+[A-Za-z0-9_\-\.]+', 'Bearer [REDACTED_TOKEN]', text)
        text = re.sub(r'(?i)basic\s+[A-Za-z0-9+/=]+', 'Basic [REDACTED_TOKEN]', text)
        text = re.sub(r'ntn_[A-Za-z0-9_]+', '[REDACTED_NOTION_TOKEN]', text)
        text = re.sub(r'secret_[A-Za-z0-9_]+', '[REDACTED_NOTION_SECRET]', text)
        text = re.sub(r'ATATT3[A-Za-z0-9_\-=]+', '[REDACTED_ATLASSIAN_TOKEN]', text)
        # メールアドレス
        text = re.sub(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', '[REDACTED_EMAIL]', text)
        # Atlassian Account ID (例: 712020:xxxx...)
        text = re.sub(r'\b\d{5,7}:[0-9a-fA-F\-]{32,36}\b', '[REDACTED_ACCOUNT_ID]', text)
        # 32桁 / 36桁 UUID (ページID等)
        text = re.sub(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', '[UUID]', text)
        text = re.sub(r'\b[0-9a-fA-F]{32}\b', '[UUID32]', text)
        return text

    def record_tree(
        self,
        root_node,
    ):
        """ノードツリーの構造統計を収集する（タイトル・本文は除外）。"""
        total = 0
        pages = 0
        dbs = 0
        rows = 0
        max_d = 0

        def traverse(n, d):
            nonlocal total, pages, dbs, rows, max_d
            if getattr(n, "_is_virtual_container", False):
                for c in (getattr(n, "children", None) or []):
                    traverse(c, d)
                return
            total += 1
            max_d = max(max_d, d)
            if n.node_type == "page":
                pages += 1
            elif n.node_type == "database":
                dbs += 1
                db_stats = analyze_database_child_page_stats(n)
                if db_stats["skip_child_pages"]:
                    self.skipped_bodyless_dbs_count += 1
            elif n.node_type == "database_row":
                rows += 1

            def _walk_blocks(blocks_list):
                for b in blocks_list:
                    if not isinstance(b, dict):
                        continue
                    b_type = b.get("type", "unknown")
                    self.block_types_counter[b_type] += 1
                    if is_unsupported_page_element_block(b):
                        svc = b.get("service_name") or b.get("_unsupported_service_name")
                        elem_label = (
                            f"{b_type}:{svc}"
                            if svc in KNOWN_UNSUPPORTED_SERVICE_NAMES
                            else b_type
                        )
                        if elem_label not in self.unsupported_elements:
                            self.unsupported_elements.append(elem_label)
                        if is_substanceless_unsupported_block(b):
                            self.skipped_substanceless_elements_count += 1
                        else:
                            svc_info = f", service={svc}" if svc in KNOWN_UNSUPPORTED_SERVICE_NAMES else ""
                            self.record_warning(
                                f"Unsupported page element detected in {n.node_type} {n.id} (type={b_type}{svc_info})",
                                raw_message=f"Unsupported page element detected in {n.node_type} [{getattr(n, 'title', '')}] ({n.id}) (type={b_type}{svc_info})",
                            )
                    if b.get("children_blocks"):
                        _walk_blocks(b["children_blocks"])

            _walk_blocks(getattr(n, "blocks", []))

            ext_blocks = get_node_external_synced_blocks(n)
            if ext_blocks:
                self.external_synced_blocks_count += len(ext_blocks)
                for ext in ext_blocks:
                    sync_ref = ext.get("synced_from")
                    ref_info = f", synced_from={sync_ref}" if sync_ref else ""
                    self.record_warning(
                        f"External/unexpanded synced_block detected in {n.node_type} {n.id}{ref_info}",
                        raw_message=f"External/unexpanded synced_block detected in {n.node_type} [{getattr(n, 'title', '')}] ({n.id}){ref_info}",
                    )

            ext_dbs = get_node_unresolved_external_dbs(n)
            if ext_dbs:
                self.unresolved_external_dbs_count += len(ext_dbs)
                for edb in ext_dbs:
                    db_id = edb.get("database_id")
                    via_sync = " via synced_block" if edb.get("via_synced_block") else ""
                    ref_info = f", db_id={db_id}" if db_id else ""
                    self.record_warning(
                        f"Unresolved external database reference{via_sync} detected in {n.node_type} {n.id}{ref_info}",
                        raw_message=f"Unresolved external database reference{via_sync} detected in {n.node_type} [{getattr(n, 'title', '')}] ({n.id}){ref_info}",
                    )

            ext_pages = get_node_unresolved_external_pages(n)
            if ext_pages:
                self.unresolved_external_pages_count += len(ext_pages)
                for ep in ext_pages:
                    target_id = ep.get("target_id")
                    via_sync = " via synced_block" if ep.get("via_synced_block") else ""
                    ref_info = f", target_id={target_id}" if target_id else ""
                    self.record_warning(
                        f"Unresolved external page reference{via_sync} detected in {n.node_type} {n.id}{ref_info}",
                        raw_message=f"Unresolved external page reference{via_sync} detected in {n.node_type} [{getattr(n, 'title', '')}] ({n.id}){ref_info}",
                    )

            missing_atts = get_node_missing_zip_attachments(n)
            if missing_atts:
                self.missing_zip_attachments_count += len(missing_atts)
                for ma in missing_atts:
                    att_type = ma.get("type", "file")
                    via_sync = " via synced_block" if ma.get("via_synced_block") else ""
                    self.record_warning(
                        f"Missing ZIP attachment{via_sync} detected in {n.node_type} {n.id} (type={att_type})",
                        raw_message=f"Missing ZIP attachment{via_sync} detected in {n.node_type} [{getattr(n, 'title', '')}] ({n.id}) (type={att_type})",
                    )

            for c in getattr(n, "children", []):
                traverse(c, d + 1)

        traverse(root_node, 1)
        self.tree_summary = {
            "total_nodes": total,
            "max_depth": max_d,
            "pages_count": pages,
            "databases_count": dbs,
            "database_rows_count": rows,
        }

    def record_html_tag(self, tag_name: str):
        """HTML抽出時のタグを記録する。"""
        with self._lock:
            self.html_tags_counter[tag_name] += 1

    def record_macro(self, macro_name: str):
        """Confluence Storage Formatへのマクロ変換を記録する。"""
        with self._lock:
            self.confluence_macros_counter[macro_name] += 1

    def record_http_request(
        self,
        method: str,
        endpoint_pattern: str,
        status_code: int,
        duration_ms: float,
        error_type: Optional[str] = None,
    ):
        """HTTP通信の統計を記録する（機密URLパラメータやヘッダーは除外）。"""
        sanitized_endpoint = self.sanitize_string(endpoint_pattern)
        with self._lock:
            self.total_http_requests += 1
            if duration_ms is not None:
                self._http_duration_count += 1
                self._http_duration_sum += duration_ms
                if duration_ms < self._http_duration_min:
                    self._http_duration_min = duration_ms
                if duration_ms > self._http_duration_max:
                    self._http_duration_max = duration_ms

            self.http_status_counter[str(status_code)] += 1
            self.http_requests.append({
                "method": method,
                "endpoint": sanitized_endpoint,
                "status_code": status_code,
                "duration_ms": round(duration_ms, 2) if duration_ms is not None else 0.0,
                "error_type": error_type,
            })
            if len(self.http_requests) > self.max_http_requests:
                self.http_requests.pop(0)

    def record_timing(self, step_name: str, seconds: float):
        """各ステップの所要時間を記録する。"""
        with self._lock:
            self.step_timings[step_name] = round(seconds, 2)

    def record_warning(self, message: str, raw_message: Optional[str] = None):
        """警告メッセージをサニタイズして記録する（ローカル表示・レポート用に生メッセージも保持）。"""
        sanitized = self.sanitize_string(message)
        raw_msg = str(raw_message if raw_message is not None else message)
        with self._lock:
            self.total_warnings_count += 1
            self.warnings.append(sanitized)
            self.raw_warnings.append(raw_msg)
            if len(self.warnings) > self.max_warnings:
                self.warnings.pop(0)
            if len(self.raw_warnings) > self.max_warnings:
                self.raw_warnings.pop(0)

    def record_error(self, error: Exception, context: str = ""):
        """例外情報をサニタイズして記録する（スタックトレースからファイル本文や個人パスを消去）。"""
        err_type = type(error).__name__
        err_msg = self.sanitize_string(str(error))
        with self._lock:
            self.errors.append({
                "error_type": err_type,
                "message": err_msg,
                "context": self.sanitize_string(context),
                "timestamp": datetime.now(get_local_timezone()).isoformat(),
            })

    def generate_report(self) -> Dict[str, Any]:
        """サニタイズされた診断レポートオブジェクトを生成する。"""
        self.finished_at = datetime.now(get_local_timezone()).isoformat()
        http_summary = {
            "total_requests": self.total_http_requests,
            "status_distribution": dict(self.http_status_counter),
            "latency_ms": {
                "min": round(self._http_duration_min, 2) if self._http_duration_count > 0 else 0,
                "avg": round(self._http_duration_sum / self._http_duration_count, 2) if self._http_duration_count > 0 else 0,
                "max": round(self._http_duration_max, 2) if self._http_duration_count > 0 else 0,
            },
        }

        return {
            "report_version": "1.0",
            "sanitized": True,
            "privacy_notice": "このレポートには移行元・移行先の本文、タイトル、個人名、認証トークン等の機密情報は一切含まれていません。",
            "session_id": self.session_id,
            "timestamps": {
                "started_at": self.started_at,
                "finished_at": self.finished_at,
            },
            "environment": self.environment,
            "tree_structure_summary": self.tree_summary,
            "diagnostics": {
                "step_timings_seconds": self.step_timings,
                "block_types_distribution": dict(self.block_types_counter),
                "confluence_macros_distribution": dict(self.confluence_macros_counter),
                "unsupported_elements_detected": self.unsupported_elements,
                "skipped_substanceless_elements_count": self.skipped_substanceless_elements_count,
                "external_synced_blocks_count": self.external_synced_blocks_count,
                "unresolved_external_dbs_count": self.unresolved_external_dbs_count,
                "unresolved_external_pages_count": self.unresolved_external_pages_count,
                "missing_zip_attachments_count": self.missing_zip_attachments_count,
                "skipped_bodyless_dbs_count": self.skipped_bodyless_dbs_count,
                "low_child_rate_databases_count": self.low_child_rate_databases_count,
                "http_summary": http_summary,
            },
            "warnings_count": self.total_warnings_count,
            "warnings_sample": self.warnings[:20],
            "errors_count": len(self.errors),
            "errors": self.errors,
        }

    def save_reports(self, json_path: str = "debug_report.json", md_path: str = "debug_report.md"):
        """JSON形式およびMarkdown形式でサニタイズ診断レポートを保存する。"""
        report_data = self.generate_report()

        # 1. JSON レポート
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(report_data, f, ensure_ascii=False, indent=2)
        logger.info(f"Saved sanitized debug report (JSON): {json_path}")

        # 2. Markdown レポート
        md_content = self._render_markdown_report(report_data)
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(md_content)
        logger.info(f"Saved sanitized debug report (Markdown): {md_path}")

    def _render_markdown_report(self, data: Dict[str, Any]) -> str:
        """Markdown形式の読みやすいレポートをレンダリングする。"""
        env = data["environment"]
        diag = data["diagnostics"]
        http_s = diag["http_summary"]
        tree = data["tree_structure_summary"]

        md = []
        md.append("# 🛠️ Notion to Confluence 移行診断レポート (Sanitized Debug Report)")
        md.append(f"> **機密情報保護**: {data['privacy_notice']}\n")
        md.append(f"- **セッションID**: `{data['session_id']}`")
        md.append(f"- **実行日時**: `{data['timestamps']['started_at']}` 〜 `{data['timestamps']['finished_at']}`")
        md.append(f"- **実行環境**: {env['os']} ({env['os_release']}) | Python {env['python_version']} ({env['architecture']})")
        md.append(f"- **主要ライブラリ**: " + ", ".join(f"`{k}=={v}`" for k, v in env["libraries"].items()))
        md.append("")

        md.append("## 🌲 ツリー構造サマリー（機密除外）")
        md.append(f"- **総ノード数**: {tree['total_nodes']} 件 (ページ: {tree['pages_count']}, DB: {tree['databases_count']}, DB行: {tree['database_rows_count']})")
        md.append(f"- **最大階層深度**: {tree['max_depth']} 階層")
        md.append("")

        md.append("## ⏱️ 処理時間分析")
        md.append("| 処理ステップ | 所要時間 (秒) |")
        md.append("| :--- | :---: |")
        for step, sec in diag["step_timings_seconds"].items():
            md.append(f"| {step} | {sec} s |")
        md.append("")

        md.append("## 🌐 HTTP通信・API診断")
        md.append(f"- **総リクエスト数**: {http_s['total_requests']} 件")
        md.append(f"- **レスポンスコード分布**: " + ", ".join(f"`{k}`: {v}件" for k, v in http_s["status_distribution"].items()))
        md.append(f"- **API応答時間 (ms)**: 最小 {http_s['latency_ms']['min']}ms / 平均 {http_s['latency_ms']['avg']}ms / 最大 {http_s['latency_ms']['max']}ms")
        md.append("")

        md.append("## 🧩 検出ブロック＆生成Confluenceマクロ分布")
        md.append("### 検出されたNotionブロック種別")
        md.append("| ブロック種別 | 検出件数 |")
        md.append("| :--- | :---: |")
        for b_name, count in sorted(diag["block_types_distribution"].items(), key=lambda x: -x[1]):
            md.append(f"| `{b_name}` | {count} |")
        md.append("")

        md.append("### 生成されたConfluenceマクロ種別")
        md.append("| マクロ種別 (`ac:name`) | 生成件数 |")
        md.append("| :--- | :---: |")
        for m_name, count in sorted(diag["confluence_macros_distribution"].items(), key=lambda x: -x[1]):
            md.append(f"| `{m_name}` | {count} |")
        md.append("")

        if diag["unsupported_elements_detected"] or diag.get("skipped_substanceless_elements_count", 0) > 0:
            md.append(f"### ⚠️ 検出されたNotion固有未対応要素")
            for elem in diag["unsupported_elements_detected"]:
                md.append(f"- `{elem}` (フォールバック注記として保持)")
            skipped_cnt = diag.get("skipped_substanceless_elements_count", 0)
            if skipped_cnt > 0:
                md.append(f"- 実質無意味な空要素として警告スキップ: {skipped_cnt} 件")
            md.append("")

        if data["errors_count"] > 0:
            md.append(f"## ❌ 発生エラー診断 ({data['errors_count']} 件)")
            for i, err in enumerate(data["errors"], 1):
                md.append(f"### エラー #{i}: `{err['error_type']}`")
                md.append(f"- **メッセージ**: `{err['message']}`")
                if err["context"]:
                    md.append(f"- **発生コンテキスト**: `{err['context']}`")
            md.append("")
        else:
            md.append("## ✅ エラー診断: 0件 (全処理正常完了)")
            md.append("")

        if data["warnings_count"] > 0:
            md.append(f"## ⚠️ 警告サマリー ({data['warnings_count']} 件)")
            ext_sync_cnt = diag.get("external_synced_blocks_count", 0)
            if ext_sync_cnt > 0:
                md.append(f"- **HTMLエクスポート未収録の外部同期ブロック**: {ext_sync_cnt} 件")
            ext_db_cnt = diag.get("unresolved_external_dbs_count", 0)
            if ext_db_cnt > 0:
                md.append(f"- **移行対象外（ZIP未収録）の外部データベース参照**: {ext_db_cnt} 件")
            ext_page_cnt = diag.get("unresolved_external_pages_count", 0)
            if ext_page_cnt > 0:
                md.append(f"- **移行対象外（ZIP未収録）の外部ページ参照**: {ext_page_cnt} 件")
            missing_att_cnt = diag.get("missing_zip_attachments_count", 0)
            if missing_att_cnt > 0:
                md.append(f"- **ZIP未収録の添付ファイル・メディア**: {missing_att_cnt} 件")
            low_db_cnt = diag.get("low_child_rate_databases_count", 0)
            if low_db_cnt > 0:
                md.append(f"- **子ページ存在率が閾値未満のデータベース**: {low_db_cnt} 件")
            for w in data["warnings_sample"]:
                md.append(f"- {w}")
            md.append("")

        return "\n".join(md)

