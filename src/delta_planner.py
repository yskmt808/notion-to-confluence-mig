"""
事前転送スナップショットの生成・最終差分移行の差分判定（ADDED / MODIFIED / UNCHANGED / DELETED）
および Confluence Databases v2 API によるレコード単位差分更新モジュール。
"""

from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

from src.atomic_io import atomic_write_text
from src.extractor import (
    collect_missing_zip_attachments_from_blocks,
    is_empty_database_row,
    normalize_notion_id,
)
from src.network_retry import execute_with_dns_recovery

logger = logging.getLogger(__name__)

SNAPSHOT_VERSION = 1


def generate_delta_transfer_report_markdown(
    *,
    project_id: str,
    group_id: str,
    env: str,
    phase: str,
    mode: str,
    executed_at: str = "",
    since_iso: str = "",
    elapsed_sec: float = 0.0,
    delta_summary: Optional[Dict[str, Any]] = None,
    manual_csv_dbs: Optional[List[Dict[str, Any]]] = None,
    manual_new_dbs: Optional[List[Dict[str, Any]]] = None,
    top_level_items: Optional[List[Dict[str, Any]]] = None,
    failed_items: Optional[List[Dict[str, Any]]] = None,
    unregistered_dbs: Optional[List[Dict[str, Any]]] = None,
    deleted_nodes: Optional[List[Dict[str, Any]]] = None,
    auto_applied_db_puts: Optional[List[Dict[str, Any]]] = None,
    auto_applied_pages: Optional[List[Dict[str, Any]]] = None,
    auto_created_pages: Optional[List[Dict[str, Any]]] = None,
    auto_created_dbs: Optional[List[Dict[str, Any]]] = None,
    artifacts: Optional[Dict[str, str]] = None,
) -> str:
    """差分転送レポート（手動操作が必要な項目を最上部に集約した Markdown）を生成する。"""
    csv_dbs = list(manual_csv_dbs or [])
    new_dbs = list(manual_new_dbs or [])
    top_items = list(top_level_items or [])
    fails = list(failed_items or [])
    unreg_dbs = list(unregistered_dbs or [])
    dels = list(deleted_nodes or [])

    db_puts = list(auto_applied_db_puts or [])
    upd_pages = list(auto_applied_pages or [])
    new_pages = list(auto_created_pages or [])
    new_auto_dbs = list(auto_created_dbs or [])

    total_manual = len(csv_dbs) + len(new_dbs) + len(top_items) + len(fails) + len(unreg_dbs) + len(dels)
    exec_ts = executed_at or datetime.datetime.now(datetime.timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")

    lines: List[str] = [
        f"# 差分転送レポート ({project_id} / {group_id})",
        "",
        "## 実行サマリ",
        "",
        "| 項目 | 内容 |",
        "| --- | --- |",
        f"| 環境 / フェーズ / 方式 | `{env}` / `{phase}` / `{mode}` |",
        f"| 実行時刻 | {exec_ts} |",
    ]
    if since_iso:
        lines.append(f"| 差分基準時刻 (`since`) | `{since_iso}` |")
    lines.extend([
        f"| 所要時間 | {elapsed_sec:.1f} 秒 |",
        f"| **要手動対応（合計）** | **{total_manual} 件** |",
        f"| 自動反映（DB PUT / 更新ページ / 新規ページ / 新規DB） | {len(db_puts)} / {len(upd_pages)} / {len(new_pages)} / {len(new_auto_dbs)} |",
    ])
    if delta_summary:
        lines.append(f"| 差分スキャン内訳 | `{json.dumps(delta_summary, ensure_ascii=False)}` |")
    lines.append("")

    # --- 最重要: 手動操作が必要な項目 ---
    lines.append("## 手動操作が必要な項目（要対応）")
    lines.append("")
    if total_manual == 0:
        lines.append("✅ 手動操作が必要な項目はありません。")
        lines.append("")
    else:
        if csv_dbs:
            lines.append(f"### 1. 差分CSVの手動インポートが必要なDB ({len(csv_dbs)} 件)")
            lines.append("")
            lines.append("既存DB本体は作り直さずに維持しています。以下の手順で Web UI から CSV インポートするか、スキーマ変更等があれば `redo-subtree` を実行してください。")
            lines.append("")
            for item in csv_dbs:
                title = item.get("title") or "(無題)"
                nid = item.get("notion_id") or ""
                db_url = item.get("db_url") or ""
                reason = item.get("reason") or "-"
                csv_rows = item.get("csv_rows", 0)
                csv_path = item.get("csv_path") or "-"
                uploaded = "添付済み" if item.get("csv_uploaded") else "未添付（ローカルCSV参照）"
                notice_pid = item.get("notice_page_id") or "-"
                redo_cmd = item.get("redo_cmd") or ""
                lines.append(f"- [ ] **{title}** (`{nid}`)")
                if db_url:
                    lines.append(f"  - Confluence DB: {db_url}")
                lines.append(f"  - 理由: `{reason}`")
                lines.append(f"  - 差分CSV: `{csv_path}`（{csv_rows} 行 / {uploaded} / 案内先ページID: `{notice_pid}`）")
                if item.get("agg_summary"):
                    lines.append(f"  - 詳細/子ページ自動更新: {item['agg_summary']}")
                if redo_cmd:
                    lines.append(f"  - DB作り直しが必要な場合: `{redo_cmd}`")
            lines.append("")

        if new_dbs:
            lines.append(f"### 2. 再エクスポート・個別移行が必要な新規DB ({len(new_dbs)} 件)")
            lines.append("")
            lines.append("トリアージ設定が `manual`（大規模・リレーション・リッチビュー・参照あり等）のため自動作成をスキップしています。対象サブツリーを再エクスポートして個別移行するか、`new_db_triage.csv` の `migration_mode` を変更して再実行してください。")
            lines.append("")
            for item in new_dbs:
                title = item.get("title") or "(無題)"
                nid = item.get("notion_id") or ""
                url = item.get("url") or ""
                lines.append(f"- [ ] **{title}** (`{nid}`)")
                if url:
                    lines.append(f"  - Notion URL: {url}")
                if item.get("parent_notion_id"):
                    lines.append(f"  - 親Notion ID: `{item['parent_notion_id']}`")
            lines.append("")

        if top_items:
            lines.append(f"### 3. 親ページ未特定のためスペース最上位に配置された要素 ({len(top_items)} 件)")
            lines.append("")
            lines.append("Confluence UI 上で正しい親ページ配下へ移動してください。")
            lines.append("")
            for item in top_items:
                title = item.get("title") or "(無題)"
                ntype = item.get("node_type") or "?"
                nid = item.get("notion_id") or ""
                cid = item.get("confluence_id") or ""
                url = item.get("url") or ""
                pid = item.get("parent_notion_id") or "空"
                lines.append(f"- [ ] [{ntype}] **{title}** (Notion: `{nid}` / Confluence: `{cid}` / 元親ID: `{pid}`)")
                if url:
                    lines.append(f"  - URL: {url}")
            lines.append("")

        if fails:
            lines.append(f"### 4. 取得・作成・更新に失敗した項目 ({len(fails)} 件)")
            lines.append("")
            lines.append("エラー内容を確認し、解消後に再実行してください。")
            lines.append("")
            for item in fails:
                kind = item.get("kind") or "error"
                title = item.get("title") or ""
                nid = item.get("notion_id") or ""
                err = item.get("error") or ""
                label = f"**{title}** (`{nid}`)" if title else f"`{nid}`"
                lines.append(f"- [ ] [{kind}] {label}: {err}")
            lines.append("")

        if unreg_dbs:
            lines.append(f"### 5. レジストリ未登録（`confluence_id` 欠損）の既存DB ({len(unreg_dbs)} 件)")
            lines.append("")
            for item in unreg_dbs:
                lines.append(f"- [ ] `{item.get('notion_id') or ''}`: {item.get('reason') or 'confluence_id 未登録'}")
            lines.append("")

        if dels:
            lines.append(f"### 6. Notion 側で削除が検知されたノード ({len(dels)} 件)")
            lines.append("")
            lines.append("誤削除防止のため自動削除は行っていません。必要に応じて Confluence 上で手動整理してください。")
            lines.append("")
            for item in dels:
                title = item.get("title") or "(無題)"
                nid = item.get("notion_id") or ""
                cid = item.get("confluence_id") or "-"
                lines.append(f"- [ ] [{item.get('node_type') or '?'}] **{title}** (Notion: `{nid}` / Confluence: `{cid}`)")
            lines.append("")

    # --- 自動反映済み一覧 ---
    lines.append("## 自動反映済み一覧")
    lines.append("")
    if not (db_puts or upd_pages or new_pages or new_auto_dbs):
        lines.append("- 自動反映された項目はありません。")
        lines.append("")
    else:
        if db_puts:
            lines.append(f"### 既存DB（API PUT 反映成功: {len(db_puts)} 件）")
            for item in db_puts:
                lines.append(
                    f"- **{item.get('title') or ''}** (`{item.get('notion_id') or ''}` -> `{item.get('confluence_id') or ''}`): "
                    f"add={item.get('added', 0)}, update={item.get('updated', 0)}"
                    + (f" / {item['agg_summary']}" if item.get("agg_summary") else "")
                )
            lines.append("")
        if upd_pages:
            lines.append(f"### 更新ページ ({len(upd_pages)} 件)")
            for item in upd_pages:
                u = f" ({item['url']})" if item.get("url") else ""
                lines.append(f"- **{item.get('title') or ''}** (`{item.get('notion_id') or ''}` -> `{item.get('confluence_id') or ''}`){u}")
            lines.append("")
        if new_pages:
            lines.append(f"### 新規作成ページ ({len(new_pages)} 件)")
            for item in new_pages:
                u = f" ({item['url']})" if item.get("url") else ""
                lines.append(f"- **{item.get('title') or ''}** (`{item.get('notion_id') or ''}` -> `{item.get('confluence_id') or ''}`, parent=`{item.get('parent_id') or '最上位'}`){u}")
            lines.append("")
        if new_auto_dbs:
            lines.append(f"### 新規作成DB ({len(new_auto_dbs)} 件)")
            for item in new_auto_dbs:
                u = f" ({item['url']})" if item.get("url") else ""
                lines.append(f"- **{item.get('title') or ''}** (`{item.get('notion_id') or ''}` -> `{item.get('confluence_id') or ''}`, mode=`{item.get('mode') or ''}`, parent=`{item.get('parent_id') or '最上位'}`){u}")
            lines.append("")

    if artifacts:
        lines.append("## 関連ファイル")
        lines.append("")
        for label, p_val in artifacts.items():
            if p_val:
                lines.append(f"- {label}: `{p_val}`")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def save_delta_transfer_report(path: str, markdown_text: str) -> str:
    """差分転送レポート Markdown をアトミック保存する。"""
    atomic_write_text(
        path,
        markdown_text,
        prefix=".delta_report_",
        suffix=".tmp",
        encoding="utf-8",
    )
    return path


def _strip_ephemeral_for_hash(obj: Any) -> Any:
    """ハッシュ計算用に一時バイナリ・ランタイム専用キー・添付ファイル欠損メタデータを除外した正規化構造を返す。"""
    if isinstance(obj, dict):
        btype = obj.get("type")
        out: Dict[str, Any] = {}
        for k in sorted(obj.keys()):
            ks = str(k)
            if ks in (
                "_attachment_bytes",
                "_local_bytes",
                "_attachment_zip_path",
                "_attachment_zip_entry",
                "_attachment_uploaded",
                "_attachment_missing_in_zip",
                "_missing_attachment_src",
                "_missing_attachment_warning",
            ):
                continue
            val = obj[k]
            # 添付ファイルなしZIPでは file/pdf/image 等が type="external" かつ未解決URLになるため、
            # ローカル添付パスは _attachment_filename（またはデコード済みbasename）で正規化する
            if ks == btype and isinstance(val, dict) and btype in ("image", "file", "pdf", "video", "audio"):
                media_url = ""
                if isinstance(val.get("file"), dict) and val["file"].get("url"):
                    media_url = str(val["file"]["url"])
                elif isinstance(val.get("external"), dict) and val["external"].get("url"):
                    media_url = str(val["external"]["url"])
                if media_url and not media_url.startswith(("http://", "https://", "data:")):
                    import unicodedata
                    import urllib.parse
                    att_fn = str(obj.get("_attachment_filename") or "").strip()
                    norm_name = att_fn or os.path.basename(urllib.parse.unquote(media_url.split("?")[0].split("#")[0]))
                    media_url = unicodedata.normalize("NFC", norm_name)
                out[ks] = {
                    "caption": _strip_ephemeral_for_hash(val.get("caption") or []),
                    "url": media_url,
                }
                continue
            out[ks] = _strip_ephemeral_for_hash(val)
        return out
    if isinstance(obj, (list, tuple)):
        return [_strip_ephemeral_for_hash(x) for x in obj]
    if isinstance(obj, (bytes, bytearray)):
        return hashlib.sha1(bytes(obj)).hexdigest()
    return obj


def compute_node_content_hash(node: Any) -> str:
    """PageNode の内容（タイトル・アイコン・カバー・プロパティ・本文ブロック）から決定的な SHA-256 ハッシュを算出する。"""
    cover = getattr(node, "cover", None)
    cover_norm = _strip_ephemeral_for_hash(cover) if cover else None
    payload = {
        "node_type": getattr(node, "node_type", "page"),
        "title": getattr(node, "title", "") or "",
        "icon": getattr(node, "icon", None),
        "cover": cover_norm,
        "properties": _strip_ephemeral_for_hash(getattr(node, "properties", None) or {}),
        "blocks": _strip_ephemeral_for_hash(getattr(node, "blocks", None) or []),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _extract_db_schema_keys(db_node: Any) -> List[str]:
    props = getattr(db_node, "properties", None) or {}
    schema = props.get("schema") if isinstance(props, dict) else None
    if isinstance(schema, dict) and schema:
        return sorted(str(k) for k in schema.keys())
    keys: Set[str] = set()
    for c in (getattr(db_node, "children", None) or []):
        if getattr(c, "node_type", "") == "database_row" and not is_empty_database_row(c):
            cprops = getattr(c, "properties", None) or {}
            if isinstance(cprops, dict):
                keys.update(str(k) for k in cprops.keys())
    return sorted(keys)


def build_tree_snapshot(
    root_node: Any,
    migration_map: Optional[Dict[str, Dict[str, Any]]] = None,
    group_id: str = "",
) -> Dict[str, Any]:
    """事前転送・最終移行時点のノード＆DB行スナップショット辞書を構築する。"""
    mmap = migration_map or {}
    norm_mmap: Dict[str, Dict[str, Any]] = {}
    for k, v in mmap.items():
        nk = normalize_notion_id(k) or str(k)
        norm_mmap[nk] = v

    nodes: Dict[str, Dict[str, Any]] = {}

    def _walk(node: Any) -> None:
        if node is None:
            return
        if getattr(node, "_is_virtual_container", False):
            for c in (getattr(node, "children", None) or []):
                _walk(c)
            return

        ntype = getattr(node, "node_type", "page")
        if ntype == "database_row" and is_empty_database_row(node):
            return

        raw_id = getattr(node, "id", "") or ""
        nid = normalize_notion_id(raw_id) or str(raw_id)
        minfo = norm_mmap.get(nid) or mmap.get(raw_id) or {}

        entry: Dict[str, Any] = {
            "notion_id": nid,
            "node_type": ntype,
            "title": getattr(node, "title", "") or "",
            "content_hash": compute_node_content_hash(node),
            "last_edited_time": getattr(node, "last_edited_time", None) or "",
            "confluence_id": str(minfo.get("confluence_id") or ""),
            "url": str(minfo.get("url") or ""),
        }
        if minfo.get("wrapper_page_id"):
            entry["wrapper_page_id"] = str(minfo["wrapper_page_id"])
            w_info = norm_mmap.get(f"{nid}__wrapper") or {}
            if w_info.get("url"):
                entry["wrapper_url"] = str(w_info["url"])
        if minfo.get("wrapper_url") and "wrapper_url" not in entry:
            entry["wrapper_url"] = str(minfo["wrapper_url"])
        if ntype == "database":
            entry["schema_keys"] = _extract_db_schema_keys(node)
            rows_snap: Dict[str, Dict[str, Any]] = {}
            for row_c in (getattr(node, "children", None) or []):
                if getattr(row_c, "node_type", "") == "database_row" and not is_empty_database_row(row_c):
                    r_nid = normalize_notion_id(getattr(row_c, "id", "") or "") or str(getattr(row_c, "id", ""))
                    rows_snap[r_nid] = {
                        "notion_id": r_nid,
                        "title": getattr(row_c, "title", "") or "",
                        "content_hash": compute_node_content_hash(row_c),
                        "last_edited_time": getattr(row_c, "last_edited_time", None) or "",
                    }
            entry["rows"] = rows_snap

        nodes[nid] = entry
        for c in (getattr(node, "children", None) or []):
            _walk(c)

    _walk(root_node)
    return {
        "version": SNAPSHOT_VERSION,
        "group_id": group_id,
        "captured_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "nodes": nodes,
    }


def save_snapshot(path: str, snapshot: Dict[str, Any]) -> str:
    """スナップショットJSONをアトミック保存する。"""
    atomic_write_text(
        path,
        json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")),
        prefix=".snapshot_",
        suffix=".tmp",
        encoding="utf-8",
        chmod_mode=0o600,
    )
    return path


def load_snapshot(path: str) -> Optional[Dict[str, Any]]:
    """保存済みスナップショットJSONを読み込む。存在しない場合は None を返す。"""
    if not path or not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("nodes"), dict):
        return None
    return data


@dataclass
class DatabaseRowDelta:
    db_id: str
    db_title: str
    schema_changed: bool = False
    added_row_ids: List[str] = field(default_factory=list)
    modified_row_ids: List[str] = field(default_factory=list)
    deleted_row_ids: List[str] = field(default_factory=list)
    unchanged_row_ids: List[str] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        return bool(
            self.schema_changed
            or self.added_row_ids
            or self.modified_row_ids
            or self.deleted_row_ids
        )


@dataclass
class DeltaPlan:
    added_ids: Set[str] = field(default_factory=set)
    modified_ids: Set[str] = field(default_factory=set)
    unchanged_ids: Set[str] = field(default_factory=set)
    deleted_nodes: List[Dict[str, Any]] = field(default_factory=list)
    db_row_deltas: Dict[str, DatabaseRowDelta] = field(default_factory=dict)

    def summary_dict(self) -> Dict[str, Any]:
        return {
            "added": len(self.added_ids),
            "modified": len(self.modified_ids),
            "unchanged": len(self.unchanged_ids),
            "deleted": len(self.deleted_nodes),
            "databases_with_row_changes": sum(1 for d in self.db_row_deltas.values() if d.has_changes),
        }


def compute_tree_delta(current_root: Any, prev_snapshot: Optional[Dict[str, Any]]) -> DeltaPlan:
    """最新ツリーと事前転送スナップショットを比較し、ノード単位およびDB行単位の差分計画を算出する。"""
    plan = DeltaPlan()
    prev_nodes: Dict[str, Dict[str, Any]] = (prev_snapshot or {}).get("nodes") or {}
    current_snap = build_tree_snapshot(current_root)
    curr_nodes: Dict[str, Dict[str, Any]] = current_snap["nodes"]

    for nid, curr in curr_nodes.items():
        prev = prev_nodes.get(nid)
        if prev is None:
            plan.added_ids.add(nid)
            continue

        if curr.get("node_type") == "database":
            prev_schema = prev.get("schema_keys") or []
            curr_schema = curr.get("schema_keys") or []
            prev_rows = prev.get("rows") or {}
            curr_rows = curr.get("rows") or {}

            row_delta = DatabaseRowDelta(
                db_id=nid,
                db_title=curr.get("title") or "",
                schema_changed=(prev_schema != curr_schema),
            )
            for rid, rcurr in curr_rows.items():
                rprev = prev_rows.get(rid)
                if rprev is None:
                    row_delta.added_row_ids.append(rid)
                elif rprev.get("content_hash") != rcurr.get("content_hash"):
                    row_delta.modified_row_ids.append(rid)
                else:
                    row_delta.unchanged_row_ids.append(rid)
            for rid in prev_rows.keys():
                if rid not in curr_rows:
                    row_delta.deleted_row_ids.append(rid)

            plan.db_row_deltas[nid] = row_delta
            if curr.get("content_hash") != prev.get("content_hash") or row_delta.has_changes:
                plan.modified_ids.add(nid)
            else:
                plan.unchanged_ids.add(nid)
        else:
            if curr.get("content_hash") != prev.get("content_hash"):
                plan.modified_ids.add(nid)
            else:
                plan.unchanged_ids.add(nid)

    for prev_nid, prev in prev_nodes.items():
        if prev_nid not in curr_nodes:
            plan.deleted_nodes.append({
                "notion_id": prev_nid,
                "title": prev.get("title") or "",
                "node_type": prev.get("node_type") or "page",
                "confluence_id": prev.get("confluence_id") or "",
            })

    return plan


def apply_database_row_level_delta(
    client: Any,
    converter: Any,
    db_node: Any,
    db_conf_id: str,
    row_delta: DatabaseRowDelta,
    child_link_map: Optional[Dict[str, str]] = None,
    use_text_title: bool = True,
    add_hidden_link_col: bool = True,
    prev_snapshot_rows: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """
    Confluence Databases v2 PUT API (`operation_type=add/update/delete`) でレコード単位の差分更新を試みる。
    スキーマ変更・PUT非対応・HTTPエラー時は (False, {"reason": ...}) を返し、呼び出し側で安全にフォールバック可能にする。
    """
    if not row_delta.has_changes:
        return True, {"added": 0, "updated": 0, "deleted": 0, "skipped": True}
    if row_delta.schema_changed:
        return False, {"reason": "schema_changed"}
    if getattr(client, "_database_put_unsupported", False) is True:
        return False, {"reason": "database_put_unsupported"}

    put_base = getattr(client, "_db_put_base_url", None) or getattr(client, "base_url", "")
    put_auth = getattr(client, "_db_put_auth", None) or getattr(client, "auth", None)
    if not put_base or not put_auth:
        return False, {"reason": "missing_put_credentials"}

    # 最新DB本体から version を取得
    url_db = f"{put_base}/api/v2/databases/{db_conf_id}"
    try:
        r_get = requests.get(url_db, auth=put_auth, timeout=15)
        if not r_get.ok:
            return False, {"reason": f"get_database_failed_{r_get.status_code}"}
        cur_ver = (r_get.json() or {}).get("version", {}).get("number", 1)
    except Exception as e:
        return False, {"reason": f"get_database_error: {e}"}

    # 既存エントリ一覧を取得し、行タイトル -> entry_index (0-based) マップを作成（重複行タイトルを検知）
    entries = client.get_database_entries(db_conf_id, expected_count=0, timeout_sec=5) or []
    title_to_entry_idx: Dict[str, int] = {}
    duplicate_titles: Set[str] = set()
    for idx, ent in enumerate(entries):
        vals = ent.get("values") if isinstance(ent, dict) else None
        if not isinstance(vals, dict):
            continue
        for v in vals.values():
            if isinstance(v, dict):
                txt = str(v.get("plain") or v.get("value") or v.get("title") or "").strip()
            elif isinstance(v, str):
                txt = v.strip()
            else:
                txt = ""
            if txt:
                if txt in title_to_entry_idx:
                    duplicate_titles.add(txt)
                else:
                    title_to_entry_idx[txt] = idx
                break

    # Confluence 側の実フィールド定義に合わせて use_text_title / add_hidden_link_col を自動補正
    eff_use_text_title = use_text_title
    eff_add_hidden_link_col = add_hidden_link_col
    if hasattr(client, "get_database_fields"):
        try:
            remote_fields = client.get_database_fields(db_conf_id)
            if isinstance(remote_fields, list) and remote_fields and isinstance(remote_fields[0], dict):
                field_names = {str(f.get("name") or "").strip() for f in remote_fields}
                eff_add_hidden_link_col = "_詳細" in field_names
                first_type = str(remote_fields[0].get("type") or "").strip().lower()
                if first_type == "confluence-page-link":
                    eff_use_text_title = False
                elif first_type:
                    eff_use_text_title = True
        except Exception:
            pass

    # converter で最新の全行CSVを生成し、<data> セクションから行ごとのCSV値を取得
    full_csv = converter.generate_database_csv(
        db_node,
        child_link_map or {},
        use_text_title=eff_use_text_title,
        add_hidden_link_col=eff_add_hidden_link_col,
    )
    lines = (full_csv or "").splitlines()
    try:
        data_start = lines.index("<data>")
        data_end = lines.index("</data>", data_start + 1)
    except ValueError:
        return False, {"reason": "invalid_generated_csv"}
    if data_start + 1 >= data_end:
        return False, {"reason": "empty_generated_csv"}

    header_line = lines[data_start + 1]
    data_lines = lines[data_start + 2 : data_end]

    active_rows = [
        c for c in (getattr(db_node, "children", None) or [])
        if getattr(c, "node_type", "") == "database_row" and not is_empty_database_row(c)
    ]
    if len(active_rows) != len(data_lines):
        return False, {"reason": f"row_count_mismatch({len(active_rows)}!={len(data_lines)})"}

    row_csv_by_id: Dict[str, Tuple[str, str]] = {}
    for row_node, csv_line in zip(active_rows, data_lines):
        rnid = normalize_notion_id(getattr(row_node, "id", "") or "") or str(getattr(row_node, "id", ""))
        row_csv_by_id[rnid] = ((getattr(row_node, "title", "") or "").strip(), csv_line)

    ops_lines: List[str] = [f"operation_type,entry_index,{header_line}"]
    added_cnt = 0
    updated_cnt = 0
    deleted_cnt = 0

    for rid in row_delta.added_row_ids:
        if rid in row_csv_by_id:
            _, csv_line = row_csv_by_id[rid]
            ops_lines.append(f"add,,{csv_line}")
            added_cnt += 1

    for rid in row_delta.modified_row_ids:
        if rid not in row_csv_by_id:
            continue
        rtitle, csv_line = row_csv_by_id[rid]
        prev_title = ((prev_snapshot_rows or {}).get(rid) or {}).get("title", "").strip()
        matched_title = rtitle if rtitle in title_to_entry_idx else (prev_title if prev_title in title_to_entry_idx else "")
        if matched_title and matched_title in duplicate_titles:
            return False, {"reason": f"duplicate_row_title_ambiguous:{matched_title}"}
        e_idx = title_to_entry_idx.get(matched_title) if matched_title else None
        if e_idx is None:
            return False, {"reason": f"entry_index_not_found_for_update:{rtitle}"}
        ops_lines.append(f"update,{e_idx},{csv_line}")
        updated_cnt += 1

    # 削除は entry_index 降順で指定
    del_indices: List[int] = []
    for rid in row_delta.deleted_row_ids:
        prev_title = ((prev_snapshot_rows or {}).get(rid) or {}).get("title", "").strip()
        if prev_title and prev_title in duplicate_titles:
            return False, {"reason": f"duplicate_row_title_ambiguous:{prev_title}"}
        e_idx = title_to_entry_idx.get(prev_title) if prev_title else None
        if e_idx is None:
            return False, {"reason": f"entry_index_not_found_for_delete:{prev_title or rid}"}
        del_indices.append(e_idx)
    for e_idx in sorted(set(del_indices), reverse=True):
        buf = io.StringIO()
        csv.writer(buf).writerow(["delete", str(e_idx)])
        ops_lines.append(buf.getvalue().strip())
        deleted_cnt += 1

    if added_cnt + updated_cnt + deleted_cnt == 0:
        return True, {"added": 0, "updated": 0, "deleted": 0}

    put_csv = "<data>\n" + "\n".join(ops_lines) + "\n</data>"
    try:
        r_put = requests.put(
            url_db,
            json={
                "id": str(db_conf_id),
                "version": {"number": cur_ver + 1},
                "body": {"representation": "csv", "value": put_csv},
            },
            auth=put_auth,
            timeout=60,
        )
        if not r_put.ok:
            return False, {"reason": f"put_database_failed_{r_put.status_code}"}
    except Exception as e:
        return False, {"reason": f"put_database_error: {e}"}

    # PUT 成功後、実際に行数の増減が反映されたか検証（HTTP 200 でも行未反映のサイレント無視を検知）
    if added_cnt > 0 or deleted_cnt > 0:
        expected_after = max(0, len(entries) + added_cnt - deleted_cnt)
        try:
            after_entries = client.get_database_entries(db_conf_id, expected_count=expected_after, timeout_sec=8)
            if isinstance(after_entries, list) and len(after_entries) < expected_after:
                return False, {
                    "reason": f"put_rows_not_reflected(expected={expected_after}, actual={len(after_entries)})"
                }
        except Exception:
            pass

    return True, {"added": added_cnt, "updated": updated_cnt, "deleted": deleted_cnt}


def recreate_database_for_delta(
    client: Any,
    converter: Any,
    db_node: Any,
    old_db_conf_id: str,
    space_key: str,
    parent_id: Optional[str] = None,
    title_prefix: str = "",
    child_link_map: Optional[Dict[str, str]] = None,
    triage_mode: Optional[str] = None,
    extra_ref_page_ids: Optional[List[str]] = None,
    project_space_keys: Optional[List[str]] = None,
    reparent_page_ids: Optional[List[str]] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """
    案Aフォールバック: PUT /api/v2/databases/{id} で行追加等が反映されない場合、
    旧DBを削除して最新全行のCSVでDBを再作成し、列オプション・ビュー・参照ページの埋め込みDBリンクを最新化する。
    """
    from src.importer import (
        MAX_CONFLUENCE_DB_CREATE_CELLS,
        MAX_CONFLUENCE_DB_CREATE_ROWS,
        MAX_CONFLUENCE_DB_CREATE_VIEWS,
        _split_database_csv_for_row_limit,
    )

    old_meta = client.get_database_by_id(old_db_conf_id) if hasattr(client, "get_database_by_id") else None
    eff_parent_id = (
        str((old_meta or {}).get("parentId") or "").strip()
        or str(parent_id or "").strip()
        or None
    )
    eff_title = str((old_meta or {}).get("title") or "").strip() or (
        f"{title_prefix}{db_node.title}" if title_prefix and not str(db_node.title).startswith(title_prefix) else db_node.title
    )

    eff_use_text_title = True
    eff_add_hidden_link_col = False
    norm_triage_mode = (triage_mode or "").strip().lower()
    if norm_triage_mode in ("aggregated", "aggregated_page"):
        eff_use_text_title = True
        eff_add_hidden_link_col = True
    elif norm_triage_mode in ("csv_only", "static_table"):
        eff_use_text_title = True
        eff_add_hidden_link_col = False
    elif norm_triage_mode == "individual":
        eff_use_text_title = False
        eff_add_hidden_link_col = False
    elif hasattr(client, "get_database_fields"):
        try:
            remote_fields = client.get_database_fields(old_db_conf_id)
            if isinstance(remote_fields, list) and remote_fields and isinstance(remote_fields[0], dict):
                field_names = {str(f.get("name") or "").strip() for f in remote_fields}
                eff_add_hidden_link_col = "_詳細" in field_names
                first_type = str(remote_fields[0].get("type") or "").strip().lower()
                eff_use_text_title = (first_type != "confluence-page-link")
        except Exception:
            pass

    # 削除前に旧DBのカスタムビュー一覧を控え、再作成時に引き継ぐ
    old_view_id_to_name: Dict[str, str] = {}
    extra_views: List[Dict[str, Any]] = []
    if hasattr(client, "get_database_views"):
        try:
            old_views = client.get_database_views(old_db_conf_id, retries=1, delay=0.5)
            if isinstance(old_views, list):
                for idx_v, v in enumerate(old_views):
                    if not isinstance(v, dict):
                        continue
                    vid = str(v.get("id") or "").strip()
                    vname = str(v.get("name") or "").strip()
                    vtype = str(v.get("type") or "table").strip().lower()
                    if vid and vname:
                        old_view_id_to_name[vid] = vname
                    # 先頭/デフォルトビュー以外をカスタムビューとして引き継ぐ
                    if idx_v > 0 and vname and "すべてのデータ" not in vname and vname.lower() != "default":
                        layout = vtype if vtype in ("table", "board", "gallery", "card") else "table"
                        if layout == "gallery":
                            layout = "card"
                        extra_views.append({"name": vname, "layout": layout})
        except Exception:
            pass

    max_extra_on_create = max(0, MAX_CONFLUENCE_DB_CREATE_VIEWS - 1)
    post_extra_views = extra_views[:max_extra_on_create]

    space_id = client.get_space_id(space_key)
    if not space_id:
        return False, {"reason": f"space_id_not_found:{space_key}"}

    csv_kwargs: Dict[str, Any] = {
        "use_text_title": eff_use_text_title,
        "add_hidden_link_col": eff_add_hidden_link_col,
    }
    if post_extra_views:
        csv_kwargs["extra_views"] = post_extra_views

    csv_body = converter.generate_database_csv(
        db_node,
        child_link_map or {},
        **csv_kwargs,
    )
    create_csv_body, overflow_plain_csv, total_data_rows = _split_database_csv_for_row_limit(
        csv_body,
        max_rows=MAX_CONFLUENCE_DB_CREATE_ROWS,
        max_cells=MAX_CONFLUENCE_DB_CREATE_CELLS,
    )
    overflow_rows = max(0, len(overflow_plain_csv.splitlines()) - 1) if overflow_plain_csv else 0
    created_rows = max(0, total_data_rows - overflow_rows)

    all_reparent_ids: List[str] = []
    for rpid in (reparent_page_ids or []):
        rpid_s = str(rpid or "").strip()
        if rpid_s and rpid_s not in all_reparent_ids:
            all_reparent_ids.append(rpid_s)
    if hasattr(client, "get_direct_child_pages"):
        try:
            for dpid in client.get_direct_child_pages(old_db_conf_id) or []:
                dpid_s = str(dpid or "").strip()
                if dpid_s and dpid_s not in all_reparent_ids:
                    all_reparent_ids.append(dpid_s)
        except Exception:
            pass

    if all_reparent_ids and eff_parent_id and hasattr(client, "get_page_by_id") and hasattr(client, "update_page"):
        for rpid_s in all_reparent_ids:
            try:
                rp_obj = client.get_page_by_id(rpid_s, expand="space,body.storage,version,title")
                rp_body = (((rp_obj or {}).get("body") or {}).get("storage") or {}).get("value") or ""
                rp_ver = ((rp_obj or {}).get("version") or {}).get("number") or 1
                rp_title = str((rp_obj or {}).get("title") or "")
                rp_space = str(((rp_obj or {}).get("space") or {}).get("key") or space_key).strip() or space_key
                client.update_page(
                    page_id=rpid_s,
                    space_key=rp_space,
                    title=rp_title,
                    body=rp_body,
                    current_version=rp_ver,
                    parent_id=eff_parent_id,
                )
            except Exception as e:
                logger.warning(f"Failed to evacuate page {rpid_s} before deleting old DB {old_db_conf_id}: {e}")

    if not client.delete_database(old_db_conf_id):
        return False, {"reason": f"delete_old_database_failed:{old_db_conf_id}"}

    created = client.create_database(
        space_id=space_id,
        title=eff_title,
        parent_id=eff_parent_id,
        csv_body=create_csv_body,
    )
    new_db_id = str((created or {}).get("id") or "").strip()
    if not new_db_id:
        return False, {"reason": "create_database_returned_empty_id"}

    # 単一選択・複数選択の列オプション設定を反映
    single_props: List[str] = []
    multi_props: List[str] = []
    if hasattr(converter, "get_select_field_configurations") and hasattr(client, "update_database_field_options"):
        try:
            res_cfg = converter.get_select_field_configurations(db_node)
            if isinstance(res_cfg, tuple) and len(res_cfg) == 2:
                single_props, multi_props = res_cfg
            if single_props or multi_props:
                client.update_database_field_options(
                    new_db_id,
                    single_select_fields=single_props,
                    multi_select_fields=multi_props,
                )
        except Exception as e:
            logger.warning(f"Failed to apply select field options on recreated DB {new_db_id}: {e}")

    # 作成後のビュー一覧取得および HTTP 413 時の行数半減リトライ
    new_views_list: List[Dict[str, Any]] = []
    shrunk_on_413 = False
    if hasattr(client, "get_database_views"):
        try:
            new_views_list = client.get_database_views(new_db_id) or []
        except Exception:
            new_views_list = []
        if getattr(client, "last_views_error_status", None) == 413 and created_rows > 1:
            cur_rows = created_rows
            for _attempt in range(3):
                next_rows = max(1, cur_rows // 2)
                if next_rows >= cur_rows:
                    break
                cur_rows = next_rows
                shrunk_csv, shrunk_overflow, _ = _split_database_csv_for_row_limit(
                    csv_body,
                    max_rows=cur_rows,
                    max_cells=MAX_CONFLUENCE_DB_CREATE_CELLS,
                )
                try:
                    client.delete_database(new_db_id)
                except Exception:
                    pass
                created = client.create_database(
                    space_id=space_id,
                    title=eff_title,
                    parent_id=eff_parent_id,
                    csv_body=shrunk_csv,
                )
                new_db_id = str((created or {}).get("id") or "").strip()
                if not new_db_id:
                    return False, {"reason": "create_database_413_retry_returned_empty_id"}
                if (single_props or multi_props) and hasattr(client, "update_database_field_options"):
                    try:
                        client.update_database_field_options(
                            new_db_id,
                            single_select_fields=single_props,
                            multi_select_fields=multi_props,
                        )
                    except Exception:
                        pass
                overflow_plain_csv = shrunk_overflow
                overflow_rows = max(0, len(overflow_plain_csv.splitlines()) - 1) if overflow_plain_csv else 0
                created_rows = cur_rows
                shrunk_on_413 = True
                try:
                    new_views_list = client.get_database_views(new_db_id) or []
                except Exception:
                    new_views_list = []
                if getattr(client, "last_views_error_status", None) != 413:
                    break

    # 上限超過・413縮小で入りきらなかった残余行CSVをローカル保存＋親ページ添付（ベストエフォート）
    overflow_csv_path = ""
    if overflow_plain_csv and overflow_rows > 0:
        safe_name = re.sub(r'[\\/:*?"<>|]+', "_", (eff_title or "database")).strip() or "database"
        csv_filename = f"{safe_name}_delta_remaining_{overflow_rows}rows.csv"
        try:
            os.makedirs("reports", exist_ok=True)
            overflow_csv_path = os.path.join("reports", csv_filename)
            with open(overflow_csv_path, "w", encoding="utf-8-sig", newline="") as f:
                f.write(overflow_plain_csv)
        except Exception as e:
            logger.warning(f"Failed to save overflow CSV {csv_filename}: {e}")
        if eff_parent_id and hasattr(client, "upload_attachment"):
            try:
                att_res = client.upload_attachment(
                    page_id=eff_parent_id,
                    filename=csv_filename,
                    file_bytes=overflow_plain_csv.encode("utf-8-sig"),
                    mime_type="text/csv",
                )
                if att_res and hasattr(client, "get_page_attachments") and hasattr(client, "delete_attachment"):
                    obsolete_pat = re.compile(rf"^{re.escape(safe_name)}_(?:webui_import|delta)_remaining_\d+rows\.csv$")
                    for att in client.get_page_attachments(eff_parent_id) or []:
                        if not isinstance(att, dict):
                            continue
                        att_id = str(att.get("id") or "").strip()
                        att_title = str(att.get("title") or "").strip()
                        if att_id and att_title and att_title != csv_filename and obsolete_pat.match(att_title):
                            try:
                                client.delete_attachment(att_id)
                            except Exception:
                                pass
            except Exception as e:
                logger.warning(f"Failed to attach overflow CSV {csv_filename} to page {eff_parent_id}: {e}")

    new_views_map: Dict[str, str] = {}
    new_views_info: List[Dict[str, Any]] = []
    if isinstance(new_views_list, list):
        for v in new_views_list:
            if isinstance(v, dict) and v.get("id"):
                vname = str(v.get("name") or "").strip()
                vid = str(v.get("id")).strip()
                if vname:
                    new_views_map[vname] = vid
                new_views_info.append({"id": vid, "name": vname, "type": v.get("type", "table")})

    old_to_new_view_id: Dict[str, str] = {}
    for old_vid, vname in old_view_id_to_name.items():
        if vname in new_views_map:
            old_to_new_view_id[old_vid] = new_views_map[vname]

    webui = ((created or {}).get("_links") or {}).get("webui") or f"/spaces/{space_key}/database/{new_db_id}"
    web_base = getattr(client, "web_url", None) or getattr(client, "base_url", "")
    new_url = f"{str(web_base).rstrip('/')}{webui}"

    # 親ページ（ラッパーページ等）およびスペース内の他ページにある旧DB ID・旧savedViewId参照を一括張り替え
    candidate_ref_pages: List[str] = []
    for pid in [eff_parent_id, *(extra_ref_page_ids or [])]:
        pid_s = str(pid or "").strip()
        if pid_s and pid_s not in candidate_ref_pages:
            candidate_ref_pages.append(pid_s)
    if hasattr(client, "search_pages_containing_text"):
        try:
            for found_pid in client.search_pages_containing_text(
                space_key,
                old_db_conf_id,
                space_keys=project_space_keys,
            ) or []:
                found_s = str(found_pid or "").strip()
                if found_s and found_s not in candidate_ref_pages:
                    candidate_ref_pages.append(found_s)
        except Exception:
            pass

    updated_ref_pages: List[str] = []
    if hasattr(client, "get_page_by_id") and hasattr(client, "update_page"):
        for ref_pid in candidate_ref_pages:
            try:
                p_obj = client.get_page_by_id(ref_pid, expand="space,body.storage,version,title")
                p_body = (((p_obj or {}).get("body") or {}).get("storage") or {}).get("value") or ""
                if old_db_conf_id not in p_body:
                    continue
                new_body = p_body.replace(old_db_conf_id, new_db_id)
                for old_vid, new_vid in old_to_new_view_id.items():
                    new_body = new_body.replace(f"savedViewId={old_vid}", f"savedViewId={new_vid}")
                for old_vid in old_view_id_to_name:
                    if old_vid not in old_to_new_view_id:
                        new_body = new_body.replace(f"?savedViewId={old_vid}", "")
                        new_body = new_body.replace(f"&amp;savedViewId={old_vid}", "")
                        new_body = new_body.replace(f"&savedViewId={old_vid}", "")
                cur_v = ((p_obj or {}).get("version") or {}).get("number") or 1
                p_title = str((p_obj or {}).get("title") or "")
                ref_space_key = str(((p_obj or {}).get("space") or {}).get("key") or space_key).strip() or space_key
                client.update_page(
                    page_id=ref_pid,
                    space_key=ref_space_key,
                    title=p_title,
                    body=new_body,
                    current_version=cur_v,
                )
                updated_ref_pages.append(ref_pid)
            except Exception as e:
                logger.warning(f"Failed to update page {ref_pid} embedded DB ref {old_db_conf_id} -> {new_db_id}: {e}")

    if hasattr(client, "get_page_by_id") and hasattr(client, "update_page"):
        for rpid_s in all_reparent_ids:
            try:
                rp_obj = client.get_page_by_id(rpid_s, expand="space,body.storage,version,title")
                rp_body = (((rp_obj or {}).get("body") or {}).get("storage") or {}).get("value") or ""
                rp_ver = ((rp_obj or {}).get("version") or {}).get("number") or 1
                rp_title = str((rp_obj or {}).get("title") or "")
                rp_space = str(((rp_obj or {}).get("space") or {}).get("key") or space_key).strip() or space_key
                rp_new_body = rp_body.replace(old_db_conf_id, new_db_id) if old_db_conf_id in rp_body else rp_body
                client.update_page(
                    page_id=rpid_s,
                    space_key=rp_space,
                    title=rp_title,
                    body=rp_new_body,
                    current_version=rp_ver,
                    parent_id=new_db_id,
                )
            except Exception as e:
                logger.warning(f"Failed to reparent page {rpid_s} under recreated DB {new_db_id}: {e}")

    return True, {
        "old_db_id": old_db_conf_id,
        "new_db_id": new_db_id,
        "new_url": new_url,
        "title": eff_title,
        "rows": created_rows or len(getattr(db_node, "children", None) or []),
        "total_rows": total_data_rows,
        "overflow_rows": overflow_rows,
        "overflow_csv_path": overflow_csv_path,
        "shrunk_on_413": shrunk_on_413,
        "views": new_views_map,
        "views_info": new_views_info,
        "updated_ref_pages": updated_ref_pages,
    }


def upsert_aggregated_detail_page_sections(
    client: Any,
    converter: Any,
    db_node: Any,
    db_web_url: str,
    agg_page_id: str,
    space_key: str,
    updated_rows: List[Any],
    importer: Optional[Any] = None,
    parent_id: Optional[str] = None,
    extra_anchor_by_row_id: Optional[Dict[str, str]] = None,
) -> Tuple[bool, Dict[str, int]]:
    """
    aggregated モードの集約詳細ページに対し、更新・追加されたDB行のセクションのみを差し替え／追記する。
    """
    import html as _html
    from src.converter import make_aggregated_row_anchor_id

    if not updated_rows or not agg_page_id:
        return True, {"replaced": 0, "appended": 0}
    if not hasattr(client, "get_page_by_id") or not hasattr(client, "update_page"):
        return False, {"replaced": 0, "appended": 0}

    if importer is not None and hasattr(importer, "_process_aggregated_attachments"):
        try:
            importer._process_aggregated_attachments(updated_rows, agg_page_id)
        except Exception as e:
            logger.warning(f"Failed uploading attachments for aggregated detail page {agg_page_id}: {e}")

    p_obj = client.get_page_by_id(agg_page_id, expand="space,body.storage,version,title")
    raw_cur_body = (((p_obj or {}).get("body") or {}).get("storage") or {}).get("value")
    cur_body = raw_cur_body if isinstance(raw_cur_body, str) else ""
    cur_ver = ((p_obj or {}).get("version") or {}).get("number") or 1
    p_title = str((p_obj or {}).get("title") or f"{getattr(db_node, 'title', '')} - 詳細ページ一覧")
    ref_space_key = str(((p_obj or {}).get("space") or {}).get("key") or space_key).strip() or space_key

    def _build_section_pattern(target_anchor: str) -> re.Pattern:
        esc = re.escape(target_anchor)
        return re.compile(
            rf"<h2\b[^>]*>\s*<ac:structured-macro\b[^>]*ac:name=[\"']anchor[\"'][^>]*>\s*"
            rf"<ac:parameter\b[^>]*>\s*{esc}\s*</ac:parameter>\s*"
            rf"</ac:structured-macro>.*?(?:<hr\s*/?>|(?=<h2\b[^>]*>\s*<ac:structured-macro\b[^>]*ac:name=[\"']anchor[\"'])|\Z)",
            re.DOTALL | re.IGNORECASE,
        )

    extra_anchors = extra_anchor_by_row_id or {}
    replaced = 0
    appended = 0
    new_body = cur_body
    for row_node in updated_rows:
        r_id = getattr(row_node, "id", None)
        norm_rid = normalize_notion_id(r_id or "") or str(r_id or "")
        r_title = getattr(row_node, "title", None) or "(無題)"
        anchor_id = make_aggregated_row_anchor_id(r_id, r_title)
        entry_id = getattr(row_node, "entry_id", None)

        rendered_full = converter.generate_aggregated_database_details_html(
            db_node,
            db_web_url,
            [(row_node, entry_id)],
        )
        section_html = rendered_full.split("<hr />", 1)[1].lstrip("\n") if "<hr />" in rendered_full else rendered_full

        candidate_anchors: List[str] = [anchor_id]
        for alt_a in (
            extra_anchors.get(norm_rid),
            extra_anchors.get(str(r_id or "")),
            make_aggregated_row_anchor_id(None, r_title),
        ):
            alt_s = str(alt_a or "").strip()
            if alt_s and alt_s not in candidate_anchors:
                candidate_anchors.append(alt_s)

        matched_anchor = None
        for cand_a in candidate_anchors:
            sec_pat = _build_section_pattern(cand_a)
            if sec_pat.search(new_body):
                new_body = sec_pat.sub(lambda _m: section_html, new_body, count=1)
                matched_anchor = cand_a
                break

        if matched_anchor is not None:
            replaced += 1
        else:
            toc_li = (
                f'<li><ac:link ac:anchor="{_html.escape(anchor_id)}">'
                f'<ac:link-body>{_html.escape(r_title)}</ac:link-body></ac:link></li>'
            )
            if "</ul>" in new_body and f'ac:anchor="{_html.escape(anchor_id)}"' not in new_body:
                new_body = new_body.replace("</ul>", f"{toc_li}</ul>", 1)
            new_body = (new_body.rstrip("\n") + "\n" + section_html) if new_body else rendered_full
            appended += 1

    if replaced or appended:
        update_kwargs: Dict[str, Any] = {
            "page_id": agg_page_id,
            "space_key": ref_space_key,
            "title": p_title,
            "body": new_body,
            "current_version": cur_ver,
        }
        if parent_id:
            update_kwargs["parent_id"] = parent_id
        client.update_page(**update_kwargs)
    return True, {"replaced": replaced, "appended": appended}


def _collect_child_page_ids_from_blocks(blocks: List[Dict[str, Any]]) -> List[str]:
    """ブロックツリーから child_page ブロックの ID を順序付きで収集する。"""
    ids: List[str] = []
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "child_page" and b.get("id"):
            cid = str(b["id"]).strip()
            if cid and cid not in ids:
                ids.append(cid)
        if b.get("children_blocks"):
            for sub_id in _collect_child_page_ids_from_blocks(b["children_blocks"]):
                if sub_id not in ids:
                    ids.append(sub_id)
    return ids


def update_existing_page_in_place(
    *,
    importer: Any,
    converter: Any,
    page_node: Any,
    existing_cid: str,
    space_key: str,
    reg_entry: Optional[Dict[str, Any]] = None,
    conf_url: str = "",
) -> Tuple[bool, Dict[str, Any]]:
    """
    レジストリ上の既存 Confluence ページ ID をタイトル検索なしに直接 get_page_by_id -> update_page で更新する。
    既存の Confluence タイトル（IDサフィックス等含む）および親ページ（ancestors[-1]）を維持し、
    別名での新規重複作成（Title (2)）を防止する。
    """
    cid_s = str(existing_cid or "").strip()
    client = getattr(importer, "client", None)
    if not cid_s or client is None or not hasattr(client, "get_page_by_id") or not hasattr(client, "update_page"):
        return False, {}
    remote_p = client.get_page_by_id(cid_s, expand="space,version,title,ancestors")
    if not isinstance(remote_p, dict) or not remote_p.get("id"):
        return False, {}
    cur_ver = int(((remote_p.get("version") or {}).get("number")) or 1)
    cur_space = str(((remote_p.get("space") or {}).get("key")) or space_key).strip() or space_key
    cur_title = str(remote_p.get("title") or (reg_entry or {}).get("title") or getattr(page_node, "title", "") or "")
    ancestors = remote_p.get("ancestors") or []
    cur_parent = (
        str(ancestors[-1].get("id") or "").strip()
        if (isinstance(ancestors, list) and ancestors and isinstance(ancestors[-1], dict))
        else ""
    ) or None

    if hasattr(importer, "_process_attachments"):
        importer._process_attachments(getattr(page_node, "blocks", None) or [], cid_s)
    if getattr(page_node, "cover", None) and hasattr(importer, "_process_cover"):
        try:
            importer._process_cover(page_node, cid_s)
        except Exception as cov_err:
            logger.warning(f"Cover update skipped for page {cid_s}: {cov_err}")

    converter.current_node_id = getattr(page_node, "id", None)
    converter.current_page_title = cur_title
    new_body = converter.blocks_to_storage_format(getattr(page_node, "blocks", None) or [])
    upd_kwargs: Dict[str, Any] = {
        "page_id": cid_s,
        "space_key": cur_space,
        "title": cur_title,
        "body": new_body,
        "current_version": cur_ver,
    }
    if cur_parent:
        upd_kwargs["parent_id"] = cur_parent
    client.update_page(**upd_kwargs)

    web_base = str(getattr(client, "web_url", None) or conf_url or getattr(client, "base_url", "")).rstrip("/")
    page_url = str((reg_entry or {}).get("url") or f"{web_base}/spaces/{cur_space}/pages/{cid_s}")
    minfo: Dict[str, Any] = {
        **(reg_entry if isinstance(reg_entry, dict) else {}),
        "confluence_id": cid_s,
        "title": cur_title,
        "node_type": str((reg_entry or {}).get("node_type") or getattr(page_node, "node_type", None) or "page"),
        "url": page_url,
    }
    return True, minfo


def sync_db_row_bodies_for_delta(
    extractor: Any,
    importer: Any,
    converter: Any,
    db_id: str,
    db_node: Any,
    changed_row_ids: List[str],
    reg_nodes: Dict[str, Any],
    space_key: str,
    db_conf_id: str,
    db_url: str,
    default_parent_id: Optional[str] = None,
    triage_mode: Optional[str] = None,
    known_node_ids: Optional[Set[str]] = None,
    known_node_titles: Optional[Set[str]] = None,
    known_db_ids: Optional[Set[str]] = None,
    known_db_titles: Optional[Set[str]] = None,
    manual_skip_db_ids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """
    --via-api 差分転送で変更・追加された DB 行の本文ブロック（および配下子ページ）を取得し、
    individual 子ページ更新/作成、または aggregated 集約詳細ページの該当セクション差し替え・追記を行う。
    """
    from src.extractor import database_row_has_substantive_body, mark_unresolved_external_references

    unique_rids = list(dict.fromkeys(str(r).strip() for r in (changed_row_ids or []) if str(r or "").strip()))
    if not unique_rids:
        return {"individual_synced": 0, "agg_replaced": 0, "agg_appended": 0, "agg_created": False}

    db_reg = dict(reg_nodes.get(db_id) or {}) if isinstance(reg_nodes.get(db_id), dict) else {}
    norm_mode = (triage_mode or "").strip().lower()
    is_individual_mode = norm_mode == "individual"
    is_aggregated_mode = norm_mode not in ("individual", "skip", "consolidate")

    if is_aggregated_mode and not db_reg.get("aggregated_detail_page_id") and hasattr(importer.client, "get_page_by_title"):
        cand_titles: List[str] = []
        for base_t in (
            str(db_reg.get("aggregated_detail_page_title") or "").strip(),
            f"{getattr(db_node, 'title', '')} - 詳細ページ一覧" if getattr(db_node, "title", "") else "",
            f"{str(db_reg.get('title') or '').removesuffix(' (DB)')} - 詳細ページ一覧" if db_reg.get("title") else "",
        ):
            if base_t and base_t not in cand_titles:
                cand_titles.append(base_t)
        for ct in cand_titles:
            try:
                found_agg = importer.client.get_page_by_title(space_key=space_key, title=ct)
                if isinstance(found_agg, dict) and found_agg.get("id"):
                    f_id = str(found_agg["id"]).strip()
                    f_webui = ((found_agg.get("_links") or {}).get("webui")) or f"/spaces/{space_key}/pages/{f_id}"
                    web_base = getattr(importer.client, "web_url", None) or getattr(importer.client, "base_url", "")
                    db_reg["aggregated_detail_page_id"] = f_id
                    db_reg["aggregated_detail_page_title"] = str(found_agg.get("title") or ct)
                    db_reg["aggregated_detail_page_url"] = f"{str(web_base).rstrip('/')}{f_webui}"
                    reg_nodes[db_id] = db_reg
                    break
            except Exception:
                pass

    individual_synced = 0
    nested_registered = 0
    agg_rows: List[Tuple[str, Any, List[Any]]] = []
    rem_subpages_by_row: List[Tuple[Any, List[Any]]] = []
    _manual_skip_norm: Set[str] = {
        normalize_notion_id(x) or str(x) for x in (manual_skip_db_ids or ()) if str(x or "").strip()
    }

    def _should_skip_nested_db(cand_node: Any, cand_nid: str, cand_reg: Any) -> bool:
        if getattr(cand_node, "node_type", "") != "database":
            return False
        if isinstance(cand_reg, dict) and str(cand_reg.get("confluence_id") or "").strip():
            logger.info(
                f"Skipping already-registered nested DB [{getattr(cand_node, 'title', '')}] "
                f"({cand_nid} -> {cand_reg.get('confluence_id')})"
            )
            return True
        if cand_nid and cand_nid in _manual_skip_norm:
            logger.info(
                f"Skipping manual-triage nested DB [{getattr(cand_node, 'title', '')}] ({cand_nid}) "
                "to avoid implicit native DB creation."
            )
            return True
        return False

    def _prune_nested_dbs(node_obj: Any) -> None:
        cur_ch = getattr(node_obj, "children", None)
        if not cur_ch:
            return
        kept: List[Any] = []
        for sub in cur_ch:
            sub_raw = str(getattr(sub, "id", "") or "")
            sub_nid = normalize_notion_id(sub_raw) or sub_raw
            sub_reg = reg_nodes.get(sub_nid) or reg_nodes.get(sub_raw) or {}
            if _should_skip_nested_db(sub, sub_nid, sub_reg):
                continue
            _prune_nested_dbs(sub)
            kept.append(sub)
        node_obj.children = kept

    def _sync_imported_map_into_reg(before_keys: Set[str]) -> None:
        nonlocal nested_registered
        cur_map = getattr(importer, "migration_map", None)
        if not isinstance(cur_map, dict):
            return
        for m_key, m_info in list(cur_map.items()):
            if m_key in before_keys:
                continue
            if not (isinstance(m_info, dict) and str(m_info.get("confluence_id") or "").strip()):
                continue
            norm_mk = normalize_notion_id(str(m_key)) or str(m_key)
            prev_ent = reg_nodes.get(norm_mk) if isinstance(reg_nodes.get(norm_mk), dict) else {}
            reg_nodes[norm_mk] = {
                **(prev_ent if isinstance(prev_ent, dict) else {}),
                **dict(m_info),
                "space_key": str(m_info.get("space_key") or prev_ent.get("space_key") or space_key),
            }
            nested_registered += 1
    parent_for_child = str(
        db_reg.get("wrapper_page_id")
        or db_reg.get("parent_id")
        or default_parent_id
        or db_conf_id
        or ""
    ).strip() or None
    parent_for_agg = str(
        db_conf_id
        or db_reg.get("wrapper_page_id")
        or db_reg.get("parent_id")
        or default_parent_id
        or ""
    ).strip() or None

    for rid in unique_rids:
        norm_rid = normalize_notion_id(rid) or rid
        row_reg = reg_nodes.get(norm_rid) or reg_nodes.get(rid) or {}
        row_cid = str(row_reg.get("confluence_id") or "").strip() if isinstance(row_reg, dict) else ""
        is_row_in_agg_page = isinstance(row_reg, dict) and bool(row_reg.get("aggregated_anchor") or row_reg.get("aggregated_page_title"))
        if isinstance(row_reg, dict) and row_cid:
            if row_cid == str(db_reg.get("aggregated_detail_page_id") or "").strip():
                is_row_in_agg_page = True
            for pm in (db_reg.get("aggregated_detail_pages") or []):
                if isinstance(pm, dict) and str(pm.get("confluence_id") or "").strip() == row_cid:
                    is_row_in_agg_page = True
                    break
        has_individual_page = (
            isinstance(row_reg, dict)
            and bool(row_cid)
            and not is_row_in_agg_page
            and row_reg.get("node_type") in ("database_row", "page")
        )

        if not (is_individual_mode or has_individual_page or is_aggregated_mode):
            continue

        row_uuid = _hyphen_uuid(rid)
        row_page = extractor.extract_single_page(row_uuid)
        child_page_ids = _collect_child_page_ids_from_blocks(getattr(row_page, "blocks", None) or [])
        if child_page_ids and hasattr(extractor, "extract_tree"):
            extracted_children: List[Any] = []
            for cp_id in child_page_ids:
                try:
                    extracted_children.append(extractor.extract_tree(cp_id, recursive_children=True))
                except Exception as e:
                    logger.warning(f"Failed extracting child page {cp_id} of DB row {rid}: {e}")
            row_page.children = extracted_children

        mark_unresolved_external_references(
            row_page,
            extra_known_node_ids=known_node_ids,
            extra_known_node_titles=known_node_titles,
            extra_known_db_ids=known_db_ids,
            extra_known_db_titles=known_db_titles,
        )
        has_body = database_row_has_substantive_body(row_page)

        if is_individual_mode or has_individual_page:
            if has_body or has_individual_page or getattr(row_page, "children", None):
                updated_in_place = False
                in_place_info: Dict[str, Any] = {}
                if has_individual_page and row_cid:
                    try:
                        updated_in_place, in_place_info = update_existing_page_in_place(
                            importer=importer,
                            converter=converter,
                            page_node=row_page,
                            existing_cid=row_cid,
                            space_key=space_key,
                            reg_entry=(row_reg if isinstance(row_reg, dict) else None),
                        )
                    except Exception as ip_err:
                        logger.warning(f"In-place update failed for DB row {norm_rid} ({row_cid}), falling back: {ip_err}")
                if updated_in_place:
                    individual_synced += 1
                    reg_nodes[norm_rid] = {
                        **(row_reg if isinstance(row_reg, dict) else {}),
                        **in_place_info,
                        "node_type": "database_row",
                    }
                    # 配下子ページがある場合は通常再帰で個別同期（既存子ページは既存ID優先）
                    if getattr(row_page, "children", None):
                        for ch_node in row_page.children:
                            ch_nid = normalize_notion_id(getattr(ch_node, "id", "") or "") or str(getattr(ch_node, "id", "") or "")
                            ch_reg = reg_nodes.get(ch_nid) or reg_nodes.get(getattr(ch_node, "id", "")) or {}
                            ch_cid = str(ch_reg.get("confluence_id") or "").strip() if isinstance(ch_reg, dict) else ""
                            ch_is_agg = isinstance(ch_reg, dict) and bool(ch_reg.get("aggregated_anchor") or ch_reg.get("aggregated_page_title"))
                            ch_is_page = isinstance(ch_reg, dict) and ch_reg.get("node_type") in ("page", "database_row")
                            ch_ok = False
                            if ch_cid and ch_is_page and not ch_is_agg and getattr(ch_node, "node_type", "") != "database":
                                ch_ok, _ = update_existing_page_in_place(
                                    importer=importer,
                                    converter=converter,
                                    page_node=ch_node,
                                    existing_cid=ch_cid,
                                    space_key=space_key,
                                    reg_entry=ch_reg,
                                )
                            if not ch_ok and not _should_skip_nested_db(ch_node, ch_nid, ch_reg):
                                _prune_nested_dbs(ch_node)
                                before_keys = set((getattr(importer, "migration_map", None) or {}).keys())
                                importer._import_node_recursive(
                                    ch_node,
                                    parent_id=row_cid,
                                    overwrite=True,
                                    allow_sub_parallel=False,
                                )
                                _sync_imported_map_into_reg(before_keys)
                else:
                    cid = importer._import_node_recursive(
                        row_page,
                        parent_id=parent_for_child,
                        overwrite=True,
                        allow_sub_parallel=False,
                    )
                    if cid:
                        individual_synced += 1
                        web_base = getattr(importer.client, "web_url", None) or getattr(importer.client, "base_url", "")
                        row_url = f"{str(web_base).rstrip('/')}/spaces/{space_key}/pages/{cid}"
                        if hasattr(importer, "checkpoint") and importer.checkpoint:
                            cinfo = importer.checkpoint.get_node_info(row_page.id)
                            if isinstance(cinfo, dict) and cinfo.get("url"):
                                row_url = str(cinfo["url"])
                        reg_nodes[norm_rid] = {
                            **(row_reg if isinstance(row_reg, dict) else {}),
                            "confluence_id": str(cid),
                            "title": row_page.title,
                            "node_type": "database_row",
                            "url": row_url,
                        }
        elif is_aggregated_mode:
            agg_subs: List[Any] = []
            rem_subs: List[Any] = []
            if getattr(row_page, "children", None) and hasattr(importer, "_prepare_row_subpage_aggregation"):
                agg_subs, rem_subs = importer._prepare_row_subpage_aggregation(row_page)
            if has_body or agg_subs:
                agg_rows.append((norm_rid, row_page, agg_subs))
            if rem_subs:
                rem_subpages_by_row.append((row_page, rem_subs))

    agg_replaced = 0
    agg_appended = 0
    agg_created = False
    subpages_created = 0
    subpages_updated = 0
    default_agg_page_id = str(db_reg.get("aggregated_detail_page_id") or "").strip()
    default_agg_page_url = str(db_reg.get("aggregated_detail_page_url") or "").strip()
    default_agg_page_title = str(db_reg.get("aggregated_detail_page_title") or "").strip()
    web_base = str(getattr(importer.client, "web_url", None) or getattr(importer.client, "base_url", "") or "").rstrip("/")

    # 分割詳細ページごとの行ID対応表を構築（2ページ目以降のセクションを正しく差し替えるため）
    row_to_split_agg: Dict[str, Tuple[str, str, str]] = {}
    for pm in (db_reg.get("aggregated_detail_pages") or []):
        if isinstance(pm, dict) and pm.get("confluence_id"):
            pm_cid = str(pm["confluence_id"]).strip()
            pm_url = str(pm.get("url") or "").strip()
            pm_title = str(pm.get("title") or default_agg_page_title).strip()
            for r_id_item in (pm.get("row_ids") or []):
                row_to_split_agg[normalize_notion_id(r_id_item) or str(r_id_item)] = (pm_cid, pm_url, pm_title)

    def _resolve_row_agg_page(rnid: str) -> Tuple[str, str, str]:
        r_reg = reg_nodes.get(rnid) or {}
        if isinstance(r_reg, dict):
            rcid = str(r_reg.get("confluence_id") or "").strip()
            rurl = str(r_reg.get("url") or "").split("#", 1)[0].strip()
            rtitle = str(r_reg.get("aggregated_page_title") or default_agg_page_title).strip()
            if rcid and rcid != str(db_conf_id):
                if not rurl and web_base:
                    rurl = f"{web_base}/spaces/{space_key}/pages/{rcid}"
                return rcid, rurl, rtitle
        if rnid in row_to_split_agg:
            return row_to_split_agg[rnid]
        if default_agg_page_id:
            url_v = default_agg_page_url or (f"{web_base}/spaces/{space_key}/pages/{default_agg_page_id}" if web_base else "")
            return default_agg_page_id, url_v, default_agg_page_title
        return "", "", ""

    from src.converter import make_aggregated_row_anchor_id

    rows_by_agg_page: Dict[str, List[Any]] = {}
    new_agg_pending: List[Tuple[str, Any, List[Any]]] = []
    extra_anchor_by_row_id: Dict[str, str] = {}
    target_agg_page_id = default_agg_page_id

    if agg_rows:
        for rnid, row_page, agg_subs in agg_rows:
            prev_r_reg = reg_nodes.get(rnid) if isinstance(reg_nodes.get(rnid), dict) else {}
            if isinstance(prev_r_reg, dict) and prev_r_reg.get("aggregated_anchor"):
                extra_anchor_by_row_id[rnid] = str(prev_r_reg["aggregated_anchor"]).strip()

            t_agg_id, t_agg_url, t_agg_title = _resolve_row_agg_page(rnid)
            if not t_agg_id:
                new_agg_pending.append((rnid, row_page, agg_subs))
                continue

            target_agg_page_id = target_agg_page_id or t_agg_id
            anchor_id = make_aggregated_row_anchor_id(row_page.id, row_page.title)
            row_anchor_url = f"{t_agg_url}#{anchor_id}" if (t_agg_url and anchor_id) else t_agg_url

            # レコード配下の集約子ページ（{row_id}__subpages）を作成・更新
            if agg_subs:
                sub_agg_key = f"{rnid}__subpages"
                sub_agg_raw_key = f"{row_page.id}__subpages"
                sub_ext = reg_nodes.get(sub_agg_key) or reg_nodes.get(sub_agg_raw_key)
                sub_agg_id = str((sub_ext or {}).get("confluence_id") or "").strip()
                sub_agg_title = str((sub_ext or {}).get("title") or f"{row_page.title} - 子ページ集約").strip()
                sub_agg_url = str((sub_ext or {}).get("url") or "").strip()

                if not sub_agg_id and hasattr(importer.client, "create_page"):
                    created_sub = importer.client.create_page(
                        space_key=space_key,
                        title=sub_agg_title,
                        body="<p>子ページ集約ページを生成中...</p>",
                        parent_id=t_agg_id,
                    )
                    sub_agg_id = str((created_sub or {}).get("id") or "").strip()
                    if sub_agg_id:
                        if hasattr(importer.client, "mark_page_attachments_empty"):
                            importer.client.mark_page_attachments_empty(sub_agg_id)
                        s_webui = ((created_sub or {}).get("_links") or {}).get("webui") or f"/spaces/{space_key}/pages/{sub_agg_id}"
                        sub_agg_url = f"{web_base}{s_webui}" if web_base else s_webui
                        subpages_created += 1
                elif sub_agg_id:
                    if not sub_agg_url and web_base:
                        sub_agg_url = f"{web_base}/spaces/{space_key}/pages/{sub_agg_id}"
                    subpages_updated += 1

                if sub_agg_id:
                    if hasattr(importer, "_upload_aggregated_subpages_attachments"):
                        try:
                            importer._upload_aggregated_subpages_attachments(
                                row_page, sub_agg_id, uploaded_filenames=set(), row_idx=1, page_title=sub_agg_title
                            )
                        except Exception as e:
                            logger.warning(f"Failed uploading attachments for row subpage agg {sub_agg_id}: {e}")
                    if hasattr(converter, "generate_row_subpage_aggregation_html"):
                        sub_body = converter.generate_row_subpage_aggregation_html(
                            row_page,
                            parent_title=t_agg_title or row_page.title,
                            parent_url=row_anchor_url,
                            parent_anchor=anchor_id,
                        )
                        if sub_body.strip() and hasattr(importer.client, "get_page_by_id") and hasattr(importer.client, "update_page"):
                            latest_s = importer.client.get_page_by_id(sub_agg_id, expand="space,version,title")
                            cur_sv = ((latest_s or {}).get("version") or {}).get("number") or 1
                            s_space = str(((latest_s or {}).get("space") or {}).get("key") or space_key).strip() or space_key
                            s_title = str((latest_s or {}).get("title") or sub_agg_title)
                            importer.client.update_page(
                                page_id=sub_agg_id,
                                space_key=s_space,
                                title=s_title,
                                body=sub_body,
                                current_version=cur_sv,
                                parent_id=t_agg_id,
                            )
                    setattr(row_page, "_subpages_agg_page_id", sub_agg_id)
                    setattr(row_page, "_subpages_agg_page_title", sub_agg_title)
                    setattr(row_page, "_subpages_agg_page_url", sub_agg_url)
                    reg_nodes[sub_agg_key] = {
                        "confluence_id": sub_agg_id,
                        "title": sub_agg_title,
                        "node_type": "page",
                        "space_key": space_key,
                        "url": sub_agg_url,
                    }
                    if hasattr(importer, "_register_aggregated_subpages_in_map"):
                        importer._register_aggregated_subpages_in_map(row_page, sub_agg_id, sub_agg_url, sub_agg_title)
                    if hasattr(importer, "_iter_aggregated_subpage_descendants"):
                        for sp in importer._iter_aggregated_subpage_descendants(agg_subs):
                            sp_nid = normalize_notion_id(getattr(sp, "id", "") or "") or str(getattr(sp, "id", "") or "")
                            sp_anchor = make_aggregated_row_anchor_id(sp.id, sp.title)
                            reg_nodes[sp_nid] = {
                                "confluence_id": sub_agg_id,
                                "title": sp.title,
                                "node_type": getattr(sp, "node_type", "page"),
                                "space_key": space_key,
                                "url": f"{sub_agg_url}#{sp_anchor}" if sp_anchor else sub_agg_url,
                                "aggregated_page_title": sub_agg_title,
                                "aggregated_anchor": sp_anchor,
                            }

            rows_by_agg_page.setdefault(t_agg_id, []).append(row_page)
            reg_nodes[rnid] = {
                **(prev_r_reg if isinstance(prev_r_reg, dict) else {}),
                "confluence_id": t_agg_id,
                "title": row_page.title,
                "node_type": "database_row",
                "space_key": space_key,
                "url": row_anchor_url,
                "aggregated_page_title": t_agg_title,
                "aggregated_anchor": anchor_id,
            }

        for t_agg_id, page_rows in rows_by_agg_page.items():
            _, st = upsert_aggregated_detail_page_sections(
                client=importer.client,
                converter=converter,
                db_node=db_node,
                db_web_url=db_url,
                agg_page_id=t_agg_id,
                space_key=space_key,
                updated_rows=page_rows,
                importer=importer,
                parent_id=db_conf_id or None,
                extra_anchor_by_row_id=extra_anchor_by_row_id,
            )
            agg_replaced += st["replaced"]
            agg_appended += st["appended"]

        if new_agg_pending and hasattr(importer.client, "create_page"):
            new_row_objs = [x[1] for x in new_agg_pending]
            agg_title = f"{getattr(db_node, 'title', '')} - 詳細ページ一覧"
            row_entries = [(r, getattr(r, "entry_id", None)) for r in new_row_objs]
            agg_html = converter.generate_aggregated_database_details_html(db_node, db_url, row_entries)
            created_agg = importer.client.create_page(
                space_key=space_key,
                title=agg_title,
                body=agg_html,
                parent_id=parent_for_agg,
            )
            new_agg_id = str((created_agg or {}).get("id") or "").strip()
            if new_agg_id:
                target_agg_page_id = target_agg_page_id or new_agg_id
                if hasattr(importer, "_process_aggregated_attachments"):
                    try:
                        importer._process_aggregated_attachments(new_row_objs, new_agg_id)
                    except Exception:
                        pass
                webui = ((created_agg or {}).get("_links") or {}).get("webui") or f"/spaces/{space_key}/pages/{new_agg_id}"
                new_agg_url = f"{web_base}{webui}" if web_base else webui
                db_reg["aggregated_detail_page_id"] = new_agg_id
                db_reg["aggregated_detail_page_title"] = agg_title
                db_reg["aggregated_detail_page_url"] = new_agg_url
                reg_nodes[db_id] = db_reg
                reg_nodes[f"{db_id}__details"] = {
                    "confluence_id": new_agg_id,
                    "title": agg_title,
                    "node_type": "page",
                    "space_key": space_key,
                    "url": new_agg_url,
                }
                for rnid, row_page, _agg_subs in new_agg_pending:
                    prev_r_reg = reg_nodes.get(rnid) if isinstance(reg_nodes.get(rnid), dict) else {}
                    anchor_id = make_aggregated_row_anchor_id(row_page.id, row_page.title)
                    row_anchor_url = f"{new_agg_url}#{anchor_id}" if (new_agg_url and anchor_id) else new_agg_url
                    reg_nodes[rnid] = {
                        **(prev_r_reg if isinstance(prev_r_reg, dict) else {}),
                        "confluence_id": new_agg_id,
                        "title": row_page.title,
                        "node_type": "database_row",
                        "space_key": space_key,
                        "url": row_anchor_url,
                        "aggregated_page_title": agg_title,
                        "aggregated_anchor": anchor_id,
                    }
                agg_created = True
                agg_appended += len(new_row_objs)

    if rem_subpages_by_row:
        rem_parent = target_agg_page_id or parent_for_agg
        for _r_node, rem_list in rem_subpages_by_row:
            for rem_sub in rem_list:
                try:
                    rem_raw_id = str(getattr(rem_sub, "id", "") or "")
                    rem_nid = normalize_notion_id(rem_raw_id) or rem_raw_id
                    rem_reg = reg_nodes.get(rem_nid) or reg_nodes.get(rem_raw_id) or {}
                    rem_cid = str(rem_reg.get("confluence_id") or "").strip() if isinstance(rem_reg, dict) else ""
                    rem_is_agg = isinstance(rem_reg, dict) and bool(rem_reg.get("aggregated_anchor") or rem_reg.get("aggregated_page_title"))
                    rem_is_page = isinstance(rem_reg, dict) and rem_reg.get("node_type") in ("page", "database_row")
                    rem_ok = False
                    if rem_cid and rem_is_page and not rem_is_agg and getattr(rem_sub, "node_type", "") != "database":
                        rem_ok, rem_info = update_existing_page_in_place(
                            importer=importer,
                            converter=converter,
                            page_node=rem_sub,
                            existing_cid=rem_cid,
                            space_key=space_key,
                            reg_entry=rem_reg,
                        )
                        if rem_ok:
                            reg_nodes[rem_nid] = {**rem_reg, **rem_info}
                    if not rem_ok and not _should_skip_nested_db(rem_sub, rem_nid, rem_reg):
                        _prune_nested_dbs(rem_sub)
                        before_keys = set((getattr(importer, "migration_map", None) or {}).keys())
                        importer._import_node_recursive(rem_sub, parent_id=rem_parent, overwrite=True, allow_sub_parallel=False)
                        _sync_imported_map_into_reg(before_keys)
                except Exception as e:
                    logger.warning(f"Failed importing non-aggregated row child [{getattr(rem_sub, 'title', '')}]: {e}")

    return {
        "individual_synced": individual_synced,
        "agg_replaced": agg_replaced,
        "agg_appended": agg_appended,
        "agg_created": agg_created,
        "subpages_created": subpages_created,
        "subpages_updated": subpages_updated,
        "nested_registered": nested_registered,
    }


def _db_has_changed_row_descendant(db_node: Any, changed_ids: Set[str]) -> bool:
    """DB配下のレコード子孫ページ（子ページ集約対象含む）に追加・更新があるか判定する。"""
    if not db_node or not changed_ids:
        return False

    def _walk_desc(n: Any) -> bool:
        for ch in (getattr(n, "children", None) or []):
            cnid = normalize_notion_id(getattr(ch, "id", "") or "")
            if cnid and cnid in changed_ids:
                return True
            if _walk_desc(ch):
                return True
        return False

    for row_c in (getattr(db_node, "children", None) or []):
        if getattr(row_c, "node_type", "") != "database_row":
            continue
        if _walk_desc(row_c):
            return True
    return False


def _collect_row_ids_with_changed_descendants(db_node: Any, changed_ids: Set[str]) -> Set[str]:
    """配下の子孫ページ（集約対象含む）に追加・更新があるレコードの正規化Notion ID集合を返す。"""
    result: Set[str] = set()
    if not db_node or not changed_ids:
        return result

    def _has_changed(n: Any) -> bool:
        for ch in (getattr(n, "children", None) or []):
            cnid = normalize_notion_id(getattr(ch, "id", "") or "")
            if cnid and cnid in changed_ids:
                return True
            if _has_changed(ch):
                return True
        return False

    for row_c in (getattr(db_node, "children", None) or []):
        if getattr(row_c, "node_type", "") != "database_row":
            continue
        if _has_changed(row_c):
            rnid = normalize_notion_id(getattr(row_c, "id", "") or "")
            if rnid:
                result.add(rnid)
    return result


def _strip_delta_db_csv_notice_panels(body: str, db_titles: List[str]) -> str:
    """ページ本文から指定DBの差分レコードCSV案内infoマクロを除去する。"""
    if not body or not db_titles:
        return body
    import html as _html

    title_variants: Set[str] = set()
    safe_names: Set[str] = set()
    for raw_t in db_titles:
        t = str(raw_t or "").strip()
        if not t:
            continue
        title_variants.add(t)
        title_variants.add(_html.escape(t))
        sn = re.sub(r'[\\/:*?"<>|]+', "_", t).strip()
        if sn:
            safe_names.add(sn)
            safe_names.add(_html.escape(sn))

    fname_pats = [
        re.compile(rf'ri:filename="{re.escape(sn)}_delta_rows_\d+rows\.csv"')
        for sn in safe_names
    ]

    def _is_target(macro_xml: str) -> bool:
        if "差分レコードCSV" not in macro_xml and "_delta_rows_" not in macro_xml:
            return False
        for tv in title_variants:
            if f"データベース「{tv}」の差分レコードCSV" in macro_xml:
                return True
        for pat in fname_pats:
            if pat.search(macro_xml):
                return True
        return False

    macro_pat = re.compile(
        r'<ac:structured-macro\b[^>]*ac:name="info"[^>]*>.*?</ac:structured-macro>',
        re.DOTALL,
    )
    return macro_pat.sub(lambda m: "" if _is_target(m.group(0)) else m.group(0), body)


def update_static_table_page_body(
    *,
    client: Any,
    converter: Any,
    db_node: Any,
    db_page_id: str,
    reg_nodes: Dict[str, Any],
    space_key: str,
) -> Tuple[bool, Dict[str, Any]]:
    """static_table 方式で移行済みのDBページ本体（固定HTMLテーブル＋詳細ページ一覧リンク）を最新内容へ自動更新する。"""
    import html as _html

    db_id = normalize_notion_id(getattr(db_node, "id", "") or "") or str(getattr(db_node, "id", "") or "")
    db_reg = reg_nodes.get(db_id) if isinstance(reg_nodes.get(db_id), dict) else {}

    child_link_map: Dict[str, str] = {}
    for row_c in (getattr(db_node, "children", None) or []):
        if getattr(row_c, "node_type", "") != "database_row" or is_empty_database_row(row_c):
            continue
        r_raw = str(getattr(row_c, "id", "") or "")
        rnid = normalize_notion_id(r_raw) or r_raw
        r_reg = reg_nodes.get(rnid) or reg_nodes.get(r_raw) or {}
        if isinstance(r_reg, dict) and r_reg.get("url"):
            r_url = str(r_reg["url"]).strip()
            if r_raw:
                child_link_map[r_raw] = r_url
            if rnid:
                child_link_map[rnid] = r_url

    body_parts: List[str] = []
    props = getattr(db_node, "properties", None)
    desc_txt = str(props.get("_db_description") or "").strip() if isinstance(props, dict) else ""
    if desc_txt:
        body_parts.append(f"<p>{_html.escape(desc_txt).replace(chr(10), '<br/>')}</p>")

    table_html = converter.generate_database_static_table_html(db_node, child_link_map)
    body_parts.append(table_html)

    agg_pages_meta: List[Dict[str, str]] = []
    for pm in (db_reg.get("aggregated_detail_pages") or []):
        if isinstance(pm, dict) and pm.get("url"):
            agg_pages_meta.append({
                "title": str(pm.get("title") or f"{getattr(db_node, 'title', 'DB')} - 詳細ページ一覧"),
                "url": str(pm["url"]),
            })
    if not agg_pages_meta and db_reg.get("aggregated_detail_page_url"):
        agg_pages_meta.append({
            "title": str(db_reg.get("aggregated_detail_page_title") or f"{getattr(db_node, 'title', 'DB')} - 詳細ページ一覧"),
            "url": str(db_reg["aggregated_detail_page_url"]),
        })
    if agg_pages_meta:
        links_li = "".join(
            f'<li><a href="{_html.escape(pm["url"])}">{_html.escape(pm["title"])}</a></li>'
            for pm in agg_pages_meta
        )
        body_parts.append(f"<p><strong>レコード詳細ページ一覧</strong></p><ul>{links_li}</ul>")

    latest = client.get_page_by_id(db_page_id, expand="version,space,title")
    if not isinstance(latest, dict):
        return False, {"reason": f"static_table_page_not_found:{db_page_id}"}

    cur_ver = int((latest.get("version") or {}).get("number") or 1)
    cur_space = str(((latest.get("space") or {}).get("key")) or space_key).strip() or space_key
    cur_title = str(latest.get("title") or db_reg.get("title") or getattr(db_node, "title", ""))
    client.update_page(
        page_id=str(db_page_id),
        space_key=cur_space,
        title=cur_title,
        body="".join(body_parts),
        current_version=cur_ver,
    )
    row_count = sum(
        1 for c in (getattr(db_node, "children", None) or [])
        if getattr(c, "node_type", "") == "database_row" and not is_empty_database_row(c)
    )
    return True, {"rows": row_count, "links": len(child_link_map) // 2 if child_link_map else 0, "agg_pages": len(agg_pages_meta)}


def apply_zip_db_delta_without_recreate(
    client: Any,
    importer: Any,
    converter: Any,
    db_node: Any,
    db_conf_id: str,
    db_url: str,
    row_delta: Optional[DatabaseRowDelta],
    plan: Optional[DeltaPlan],
    reg_nodes: Dict[str, Any],
    space_key: str,
    target_notice_page_id: Optional[str] = None,
    triage_mode: Optional[str] = None,
    prev_snapshot_rows: Optional[Dict[str, Dict[str, Any]]] = None,
    reports_dir: str = "reports",
    redo_hint_cmd: str = "",
) -> Dict[str, Any]:
    """
    ZIP差分転送の既定動作: 既存DB本体は作り直さずに維持し、
    1) 追加・変更レコードの差分CSV（手動WebUIインポート用）を親/ラッパーページへ添付＋案内更新
    2) aggregatedモードでは変更レコードの集約詳細セクションおよび {row_id}__subpages 集約子ページを差分更新
    を行う。
    """
    import copy
    import html as _html
    from src.converter import make_aggregated_row_anchor_id
    from src.extractor import database_row_has_substantive_body
    from src.importer import _extract_plain_csv_from_structured_db_csv

    stats: Dict[str, Any] = {
        "csv_path": "",
        "csv_rows": 0,
        "csv_uploaded": False,
        "notice_updated": False,
        "agg_replaced": 0,
        "agg_appended": 0,
        "agg_created": False,
        "subpages_updated": 0,
        "subpages_created": 0,
        "schema_changed": bool(row_delta and row_delta.schema_changed),
    }

    db_id = normalize_notion_id(getattr(db_node, "id", "") or "") or str(getattr(db_node, "id", "") or "")
    db_reg = dict(reg_nodes.get(db_id) or {}) if isinstance(reg_nodes.get(db_id), dict) else {}
    db_title = str(db_reg.get("title") or getattr(db_node, "title", "") or "database").strip()
    base_db_title = db_title.removesuffix(" (DB)").strip() or db_title
    notice_titles = list(dict.fromkeys(t for t in (db_title, base_db_title, getattr(db_node, "title", "")) if t))

    norm_mode = (triage_mode or "").strip().lower()
    is_individual_mode = norm_mode == "individual"
    is_skip_mode = norm_mode in ("skip", "consolidate")
    is_page_backed_mode = norm_mode in ("csv_only", "static_table") or (
        db_reg.get("node_type") == "page" and not norm_mode
    )
    is_aggregated_mode = not is_individual_mode and not is_skip_mode
    stats["skipped_native_csv_for_page_db"] = False

    added_rids = [normalize_notion_id(r) or r for r in ((row_delta.added_row_ids if row_delta else None) or [])]
    mod_rids = [normalize_notion_id(r) or r for r in ((row_delta.modified_row_ids if row_delta else None) or [])]
    del_rids = [normalize_notion_id(r) or r for r in ((row_delta.deleted_row_ids if row_delta else None) or [])]
    csv_target_rid_set = set(added_rids) | set(mod_rids)

    changed_node_ids: Set[str] = set()
    if plan is not None:
        changed_node_ids.update(normalize_notion_id(x) or x for x in (plan.added_ids or ()))
        changed_node_ids.update(normalize_notion_id(x) or x for x in (plan.modified_ids or ()))
    desc_changed_rids = _collect_row_ids_with_changed_descendants(db_node, changed_node_ids)
    body_target_rid_set = set(csv_target_rid_set) | desc_changed_rids

    rows_by_norm: Dict[str, Any] = {}
    ordered_rows: List[Any] = []
    for row_c in (getattr(db_node, "children", None) or []):
        if getattr(row_c, "node_type", "") != "database_row" or is_empty_database_row(row_c):
            continue
        rnid = normalize_notion_id(getattr(row_c, "id", "") or "") or str(getattr(row_c, "id", "") or "")
        rows_by_norm[rnid] = row_c
        ordered_rows.append((rnid, row_c))

    # 既存詳細ページ情報をレジストリ（なければタイトル検索）から解決
    default_agg_page_id = str(db_reg.get("aggregated_detail_page_id") or "").strip()
    default_agg_page_url = str(db_reg.get("aggregated_detail_page_url") or "").strip()
    default_agg_page_title = str(db_reg.get("aggregated_detail_page_title") or "").strip()
    if is_aggregated_mode and not default_agg_page_id and hasattr(client, "get_page_by_title"):
        for ct in dict.fromkeys(
            t for t in (
                default_agg_page_title,
                f"{base_db_title} - 詳細ページ一覧" if base_db_title else "",
                f"{db_title} - 詳細ページ一覧" if db_title else "",
            ) if t
        ):
            try:
                found_agg = client.get_page_by_title(space_key=space_key, title=ct)
                if isinstance(found_agg, dict) and found_agg.get("id"):
                    default_agg_page_id = str(found_agg["id"]).strip()
                    f_webui = ((found_agg.get("_links") or {}).get("webui")) or f"/spaces/{space_key}/pages/{default_agg_page_id}"
                    web_base = getattr(client, "web_url", None) or getattr(client, "base_url", "")
                    default_agg_page_url = f"{str(web_base).rstrip('/')}{f_webui}"
                    default_agg_page_title = str(found_agg.get("title") or ct)
                    db_reg["aggregated_detail_page_id"] = default_agg_page_id
                    db_reg["aggregated_detail_page_title"] = default_agg_page_title
                    db_reg["aggregated_detail_page_url"] = default_agg_page_url
                    reg_nodes[db_id] = db_reg
                    break
            except Exception:
                pass

    # 分割詳細ページごとの行ID対応表
    row_to_split_agg: Dict[str, Tuple[str, str, str]] = {}
    for pm in (db_reg.get("aggregated_detail_pages") or []):
        if isinstance(pm, dict) and pm.get("confluence_id"):
            pm_cid = str(pm["confluence_id"]).strip()
            pm_url = str(pm.get("url") or "").strip()
            pm_title = str(pm.get("title") or default_agg_page_title).strip()
            for r_id in (pm.get("row_ids") or []):
                row_to_split_agg[normalize_notion_id(r_id) or str(r_id)] = (pm_cid, pm_url, pm_title)

    web_base = str(getattr(client, "web_url", None) or getattr(client, "base_url", "") or "").rstrip("/")

    def _resolve_row_agg_target(rnid: str) -> Tuple[str, str, str]:
        row_reg = reg_nodes.get(rnid) or {}
        if isinstance(row_reg, dict):
            rcid = str(row_reg.get("confluence_id") or "").strip()
            rurl = str(row_reg.get("url") or "").split("#", 1)[0].strip()
            rtitle = str(row_reg.get("aggregated_page_title") or default_agg_page_title).strip()
            if rcid and rcid != str(db_conf_id):
                if not rurl and web_base:
                    rurl = f"{web_base}/spaces/{space_key}/pages/{rcid}"
                return rcid, rurl, rtitle
        if rnid in row_to_split_agg:
            return row_to_split_agg[rnid]
        if default_agg_page_id:
            url_v = default_agg_page_url or (f"{web_base}/spaces/{space_key}/pages/{default_agg_page_id}" if web_base else "")
            return default_agg_page_id, url_v, default_agg_page_title
        return "", "", ""

    # 1. レコード詳細ページ（aggregated）および子ページ集約（{row_id}__subpages）の差分更新
    #    ※ 先に詳細ページURL・アンカーを確定させ、後続の差分CSVの _詳細 列へ正しいURLを入れる
    extra_anchor_by_row_id: Dict[str, str] = {}
    if is_aggregated_mode and body_target_rid_set:
        rows_by_agg_page: Dict[str, List[Tuple[str, Any, str, str]]] = {}
        parent_for_new_agg = str(db_conf_id or target_notice_page_id or "").strip() or None

        for rnid, row_c in ordered_rows:
            if rnid not in body_target_rid_set:
                continue
            agg_subs: List[Any] = []
            if getattr(row_c, "children", None) and importer is not None and hasattr(importer, "_prepare_row_subpage_aggregation"):
                agg_subs, _rem_subs = importer._prepare_row_subpage_aggregation(row_c)
            has_body = database_row_has_substantive_body(row_c)
            if not has_body and not agg_subs:
                continue

            t_agg_id, t_agg_url, t_agg_title = _resolve_row_agg_target(rnid)
            if not t_agg_id and hasattr(client, "create_page"):
                new_agg_title = f"{base_db_title} - 詳細ページ一覧"
                created_agg = client.create_page(
                    space_key=space_key,
                    title=new_agg_title,
                    body="<p>詳細ページを生成中...</p>",
                    parent_id=parent_for_new_agg,
                )
                new_cid = str((created_agg or {}).get("id") or "").strip()
                if new_cid:
                    if hasattr(client, "mark_page_attachments_empty"):
                        client.mark_page_attachments_empty(new_cid)
                    t_agg_id = new_cid
                    t_agg_title = new_agg_title
                    webui = ((created_agg or {}).get("_links") or {}).get("webui") or f"/spaces/{space_key}/pages/{new_cid}"
                    t_agg_url = f"{web_base}{webui}" if web_base else webui
                    default_agg_page_id = t_agg_id
                    default_agg_page_url = t_agg_url
                    default_agg_page_title = t_agg_title
                    db_reg["aggregated_detail_page_id"] = t_agg_id
                    db_reg["aggregated_detail_page_title"] = t_agg_title
                    db_reg["aggregated_detail_page_url"] = t_agg_url
                    reg_nodes[db_id] = db_reg
                    reg_nodes[f"{db_id}__details"] = {
                        "confluence_id": t_agg_id,
                        "title": t_agg_title,
                        "node_type": "page",
                        "space_key": space_key,
                        "url": t_agg_url,
                    }
                    stats["agg_created"] = True

            if not t_agg_id:
                continue

            anchor_id = make_aggregated_row_anchor_id(row_c.id, row_c.title)
            row_anchor_url = f"{t_agg_url}#{anchor_id}" if (t_agg_url and anchor_id) else t_agg_url

            # レコード配下の集約子ページ（{row_id}__subpages）を作成・更新
            if agg_subs:
                sub_agg_key = f"{rnid}__subpages"
                sub_agg_raw_key = f"{row_c.id}__subpages"
                sub_ext = reg_nodes.get(sub_agg_key) or reg_nodes.get(sub_agg_raw_key)
                sub_agg_id = str((sub_ext or {}).get("confluence_id") or "").strip()
                sub_agg_title = str((sub_ext or {}).get("title") or f"{row_c.title} - 子ページ集約").strip()
                sub_agg_url = str((sub_ext or {}).get("url") or "").strip()

                if not sub_agg_id and hasattr(client, "create_page"):
                    created_sub = client.create_page(
                        space_key=space_key,
                        title=sub_agg_title,
                        body="<p>子ページ集約ページを生成中...</p>",
                        parent_id=t_agg_id,
                    )
                    sub_agg_id = str((created_sub or {}).get("id") or "").strip()
                    if sub_agg_id:
                        if hasattr(client, "mark_page_attachments_empty"):
                            client.mark_page_attachments_empty(sub_agg_id)
                        s_webui = ((created_sub or {}).get("_links") or {}).get("webui") or f"/spaces/{space_key}/pages/{sub_agg_id}"
                        sub_agg_url = f"{web_base}{s_webui}" if web_base else s_webui
                        stats["subpages_created"] += 1
                elif sub_agg_id:
                    if not sub_agg_url and web_base:
                        sub_agg_url = f"{web_base}/spaces/{space_key}/pages/{sub_agg_id}"
                    stats["subpages_updated"] += 1

                if sub_agg_id:
                    if importer is not None and hasattr(importer, "_upload_aggregated_subpages_attachments"):
                        try:
                            importer._upload_aggregated_subpages_attachments(
                                row_c, sub_agg_id, uploaded_filenames=set(), row_idx=1, page_title=sub_agg_title
                            )
                        except Exception as e:
                            logger.warning(f"Failed uploading attachments for row subpage agg {sub_agg_id}: {e}")
                    sub_body = converter.generate_row_subpage_aggregation_html(
                        row_c,
                        parent_title=t_agg_title or row_c.title,
                        parent_url=row_anchor_url,
                        parent_anchor=anchor_id,
                    )
                    if sub_body.strip() and hasattr(client, "get_page_by_id") and hasattr(client, "update_page"):
                        latest_s = client.get_page_by_id(sub_agg_id, expand="space,version,title")
                        cur_sv = ((latest_s or {}).get("version") or {}).get("number") or 1
                        s_space = str(((latest_s or {}).get("space") or {}).get("key") or space_key).strip() or space_key
                        s_title = str((latest_s or {}).get("title") or sub_agg_title)
                        client.update_page(
                            page_id=sub_agg_id,
                            space_key=s_space,
                            title=s_title,
                            body=sub_body,
                            current_version=cur_sv,
                            parent_id=t_agg_id,
                        )
                    setattr(row_c, "_subpages_agg_page_id", sub_agg_id)
                    setattr(row_c, "_subpages_agg_page_title", sub_agg_title)
                    setattr(row_c, "_subpages_agg_page_url", sub_agg_url)
                    reg_nodes[sub_agg_key] = {
                        "confluence_id": sub_agg_id,
                        "title": sub_agg_title,
                        "node_type": "page",
                        "space_key": space_key,
                        "url": sub_agg_url,
                    }
                    if importer is not None and hasattr(importer, "_register_aggregated_subpages_in_map"):
                        importer._register_aggregated_subpages_in_map(row_c, sub_agg_id, sub_agg_url, sub_agg_title)
                        if hasattr(importer, "_iter_aggregated_subpage_descendants"):
                            for sp in importer._iter_aggregated_subpage_descendants(agg_subs):
                                sp_nid = normalize_notion_id(getattr(sp, "id", "") or "") or str(getattr(sp, "id", "") or "")
                                sp_anchor = make_aggregated_row_anchor_id(sp.id, sp.title)
                                reg_nodes[sp_nid] = {
                                    "confluence_id": sub_agg_id,
                                    "title": sp.title,
                                    "node_type": getattr(sp, "node_type", "page"),
                                    "space_key": space_key,
                                    "url": f"{sub_agg_url}#{sp_anchor}" if sp_anchor else sub_agg_url,
                                    "aggregated_page_title": sub_agg_title,
                                    "aggregated_anchor": sp_anchor,
                                }

            prev_r_reg = reg_nodes.get(rnid) if isinstance(reg_nodes.get(rnid), dict) else {}
            if isinstance(prev_r_reg, dict) and prev_r_reg.get("aggregated_anchor"):
                extra_anchor_by_row_id[rnid] = str(prev_r_reg["aggregated_anchor"]).strip()
            rows_by_agg_page.setdefault(t_agg_id, []).append((rnid, row_c, row_anchor_url, anchor_id))
            reg_nodes[rnid] = {
                **(prev_r_reg if isinstance(prev_r_reg, dict) else {}),
                "confluence_id": t_agg_id,
                "title": row_c.title,
                "node_type": "database_row",
                "space_key": space_key,
                "url": row_anchor_url,
                "aggregated_page_title": t_agg_title,
                "aggregated_anchor": anchor_id,
            }

        for t_agg_id, items in rows_by_agg_page.items():
            updated_row_objs = [x[1] for x in items]
            _, up_st = upsert_aggregated_detail_page_sections(
                client=client,
                converter=converter,
                db_node=db_node,
                db_web_url=db_url,
                agg_page_id=t_agg_id,
                space_key=space_key,
                updated_rows=updated_row_objs,
                importer=importer,
                parent_id=str(db_conf_id) if db_conf_id else None,
                extra_anchor_by_row_id=extra_anchor_by_row_id,
            )
            stats["agg_replaced"] += up_st.get("replaced", 0)
            stats["agg_appended"] += up_st.get("appended", 0)

    # 2. static_table はページ本体のHTML表を自動更新、ネイティブDBは差分CSV（手動WebUIインポート用）を生成・添付
    has_csv_changes = bool(csv_target_rid_set or del_rids or stats["schema_changed"])
    is_static_table_mode = norm_mode == "static_table" or (
        db_reg.get("node_type") == "page"
        and norm_mode != "csv_only"
        and str(db_reg.get("migration_mode") or "").lower() != "csv_only"
    )
    stats["static_table_updated"] = False
    if has_csv_changes and is_static_table_mode and not is_skip_mode and db_conf_id:
        st_ok, st_info = update_static_table_page_body(
            client=client,
            converter=converter,
            db_node=db_node,
            db_page_id=str(db_conf_id),
            reg_nodes=reg_nodes,
            space_key=space_key,
        )
        stats["static_table_updated"] = bool(st_ok)
        stats["skipped_native_csv_for_page_db"] = True
        if st_ok:
            logger.info(
                f"Updated static_table DB page [{base_db_title}] (ID: {db_conf_id}, rows={st_info.get('rows', 0)})."
            )
        else:
            logger.warning(
                f"Failed to update static_table DB page [{base_db_title}] (ID: {db_conf_id}): {st_info.get('reason')}"
            )
    elif has_csv_changes and is_page_backed_mode and not is_skip_mode:
        stats["skipped_native_csv_for_page_db"] = True
        logger.info(
            f"Skipping native DB delta CSV upload for page-backed DB [{base_db_title}] "
            f"(mode={norm_mode or 'page'})."
        )
    elif has_csv_changes and not is_skip_mode:
        subset_rows = [row_c for rnid, row_c in ordered_rows if rnid in csv_target_rid_set]
        plain_csv = ""
        csv_row_count = 0
        csv_filename = ""
        if subset_rows:
            child_link_map: Dict[str, str] = {}
            for rnid, row_c in ordered_rows:
                if rnid not in csv_target_rid_set:
                    continue
                rr = reg_nodes.get(rnid) or {}
                rurl = str(rr.get("url") or "").strip() if isinstance(rr, dict) else ""
                if rurl:
                    child_link_map[row_c.id] = rurl
                    child_link_map[rnid] = rurl
            subset_db = copy.copy(db_node)
            subset_db.children = subset_rows
            use_text_title = not is_individual_mode
            struct_csv = converter.generate_database_csv(
                subset_db,
                child_link_map,
                use_text_title=use_text_title,
                add_hidden_link_col=is_aggregated_mode,
            )
            plain_csv, csv_row_count = _extract_plain_csv_from_structured_db_csv(struct_csv)

        safe_db_name = re.sub(r'[\\/:*?"<>|]+', "_", (base_db_title or "database")).strip() or "database"
        if plain_csv and csv_row_count > 0:
            csv_filename = f"{safe_db_name}_delta_rows_{csv_row_count}rows.csv"
            csv_bytes = plain_csv.encode("utf-8-sig")
            try:
                os.makedirs(reports_dir, exist_ok=True)
                local_csv_path = os.path.join(reports_dir, csv_filename)
                with open(local_csv_path, "wb") as lf:
                    lf.write(csv_bytes)
                stats["csv_path"] = local_csv_path
                stats["csv_rows"] = csv_row_count
            except Exception as e:
                logger.warning(f"Failed to save delta CSV {csv_filename}: {e}")

            if target_notice_page_id and hasattr(client, "upload_attachment"):
                try:
                    att_res = client.upload_attachment(
                        page_id=str(target_notice_page_id),
                        filename=csv_filename,
                        file_bytes=csv_bytes,
                        mime_type="text/csv",
                    )
                    stats["csv_uploaded"] = bool(att_res)
                except Exception as e:
                    logger.warning(f"Failed to upload delta CSV {csv_filename} to page {target_notice_page_id}: {e}")

            if stats["csv_uploaded"] and hasattr(client, "get_page_attachments") and hasattr(client, "delete_attachment"):
                obsolete_pat = re.compile(rf"^{re.escape(safe_db_name)}_delta_rows_\d+rows\.csv$")
                try:
                    for att in client.get_page_attachments(str(target_notice_page_id)) or []:
                        if not isinstance(att, dict):
                            continue
                        att_id = str(att.get("id") or "").strip()
                        att_title = str(att.get("title") or "").strip()
                        if att_id and att_title and att_title != csv_filename and obsolete_pat.match(att_title):
                            client.delete_attachment(att_id)
                except Exception:
                    pass

        if target_notice_page_id and hasattr(client, "get_page_by_id") and hasattr(client, "update_page"):
            try:
                latest_n = client.get_page_by_id(str(target_notice_page_id), expand="space,body.storage,version,title")
                if latest_n:
                    cur_body = (((latest_n.get("body") or {}).get("storage") or {}).get("value")) or ""
                    cur_ver = (latest_n.get("version") or {}).get("number") or 1
                    cur_title = str(latest_n.get("title") or "")
                    cur_space = str(((latest_n.get("space") or {}).get("key")) or space_key).strip() or space_key
                    cleaned_body = _strip_delta_db_csv_notice_panels(cur_body, notice_titles)
                    esc_t = _html.escape(base_db_title)
                    lines_html = [
                        f"<p><strong>データベース「{esc_t}」の差分レコードCSV（DB本体は再作成していません）</strong></p>",
                        f"<p>追加 {len(added_rids)} 件 / 更新 {len(mod_rids)} 件 / 削除 {len(del_rids)} 件</p>",
                    ]
                    if del_rids and prev_snapshot_rows:
                        del_labels = [
                            _html.escape(str((prev_snapshot_rows.get(d) or {}).get("title") or d))
                            for d in del_rids[:10]
                        ]
                        extra_del = f" ほか {len(del_rids) - 10} 件" if len(del_rids) > 10 else ""
                        lines_html.append(f"<p>削除検知行（手動削除対象）: {', '.join(del_labels)}{extra_del}</p>")
                    if stats["csv_uploaded"] and csv_filename:
                        esc_fn = _html.escape(csv_filename)
                        lines_html.append(
                            f"<p>Web UI から次の差分 CSV をインポートしてください: "
                            f'<ac:link><ri:attachment ri:filename="{esc_fn}" />'
                            f"<ac:plain-text-link-body><![CDATA[{csv_filename}]]></ac:plain-text-link-body></ac:link></p>"
                        )
                    if stats["schema_changed"]:
                        hint = f"<code>{_html.escape(redo_hint_cmd)}</code>" if redo_hint_cmd else "<code>redo-subtree</code>"
                        lines_html.append(
                            f"<p><strong>⚠️ スキーマ変更が検出されました。</strong>列構成を反映する場合は {hint} で作り直してください。</p>"
                        )
                    panel_xml = (
                        '<ac:structured-macro ac:name="info"><ac:rich-text-body>'
                        + "".join(lines_html)
                        + "</ac:rich-text-body></ac:structured-macro>"
                    )
                    new_body = panel_xml + cleaned_body
                    if new_body != cur_body:
                        client.update_page(
                            page_id=str(target_notice_page_id),
                            space_key=cur_space,
                            title=cur_title,
                            body=new_body,
                            current_version=cur_ver,
                        )
                        stats["notice_updated"] = True
            except Exception as e:
                logger.warning(f"Failed updating delta CSV notice on page {target_notice_page_id}: {e}")

    return stats


def _hyphen_uuid(nid: str) -> str:
    clean = normalize_notion_id(nid)
    if len(clean) == 32:
        return f"{clean[:8]}-{clean[8:12]}-{clean[12:16]}-{clean[16:20]}-{clean[20:]}"
    return nid


def _parse_iso_dt(ts: str) -> Optional[datetime.datetime]:
    s = (ts or "").strip()
    if not s:
        return None
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def validate_since_timestamp(
    since_iso: str,
    prev_snapshot: Optional[Dict[str, Any]] = None,
    now_utc: Optional[datetime.datetime] = None,
    max_age_days: int = 30,
    max_before_snapshot_days: int = 14,
    allow_old_since: bool = False,
) -> datetime.datetime:
    """
    --via-api の基準時刻 (--since) が異常値でないかを厳格に検証するフールプルーフ関数。
    - タイムゾーン明示 (Z または +09:00 等) を必須とし、JST/UTC 9時間ズレを防止
    - 未来時刻を拒否
    - 事前スナップショット captured_at より後の時刻（更新漏れ）を拒否
    - 30日超前 / captured_at より14日超前の日時（年/月タイプミス）を拒否（allow_old_since=True で解除可）
    """
    s = (since_iso or "").strip()
    if not s:
        raise ValueError("事前エクスポート開始時刻 (--since) が未指定です。人がエクスポート操作を開始した時刻を明示指定してください。")
    if "T" not in s and " " not in s:
        raise ValueError(f"--since には時刻とタイムゾーンを含めてください (例: 2026-07-09T09:50:00+09:00): {s}")
    try:
        parsed = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception as e:
        raise ValueError(f"--since の ISO 8601 形式が不正です ({s}): {e}") from e
    if parsed.tzinfo is None:
        raise ValueError(
            f"--since にはタイムゾーン (Z または +09:00 等) を必ず指定してください: {s}"
        )

    since_dt = parsed.astimezone(datetime.timezone.utc)
    now = (now_utc or datetime.datetime.now(datetime.timezone.utc)).astimezone(datetime.timezone.utc)

    if since_dt > now:
        raise ValueError(
            f"--since ({since_dt.isoformat()}) が現在時刻 ({now.isoformat()}) より未来になっています。"
        )

    cap_raw = str((prev_snapshot or {}).get("captured_at") or "").strip()
    cap_dt = _parse_iso_dt(cap_raw) if cap_raw else None
    if cap_dt is not None and since_dt > cap_dt:
        raise ValueError(
            f"--since ({since_dt.isoformat()}) が事前転送スナップショット記録時刻 ({cap_dt.isoformat()}) より後になっています。"
            "エクスポート開始〜事前転送実行の間の更新が漏れるため実行できません。"
        )

    if not allow_old_since:
        if (now - since_dt) > datetime.timedelta(days=max_age_days):
            raise ValueError(
                f"--since ({since_dt.isoformat()}) が現在時刻より {max_age_days} 日以上前です（年月の誤入力防止）。"
                "意図した指定の場合は --allow-old-since を併用してください。"
            )
        if cap_dt is not None and (cap_dt - since_dt) > datetime.timedelta(days=max_before_snapshot_days):
            raise ValueError(
                f"--since ({since_dt.isoformat()}) が事前転送時刻 ({cap_dt.isoformat()}) より {max_before_snapshot_days} 日以上前です。"
                "意図した指定の場合は --allow-old-since を併用してください。"
            )

    return since_dt


def _extract_parent_id(obj: Dict[str, Any]) -> Tuple[str, str]:
    parent = obj.get("parent") or {}
    ptype = str(parent.get("type") or "")
    if ptype == "page_id":
        return "page", normalize_notion_id(parent.get("page_id") or "")
    if ptype == "database_id":
        return "database", normalize_notion_id(parent.get("database_id") or "")
    if ptype == "block_id":
        return "block", normalize_notion_id(parent.get("block_id") or "")
    return ptype, ""


def _extract_obj_title(obj: Dict[str, Any]) -> str:
    if obj.get("object") == "database":
        return "".join(t.get("plain_text", "") for t in (obj.get("title") or [])) or "Untitled Database"
    props = obj.get("properties") or {}
    for prop in props.values():
        if isinstance(prop, dict) and prop.get("type") == "title":
            tlist = prop.get("title") or []
            if tlist:
                return "".join(t.get("plain_text", "") for t in tlist)
    return "Untitled Page"


@dataclass
class ApiDeltaResult:
    since_iso: str
    modified_page_ids: List[str] = field(default_factory=list)
    added_pages: List[Dict[str, str]] = field(default_factory=list)
    modified_db_row_ids_by_db: Dict[str, List[str]] = field(default_factory=dict)
    added_db_row_ids_by_db: Dict[str, List[str]] = field(default_factory=dict)
    deleted_db_row_ids_by_db: Dict[str, List[str]] = field(default_factory=dict)
    new_databases: List[Dict[str, str]] = field(default_factory=list)
    search_api_calls: int = 0
    db_query_api_calls: int = 0

    def summary_dict(self) -> Dict[str, Any]:
        return {
            "since_iso": self.since_iso,
            "modified_pages": len(self.modified_page_ids),
            "added_pages": len(self.added_pages),
            "databases_with_row_changes": len(
                set(self.modified_db_row_ids_by_db.keys())
                | set(self.added_db_row_ids_by_db.keys())
                | set(self.deleted_db_row_ids_by_db.keys())
            ),
            "new_databases": len(self.new_databases),
            "search_api_calls": self.search_api_calls,
            "db_query_api_calls": self.db_query_api_calls,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "since_iso": self.since_iso,
            "modified_page_ids": list(self.modified_page_ids),
            "added_pages": list(self.added_pages),
            "modified_db_row_ids_by_db": {k: list(v) for k, v in self.modified_db_row_ids_by_db.items()},
            "added_db_row_ids_by_db": {k: list(v) for k, v in self.added_db_row_ids_by_db.items()},
            "deleted_db_row_ids_by_db": {k: list(v) for k, v in self.deleted_db_row_ids_by_db.items()},
            "new_databases": list(self.new_databases),
            "search_api_calls": int(self.search_api_calls),
            "db_query_api_calls": int(self.db_query_api_calls),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ApiDeltaResult":
        return cls(
            since_iso=str(data.get("since_iso") or ""),
            modified_page_ids=[str(x) for x in (data.get("modified_page_ids") or [])],
            added_pages=[dict(x) for x in (data.get("added_pages") or []) if isinstance(x, dict)],
            modified_db_row_ids_by_db={
                str(k): [str(x) for x in (v or [])]
                for k, v in (data.get("modified_db_row_ids_by_db") or {}).items()
            },
            added_db_row_ids_by_db={
                str(k): [str(x) for x in (v or [])]
                for k, v in (data.get("added_db_row_ids_by_db") or {}).items()
            },
            deleted_db_row_ids_by_db={
                str(k): [str(x) for x in (v or [])]
                for k, v in (data.get("deleted_db_row_ids_by_db") or {}).items()
            },
            new_databases=[dict(x) for x in (data.get("new_databases") or []) if isinstance(x, dict)],
            search_api_calls=int(data.get("search_api_calls") or 0),
            db_query_api_calls=int(data.get("db_query_api_calls") or 0),
        )


API_DELTA_CACHE_VERSION = 1
NEW_DB_AUTO_CREATE_MODES = ("static_table", "aggregated", "individual", "csv_only")
NEW_DB_TRIAGE_VALID_MODES = (*NEW_DB_AUTO_CREATE_MODES, "skip", "manual")
_NEW_DB_TRIAGE_FIELDS = (
    "db_id",
    "db_title",
    "parent_notion_id",
    "total_rows",
    "col_count",
    "has_relation",
    "has_rich_views",
    "embedded_view_count",
    "migration_mode",
    "recommendation",
    "url",
)


def save_api_delta_cache(
    path: str,
    api_delta: ApiDeltaResult,
    *,
    group_id: str = "",
    env: str = "",
    phase: str = "",
    cached_at: Optional[str] = None,
    applied_at: str = "",
    had_errors: bool = False,
    applied_new_db_ids: Optional[List[str]] = None,
) -> str:
    """--via-api のスキャン結果をアトミック保存する。"""
    payload = {
        "version": API_DELTA_CACHE_VERSION,
        "group_id": group_id,
        "env": env,
        "phase": phase,
        "cached_at": cached_at or datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "since_iso": api_delta.since_iso,
        "applied_at": applied_at,
        "had_errors": bool(had_errors),
        "applied_new_db_ids": list(applied_new_db_ids or []),
        "delta": api_delta.to_dict(),
    }
    atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2),
        prefix=".api_delta_",
        suffix=".tmp",
        encoding="utf-8",
        chmod_mode=0o600,
    )
    return path


def load_api_delta_cache(path: str) -> Optional[Tuple[ApiDeltaResult, Dict[str, Any]]]:
    """保存済み --via-api 差分キャッシュを読み込む。存在しない/破損時は None を返す。"""
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("delta"), dict):
        return None
    delta = ApiDeltaResult.from_dict(data["delta"])
    if not delta.since_iso and data.get("since_iso"):
        delta.since_iso = str(data["since_iso"])
    meta = {k: v for k, v in data.items() if k != "delta"}
    return delta, meta


def load_new_db_triage_rows(csv_path: str) -> Dict[str, Dict[str, str]]:
    """新規DBトリアージCSVを正規化 db_id -> 行辞書 で読み込む。存在しない場合は空辞書。"""
    if not csv_path or not os.path.exists(csv_path):
        return {}
    rows: Dict[str, Dict[str, str]] = {}
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            raw_id = str(row.get("db_id") or "").strip()
            nid = normalize_notion_id(raw_id) or raw_id
            if not nid:
                continue
            rows[nid] = {k: str(row.get(k) or "").strip() for k in _NEW_DB_TRIAGE_FIELDS}
            rows[nid]["db_id"] = nid
    return rows


def load_new_db_triage_modes(csv_path: str) -> Dict[str, str]:
    """新規DBトリアージCSVから正規化 db_id -> migration_mode を読み込む（不正値チェック付き）。"""
    rows = load_new_db_triage_rows(csv_path)
    modes: Dict[str, str] = {}
    for nid, row in rows.items():
        raw_mode = (row.get("migration_mode") or "").strip().lower()
        if not raw_mode:
            continue
        if raw_mode == "csv":
            raw_mode = "csv_only"
        if raw_mode not in NEW_DB_TRIAGE_VALID_MODES:
            raise ValueError(
                f"新規DBトリアージCSVの migration_mode '{raw_mode}' は不正です (db_id={nid}, "
                f"指定可能: {', '.join(NEW_DB_TRIAGE_VALID_MODES)})"
            )
        modes[nid] = raw_mode
    return modes


def build_new_db_triage_rows(
    new_databases: List[Dict[str, Any]],
    *,
    probe_fn: Optional[Any] = None,
    existing_rows: Optional[Dict[str, Dict[str, str]]] = None,
    embedded_view_counts: Optional[Dict[str, int]] = None,
    static_max_rows: int = 100,
    static_max_cols: int = 15,
) -> List[Dict[str, str]]:
    """
    検出された新規DB一覧をトリアージCSV行リストへ変換する。
    既存の CSV 行がある場合は、ユーザーが編集した migration_mode を保持し、
    既に計測済みのDBは再プローブをスキップする。
    """
    prev_map = existing_rows or {}
    emb_map = embedded_view_counts or {}
    out: List[Dict[str, str]] = []
    for ndb in new_databases:
        raw_id = str(ndb.get("notion_id") or "").strip()
        nid = normalize_notion_id(raw_id) or raw_id
        if not nid:
            continue
        prev = prev_map.get(nid) or {}
        title = str(ndb.get("title") or prev.get("db_title") or "Untitled Database").strip()
        parent_nid = str(ndb.get("parent_notion_id") or prev.get("parent_notion_id") or "").strip()
        url = str(ndb.get("url") or prev.get("url") or "").strip()

        total_rows_str = str(prev.get("total_rows") or "").strip()
        col_count_str = str(prev.get("col_count") or "").strip()
        has_rel_str = str(prev.get("has_relation") or "").strip().lower()
        has_rich_str = str(prev.get("has_rich_views") or "").strip().lower()
        prev_emb_str = str(prev.get("embedded_view_count") or "").strip()
        rec = str(prev.get("recommendation") or "").strip()

        has_new_emb = nid in emb_map
        emb_cnt = int(emb_map[nid]) if has_new_emb else (int(prev_emb_str) if prev_emb_str.isdigit() else 0)
        emb_cnt_str = str(emb_cnt) if (has_new_emb or prev_emb_str.isdigit()) else ""

        need_probe = probe_fn is not None and (not total_rows_str or not col_count_str or not has_rel_str or not has_rich_str)
        if need_probe:
            try:
                p_info = probe_fn(nid) or {}
                r_cnt = int(p_info.get("total_rows") or 0)
                c_cnt = int(p_info.get("col_count") or 0)
                capped = bool(p_info.get("row_count_capped", False))
                has_rel = bool(p_info.get("has_relation", False))
                has_rich = bool(p_info.get("has_rich_views", False))
                if p_info.get("title"):
                    title = str(p_info["title"]).strip()
                if p_info.get("url"):
                    url = str(p_info["url"]).strip()
                total_rows_str = f"{r_cnt}+" if capped else str(r_cnt)
                col_count_str = str(c_cnt)
                has_rel_str = "true" if has_rel else "false"
                has_rich_str = "true" if has_rich else "false"
                if not capped and not has_rich and not has_rel and emb_cnt == 0 and r_cnt <= static_max_rows and c_cnt <= static_max_cols:
                    rec = f"⚡ 小規模シンプルDB (API自動作成候補: static_table推奨 / {r_cnt}行 x {c_cnt}列)"
                    default_mode = "static_table"
                else:
                    reasons: List[str] = []
                    if capped or r_cnt > static_max_rows:
                        reasons.append(f"行数超過({total_rows_str}>{static_max_rows})")
                    if c_cnt > static_max_cols:
                        reasons.append(f"列数超過({c_cnt}>{static_max_cols})")
                    if has_rel:
                        reasons.append("relation列あり")
                    if has_rich:
                        reasons.append("リッチビューあり")
                    if emb_cnt > 0:
                        reasons.append(f"差分ページ参照あり({emb_cnt}件)")
                    rec = f"⚠️ 手動再エクスポート推奨 ({', '.join(reasons) or '要確認'})"
                    default_mode = "manual"
            except Exception as e:
                rec = f"⚠️ メタ取得失敗 ({type(e).__name__}: {e}) — 要確認"
                default_mode = "manual"
        else:
            default_mode = "manual"
            if has_new_emb and emb_cnt > 0 and "差分ページ参照あり" not in rec:
                rec = f"{rec} / 差分ページ参照あり({emb_cnt}件)" if rec else f"⚠️ 手動再エクスポート推奨 (差分ページ参照あり({emb_cnt}件))"
            if not rec:
                rec = "⚠️ 要確認 (static_table / aggregated / individual / csv_only / skip / manual)"

        saved_mode = str(prev.get("migration_mode") or "").strip().lower()
        if saved_mode == "csv":
            saved_mode = "csv_only"
        mode = saved_mode if saved_mode in NEW_DB_TRIAGE_VALID_MODES else default_mode

        out.append({
            "db_id": nid,
            "db_title": title,
            "parent_notion_id": parent_nid,
            "total_rows": total_rows_str,
            "col_count": col_count_str,
            "has_relation": has_rel_str,
            "has_rich_views": has_rich_str,
            "embedded_view_count": emb_cnt_str,
            "migration_mode": mode,
            "recommendation": rec,
            "url": url,
        })
    return out


def export_new_db_triage_csv(rows: List[Dict[str, Any]], output_path: str) -> str:
    """新規DBトリアージ行を UTF-8-BOM 付き CSV としてアトミック保存する。"""
    import io

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(_NEW_DB_TRIAGE_FIELDS))
    writer.writeheader()
    for r in rows:
        writer.writerow({k: r.get(k, "") for k in _NEW_DB_TRIAGE_FIELDS})
    atomic_write_text(
        output_path,
        buf.getvalue(),
        prefix=".new_db_triage_",
        suffix=".tmp",
        encoding="utf-8-sig",
    )
    return output_path


def build_merged_db_triage_csv(
    base_triage_csv: Optional[str],
    new_db_modes: Dict[str, str],
    output_path: str,
) -> str:
    """
    既存 db_triage.csv に new_db_triage.csv の有効モード (static_table / aggregated / individual / csv_only / skip)
    をマージした一時 CSV を出力する（元ファイルは変更しない）。
    """
    import io

    fieldnames: List[str] = ["db_id", "migration_mode", "consolidate_target"]
    rows_out: List[Dict[str, str]] = []
    seen_ids: Dict[str, int] = {}

    if base_triage_csv and os.path.exists(base_triage_csv):
        with open(base_triage_csv, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames:
                fieldnames = list(reader.fieldnames)
                for req_col in ("db_id", "migration_mode"):
                    if req_col not in fieldnames:
                        fieldnames.append(req_col)
            for row in reader:
                row_clean = {k: str(row.get(k) or "") for k in fieldnames}
                nid = normalize_notion_id(row_clean.get("db_id") or "")
                if nid:
                    seen_ids[nid] = len(rows_out)
                rows_out.append(row_clean)

    allowed_modes = (*NEW_DB_AUTO_CREATE_MODES, "skip")
    for raw_id, raw_mode in (new_db_modes or {}).items():
        mode = str(raw_mode or "").strip().lower()
        if mode == "csv":
            mode = "csv_only"
        if mode not in allowed_modes:
            continue
        nid = normalize_notion_id(raw_id) or str(raw_id).strip()
        if not nid:
            continue
        if nid in seen_ids:
            rows_out[seen_ids[nid]]["migration_mode"] = mode
        else:
            new_row = {k: "" for k in fieldnames}
            new_row["db_id"] = nid
            new_row["migration_mode"] = mode
            seen_ids[nid] = len(rows_out)
            rows_out.append(new_row)

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for r in rows_out:
        writer.writerow(r)
    atomic_write_text(
        output_path,
        buf.getvalue(),
        prefix=".merged_db_triage_",
        suffix=".tmp",
        encoding="utf-8-sig",
    )
    return output_path


def merge_via_api_updates_into_snapshot(
    prev_snapshot: Optional[Dict[str, Any]],
    *,
    updated_page_nodes: Optional[List[Any]] = None,
    created_db_nodes: Optional[List[Any]] = None,
    updated_db_nodes: Optional[List[Any]] = None,
    registry_nodes: Optional[Dict[str, Any]] = None,
    group_id: str = "",
    sync_at_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """
    --via-api で反映したページ・新規DB・既存DB行差分を既存スナップショットへマージして返す。
    元の captured_at は基準エクスポート時刻の検証用に保持し、last_via_api_sync_at を更新する。
    """
    base = dict(prev_snapshot) if isinstance(prev_snapshot, dict) else {
        "version": SNAPSHOT_VERSION,
        "group_id": group_id,
        "captured_at": "",
        "nodes": {},
    }
    nodes: Dict[str, Dict[str, Any]] = {
        str(k): (dict(v) if isinstance(v, dict) else {})
        for k, v in (base.get("nodes") or {}).items()
    }
    reg = registry_nodes or {}

    def _conf_id_for(nid: str) -> str:
        entry = reg.get(nid) or {}
        if isinstance(entry, dict):
            return str(entry.get("confluence_id") or "")
        return ""

    for p_node in (updated_page_nodes or []):
        raw_id = getattr(p_node, "id", "") or ""
        nid = normalize_notion_id(raw_id) or str(raw_id)
        if not nid:
            continue
        prev_e = dict(nodes.get(nid) or {})
        cid = _conf_id_for(nid) or str(prev_e.get("confluence_id") or "")
        prev_e.update({
            "notion_id": nid,
            "title": getattr(p_node, "title", "") or prev_e.get("title") or "",
            "node_type": getattr(p_node, "node_type", "") or "page",
            "content_hash": compute_node_content_hash(p_node),
            "last_edited_time": getattr(p_node, "last_edited_time", None) or "",
        })
        if cid:
            prev_e["confluence_id"] = cid
        nodes[nid] = prev_e

    for db_node in (created_db_nodes or []):
        raw_id = getattr(db_node, "id", "") or ""
        nid = normalize_notion_id(raw_id) or str(raw_id)
        if not nid:
            continue
        rows_snap: Dict[str, Dict[str, Any]] = {}
        for row_c in (getattr(db_node, "children", None) or []):
            if getattr(row_c, "node_type", "") == "database_row" and not is_empty_database_row(row_c):
                r_nid = normalize_notion_id(getattr(row_c, "id", "") or "") or str(getattr(row_c, "id", ""))
                rows_snap[r_nid] = {
                    "notion_id": r_nid,
                    "title": getattr(row_c, "title", "") or "",
                    "content_hash": compute_node_content_hash(row_c),
                    "last_edited_time": getattr(row_c, "last_edited_time", None) or "",
                }
        entry: Dict[str, Any] = {
            "notion_id": nid,
            "title": getattr(db_node, "title", "") or "",
            "node_type": "database",
            "content_hash": compute_node_content_hash(db_node),
            "last_edited_time": getattr(db_node, "last_edited_time", None) or "",
            "schema_keys": _extract_db_schema_keys(db_node),
            "rows": rows_snap,
        }
        cid = _conf_id_for(nid)
        if cid:
            entry["confluence_id"] = cid
        nodes[nid] = entry

    for db_node in (updated_db_nodes or []):
        raw_id = getattr(db_node, "id", "") or ""
        nid = normalize_notion_id(raw_id) or str(raw_id)
        if not nid:
            continue
        prev_e = dict(nodes.get(nid) or {})
        prev_rows = dict(prev_e.get("rows") or {}) if isinstance(prev_e.get("rows"), dict) else {}
        for row_c in (getattr(db_node, "children", None) or []):
            if getattr(row_c, "node_type", "") == "database_row" and not is_empty_database_row(row_c):
                r_nid = normalize_notion_id(getattr(row_c, "id", "") or "") or str(getattr(row_c, "id", ""))
                prev_rows[r_nid] = {
                    "notion_id": r_nid,
                    "title": getattr(row_c, "title", "") or "",
                    "content_hash": compute_node_content_hash(row_c),
                    "last_edited_time": getattr(row_c, "last_edited_time", None) or "",
                }
        prev_e.update({
            "notion_id": nid,
            "title": getattr(db_node, "title", "") or prev_e.get("title") or "",
            "node_type": "database",
            "schema_keys": _extract_db_schema_keys(db_node),
            "rows": prev_rows,
        })
        cid = _conf_id_for(nid) or str(prev_e.get("confluence_id") or "")
        if cid:
            prev_e["confluence_id"] = cid
        nodes[nid] = prev_e

    base["nodes"] = nodes
    base["last_via_api_sync_at"] = sync_at_iso or datetime.datetime.now(datetime.timezone.utc).isoformat()
    if group_id and not base.get("group_id"):
        base["group_id"] = group_id
    return base


def find_notion_api_updates_since(
    notion_token: str,
    since_iso: str,
    prev_snapshot: Optional[Dict[str, Any]],
    root_ids: Optional[Set[str]] = None,
    notion_version: str = "2022-06-28",
    check_all_databases: bool = False,
    db_query_workers: int = 3,
    rate_limit_delay: float = 0.35,
) -> ApiDeltaResult:
    """
    Notion API (`/v1/search` の last_edited_time 降順ソート + Early Stop) を使って、
    since_iso 以降に更新・追加されたページ・DB行および新規データベースを高速検出する。
    check_all_databases=True の場合のみ、検索インデックス遅延補完のため既存 DB 全件への
    `/v1/databases/{id}/query` 時刻フィルタを並列＋レート制御付きで追加実行する。
    """
    import concurrent.futures
    import threading

    since_dt = _parse_iso_dt(since_iso)
    if since_dt is None:
        raise ValueError(f"Invalid ISO timestamp for since_iso: {since_iso}")
    since_utc_iso = since_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    prev_nodes = (prev_snapshot or {}).get("nodes") or {}
    known_ids: Set[str] = {normalize_notion_id(k) or k for k in prev_nodes.keys()}
    known_db_ids: Set[str] = {
        normalize_notion_id(k) or k
        for k, v in prev_nodes.items()
        if (v or {}).get("node_type") == "database"
    }
    anchor_ids: Set[str] = set(known_ids)
    for rid in (root_ids or ()):
        nr = normalize_notion_id(rid)
        if nr:
            anchor_ids.add(nr)

    headers = {
        "Authorization": f"Bearer {notion_token}",
        "Notion-Version": notion_version,
        "Content-Type": "application/json",
    }

    use_session = (
        isinstance(getattr(requests, "Session", None), type)
        and not hasattr(requests.get, "assert_called")
        and not hasattr(requests.post, "assert_called")
    )
    tls = threading.local()
    rate_lock = threading.Lock()
    created_sessions: List[requests.Session] = []
    next_allowed_ts = [0.0]
    min_interval = max(0.0, float(rate_limit_delay))

    def _get_session():
        if not use_session:
            return None
        sess = getattr(tls, "session", None)
        if sess is None:
            sess = requests.Session()
            tls.session = sess
            with rate_lock:
                created_sessions.append(sess)
        return sess

    def _reset_session() -> None:
        if not use_session:
            return
        old = getattr(tls, "session", None)
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        new_sess = requests.Session()
        tls.session = new_sess
        with rate_lock:
            created_sessions.append(new_sess)

    def _pace() -> None:
        if min_interval <= 0:
            return
        with rate_lock:
            now = time.monotonic()
            wait_s = next_allowed_ts[0] - now
            if wait_s > 0:
                next_allowed_ts[0] += min_interval
            else:
                next_allowed_ts[0] = now + min_interval
        if wait_s > 0:
            time.sleep(wait_s)

    def _notion_req(
        method: str,
        url: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
        timeout: int = 30,
        action_desc: str = "",
        max_retries: int = 4,
    ):
        transient_errs = (
            requests.exceptions.SSLError,
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
        )
        for attempt in range(max_retries):
            _pace()
            try:
                def _do_call():
                    sess = _get_session()
                    if method == "get":
                        fn = sess.get if sess is not None else requests.get
                        return fn(url, headers=headers, timeout=timeout)
                    fn = sess.post if sess is not None else requests.post
                    return fn(url, headers=headers, json=json_body, timeout=timeout)

                resp = execute_with_dns_recovery(
                    _do_call,
                    action_desc=action_desc,
                    sleep_fn=time.sleep,
                    monotonic_fn=time.monotonic,
                    logger_obj=logger,
                )
            except transient_errs as e:
                if isinstance(e, requests.exceptions.SSLError):
                    _reset_session()
                if attempt < max_retries - 1:
                    wait_s = min(15.0, float(2 ** attempt) + 0.5)
                    logger.warning(
                        f"[{type(e).__name__}] Retrying {action_desc} (attempt {attempt + 1}/{max_retries}) "
                        f"after {wait_s:.1f}s: {e}"
                    )
                    time.sleep(wait_s)
                    continue
                raise

            if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                wait_s = min(15.0, float(2 ** attempt) + 0.5)
                if resp.status_code == 429:
                    try:
                        ra = float(resp.headers.get("Retry-After") or 0)
                        if ra > 0:
                            wait_s = min(30.0, max(wait_s, ra))
                    except (TypeError, ValueError):
                        pass
                    with rate_lock:
                        next_allowed_ts[0] = max(next_allowed_ts[0], time.monotonic() + wait_s)
                logger.warning(
                    f"[HTTP {resp.status_code}] Retrying {action_desc} (attempt {attempt + 1}/{max_retries}) "
                    f"after {wait_s:.1f}s"
                )
                time.sleep(wait_s)
                continue
            return resp

    t_scan_start = time.monotonic()
    result = ApiDeltaResult(since_iso=since_utc_iso)
    parent_cache: Dict[str, Tuple[str, str]] = {}
    non_anchor_cache: Set[str] = set()
    anchor_stats = {"api_calls": 0}

    def _get_parent_via_api(nid: str) -> Tuple[str, str]:
        if nid in parent_cache:
            return parent_cache[nid]
        u = _hyphen_uuid(nid)
        for ep in ("pages", "databases", "blocks"):
            r = _notion_req(
                "get",
                f"https://api.notion.com/v1/{ep}/{u}",
                timeout=15,
                action_desc=f"Notion delta get({ep}/{u})",
            )
            anchor_stats["api_calls"] += 1
            if r.ok:
                pt, pid = _extract_parent_id(r.json() or {})
                parent_cache[nid] = (pt, pid)
                return pt, pid
            if r.status_code != 404:
                break
        parent_cache[nid] = ("", "")
        return "", ""

    def _resolves_to_anchor(start_parent_id: str, extra_new_db_ids: Set[str]) -> Optional[str]:
        cur = normalize_notion_id(start_parent_id)
        visited: List[str] = []
        visited_set: Set[str] = set()
        for _ in range(12):
            if not cur or cur in visited_set:
                break
            if cur in anchor_ids or cur in extra_new_db_ids:
                # 途中経路もアンカー到達確定として昇格メモ化（後続ノードの祖先判定をO(1)化）
                for v in visited:
                    anchor_ids.add(v)
                return cur
            if cur in non_anchor_cache:
                break
            visited.append(cur)
            visited_set.add(cur)
            _, nxt = _get_parent_via_api(cur)
            cur = nxt
        for v in visited:
            non_anchor_cache.add(v)
        return None

    try:
        # 1. /v1/search (last_edited_time 降順 + Early Stop)
        search_hits: List[Dict[str, Any]] = []
        start_cursor: Optional[str] = None
        last_prog_ts = t_scan_start
        print(f"🔎 [Step 1] Notion /v1/search 差分スキャン開始 (since={since_utc_iso})", flush=True)
        while True:
            payload: Dict[str, Any] = {
                "sort": {"direction": "descending", "timestamp": "last_edited_time"},
                "page_size": 100,
            }
            if start_cursor:
                payload["start_cursor"] = start_cursor
            res = _notion_req(
                "post",
                "https://api.notion.com/v1/search",
                json_body=payload,
                timeout=30,
                action_desc="Notion delta /v1/search",
            )
            result.search_api_calls += 1
            if not res.ok:
                raise RuntimeError(f"Notion /v1/search failed: HTTP {res.status_code} - {res.text[:200]}")
            data = res.json() or {}
            items = data.get("results") or []
            reached_older = False
            for item in items:
                edited_dt = _parse_iso_dt(item.get("last_edited_time") or "")
                if edited_dt is not None and edited_dt < since_dt:
                    reached_older = True
                    break
                search_hits.append(item)
                nid = normalize_notion_id(item.get("id") or "")
                if nid:
                    parent_cache[nid] = _extract_parent_id(item)
            now_ts = time.monotonic()
            if reached_older or not data.get("has_more") or not data.get("next_cursor") or result.search_api_calls % 3 == 0 or (now_ts - last_prog_ts >= 5.0):
                last_prog_ts = now_ts
                print(
                    f"   ⏳ /v1/search 進捗: {result.search_api_calls} ページ取得, "
                    f"対象ヒット={len(search_hits)} 件, 経過={now_ts - t_scan_start:.1f}s",
                    flush=True,
                )
            if reached_older or not data.get("has_more") or not data.get("next_cursor"):
                break
            start_cursor = str(data["next_cursor"])

        # 新規DBを先に収集し、その配下レコードを自動作成から除外できるようにする
        new_db_ids: Set[str] = set()
        mod_page_seen: Set[str] = set()
        added_page_seen: Set[str] = set()
        mod_rows: Dict[str, Set[str]] = {}
        add_rows: Dict[str, Set[str]] = {}

        db_candidates = [it for it in search_hits if it.get("object") == "database"]
        page_candidates = [it for it in search_hits if it.get("object") == "page"]
        total_classify = len(db_candidates) + len(page_candidates)
        done_classify = 0
        last_prog_ts = time.monotonic()

        for item in db_candidates:
            done_classify += 1
            nid = normalize_notion_id(item.get("id") or "")
            if not nid or nid in known_ids:
                continue
            _, pid = _extract_parent_id(item)
            if _resolves_to_anchor(pid, new_db_ids):
                new_db_ids.add(nid)
                result.new_databases.append({
                    "notion_id": nid,
                    "title": _extract_obj_title(item),
                    "parent_notion_id": pid,
                    "url": str(item.get("url") or ""),
                    "last_edited_time": str(item.get("last_edited_time") or ""),
                })

        for item in page_candidates:
            done_classify += 1
            nid = normalize_notion_id(item.get("id") or "")
            if not nid:
                continue
            ptype, pid = _extract_parent_id(item)

            # 新規DB配下のレコードは新規DBの個別対応時にまとめて移行するためスキップ
            if ptype == "database" and pid in new_db_ids:
                continue

            if ptype == "database" and pid in known_db_ids:
                prev_db_rows = (prev_nodes.get(pid) or {}).get("rows") or {}
                if nid in prev_db_rows or nid in known_ids:
                    mod_rows.setdefault(pid, set()).add(nid)
                else:
                    add_rows.setdefault(pid, set()).add(nid)
                continue

            if nid in known_ids:
                prev_type = (prev_nodes.get(nid) or {}).get("node_type")
                if prev_type != "database" and nid not in mod_page_seen:
                    mod_page_seen.add(nid)
                    result.modified_page_ids.append(nid)
                continue

            if _resolves_to_anchor(pid, new_db_ids) and nid not in added_page_seen:
                # 祖先が新規DB配下でないか確認
                if pid not in new_db_ids:
                    added_page_seen.add(nid)
                    result.added_pages.append({
                        "notion_id": nid,
                        "parent_notion_id": pid,
                        "title": _extract_obj_title(item),
                        "last_edited_time": str(item.get("last_edited_time") or ""),
                    })

            now_ts = time.monotonic()
            if done_classify == total_classify or (now_ts - last_prog_ts >= 5.0):
                last_prog_ts = now_ts
                print(
                    f"   ⏳ 差分分類・祖先判定: {done_classify}/{total_classify} 件 "
                    f"(祖先API={anchor_stats['api_calls']} 回, 経過={now_ts - t_scan_start:.1f}s)",
                    flush=True,
                )

        # 2. 厳密オプション時のみ、既存 DB への /v1/databases/{id}/query 時刻フィルタで検索インデックス遅延を補完
        if check_all_databases and known_db_ids:
            sorted_dbs = sorted(known_db_ids)
            total_dbs = len(sorted_dbs)
            eff_workers = max(1, min(int(db_query_workers or 1), 4, total_dbs))
            print(
                f"🔎 [Step 1] 厳密モード: 既存 DB {total_dbs} 件の更新クエリを実行します (workers={eff_workers})",
                flush=True,
            )
            data_lock = threading.Lock()

            def _query_one_db(db_id: str) -> Tuple[int, int, int]:
                db_uuid = _hyphen_uuid(db_id)
                prev_db_rows = (prev_nodes.get(db_id) or {}).get("rows") or {}
                cursor: Optional[str] = None
                calls = 0
                local_mod: Set[str] = set()
                local_add: Set[str] = set()
                while True:
                    q_payload: Dict[str, Any] = {
                        "filter": {
                            "timestamp": "last_edited_time",
                            "last_edited_time": {"on_or_after": since_utc_iso},
                        },
                        "page_size": 100,
                    }
                    if cursor:
                        q_payload["start_cursor"] = cursor
                    r_q = _notion_req(
                        "post",
                        f"https://api.notion.com/v1/databases/{db_uuid}/query",
                        json_body=q_payload,
                        timeout=30,
                        action_desc=f"Notion delta query({db_uuid})",
                    )
                    calls += 1
                    if not r_q.ok:
                        logger.warning(f"Notion DB query delta check failed for {db_id}: HTTP {r_q.status_code}")
                        break
                    q_data = r_q.json() or {}
                    for row_obj in (q_data.get("results") or []):
                        rnid = normalize_notion_id(row_obj.get("id") or "")
                        if not rnid:
                            continue
                        if rnid in prev_db_rows or rnid in known_ids:
                            local_mod.add(rnid)
                        else:
                            local_add.add(rnid)
                    if not q_data.get("has_more") or not q_data.get("next_cursor"):
                        break
                    cursor = str(q_data["next_cursor"])
                with data_lock:
                    result.db_query_api_calls += calls
                    if local_mod:
                        mod_rows.setdefault(db_id, set()).update(local_mod)
                    if local_add:
                        add_rows.setdefault(db_id, set()).update(local_add)
                return calls, len(local_mod), len(local_add)

            done_dbs = 0
            last_prog_ts = time.monotonic()
            if eff_workers > 1:
                with concurrent.futures.ThreadPoolExecutor(max_workers=eff_workers) as executor:
                    futs = [executor.submit(_query_one_db, db_id) for db_id in sorted_dbs]
                    for fut in concurrent.futures.as_completed(futs):
                        fut.result()
                        done_dbs += 1
                        now_ts = time.monotonic()
                        if done_dbs == total_dbs or done_dbs % 10 == 0 or (now_ts - last_prog_ts >= 5.0):
                            last_prog_ts = now_ts
                            print(
                                f"   ⏳ DBクエリ進捗: {done_dbs}/{total_dbs} ({done_dbs / total_dbs * 100:.1f}%) | "
                                f"API={result.db_query_api_calls} 回, 経過={now_ts - t_scan_start:.1f}s",
                                flush=True,
                            )
            else:
                for db_id in sorted_dbs:
                    _query_one_db(db_id)
                    done_dbs += 1
                    now_ts = time.monotonic()
                    if done_dbs == total_dbs or done_dbs % 10 == 0 or (now_ts - last_prog_ts >= 5.0):
                        last_prog_ts = now_ts
                        print(
                            f"   ⏳ DBクエリ進捗: {done_dbs}/{total_dbs} ({done_dbs / total_dbs * 100:.1f}%) | "
                            f"API={result.db_query_api_calls} 回, 経過={now_ts - t_scan_start:.1f}s",
                            flush=True,
                        )
        elif known_db_ids:
            print(
                f"ℹ️ 既存 DB 全件クエリをスキップしました ({len(known_db_ids)} DB)。"
                "直前編集の検索インデックス遅延まで厳密検出する場合は --strict-db-query を指定してください。",
                flush=True,
            )

        result.modified_db_row_ids_by_db = {k: sorted(v) for k, v in mod_rows.items() if v}
        result.added_db_row_ids_by_db = {k: sorted(v) for k, v in add_rows.items() if v}
        print(
            f"✅ [Step 1] Notion 差分スキャン完了 (所要={time.monotonic() - t_scan_start:.1f}s, "
            f"search={result.search_api_calls}, db_query={result.db_query_api_calls}, 祖先API={anchor_stats['api_calls']})",
            flush=True,
        )
        return result
    finally:
        with rate_lock:
            to_close = list(created_sessions)
            created_sessions.clear()
        for sess_obj in to_close:
            try:
                sess_obj.close()
            except Exception:
                pass


def hydrate_missing_attachments_via_api(
    root_node: Any,
    notion_token: str,
    skip_notion_ids: Optional[Set[str]] = None,
    notion_version: str = "2022-06-28",
) -> Dict[str, int]:
    """
    添付ファイルなしZIP（ファイル・画像を除外エクスポート）で _attachment_missing_in_zip=True となったブロックのうち、
    skip_notion_ids に含まれない（＝実際に今回移行・更新される）ノードの添付バイナリのみを Notion API から補完取得する。
    """
    import urllib.parse as _urlparse

    stats = {"checked_blocks": 0, "hydrated": 0, "failed": 0}
    if not root_node or not notion_token:
        return stats

    norm_skip = {normalize_notion_id(x) for x in (skip_notion_ids or ()) if x and normalize_notion_id(x)}
    headers = {
        "Authorization": f"Bearer {notion_token}",
        "Notion-Version": notion_version,
    }

    # 1. 補完対象ブロックを事前に列挙して総件数と進捗表示を確定する
    targets: List[Tuple[Any, Dict[str, Any]]] = []
    touched_nodes: List[Any] = []
    seen_node_objs: Set[int] = set()

    def _collect_blocks(node: Any, blocks: List[Dict[str, Any]]) -> None:
        for b in blocks:
            if not isinstance(b, dict):
                continue
            if b.get("_attachment_missing_in_zip") and b.get("id"):
                targets.append((node, b))
                if id(node) not in seen_node_objs:
                    seen_node_objs.add(id(node))
                    touched_nodes.append(node)
            if isinstance(b.get("children_blocks"), list) and b["children_blocks"]:
                _collect_blocks(node, b["children_blocks"])

    def _collect_nodes(node: Any) -> None:
        if node is None:
            return
        if not getattr(node, "_is_virtual_container", False):
            nid = normalize_notion_id(getattr(node, "id", "") or "")
            if not norm_skip or nid not in norm_skip:
                if getattr(node, "blocks", None):
                    _collect_blocks(node, node.blocks)
        for c in (getattr(node, "children", None) or []):
            _collect_nodes(c)

    _collect_nodes(root_node)
    total = len(targets)
    if total == 0:
        return stats

    # 2. コネクションプール再利用（モックテスト時は requests.get を直接使用）
    use_session = (
        isinstance(getattr(requests, "Session", None), type)
        and not hasattr(requests.get, "assert_called")
    )
    sess_holder: List[Any] = [requests.Session() if use_session else None]

    def _reset_session() -> None:
        if not use_session:
            return
        old = sess_holder[0]
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        sess_holder[0] = requests.Session()

    def _safe_host(url: str) -> str:
        try:
            return _urlparse.urlparse(url).netloc or url
        except Exception:
            return ""

    def _get_with_transient_retry(
        url: str,
        *,
        req_headers: Optional[Dict[str, str]] = None,
        timeout: int = 20,
        action_desc: str = "",
        max_retries: int = 4,
    ):
        transient_errs = (
            requests.exceptions.SSLError,
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
        )
        host = _safe_host(url)
        for attempt in range(max_retries):
            try:
                def _do_req():
                    getter = sess_holder[0].get if (use_session and sess_holder[0] is not None) else requests.get
                    if req_headers is not None:
                        return getter(url, headers=req_headers, timeout=timeout)
                    return getter(url, timeout=timeout)

                resp = execute_with_dns_recovery(
                    _do_req,
                    action_desc=action_desc,
                    sleep_fn=time.sleep,
                    monotonic_fn=time.monotonic,
                    logger_obj=logger,
                )
            except transient_errs as e:
                if isinstance(e, requests.exceptions.SSLError):
                    _reset_session()
                if attempt < max_retries - 1:
                    wait_s = min(15.0, float(2 ** attempt) + 0.5)
                    logger.warning(
                        f"[{type(e).__name__}] Retrying {action_desc} (host={host}, attempt {attempt + 1}/{max_retries}) "
                        f"after {wait_s:.1f}s: {e}"
                    )
                    time.sleep(wait_s)
                    continue
                raise

            if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                wait_s = min(15.0, float(2 ** attempt) + 0.5)
                if resp.status_code == 429:
                    try:
                        ra = float(resp.headers.get("Retry-After") or 0)
                        if ra > 0:
                            wait_s = min(30.0, max(wait_s, ra))
                    except (TypeError, ValueError):
                        pass
                logger.warning(
                    f"[HTTP {resp.status_code}] Retrying {action_desc} (host={host}, attempt {attempt + 1}/{max_retries}) "
                    f"after {wait_s:.1f}s"
                )
                time.sleep(wait_s)
                continue
            return resp

    t_start = time.monotonic()
    last_prog_ts = t_start
    print(f"📎 添付ファイルAPI補完を開始します (対象: {total} 件)", flush=True)
    logger.info(f"Starting missing attachment hydration via Notion API (total={total} blocks).")

    try:
        for idx, (node, b) in enumerate(targets, start=1):
            stats["checked_blocks"] += 1
            bid = _hyphen_uuid(str(b["id"]))
            btype = str(b.get("type") or "")
            node_title = str(getattr(node, "title", "") or "")
            att_label = str(b.get("_attachment_filename") or bid)
            try:
                r_blk = _get_with_transient_retry(
                    f"https://api.notion.com/v1/blocks/{bid}",
                    req_headers=headers,
                    timeout=20,
                    action_desc=f"Notion hydrate block({bid})",
                )
                if not r_blk.ok:
                    logger.warning(f"Failed to fetch block metadata for attachment {bid}: HTTP {r_blk.status_code}")
                    stats["failed"] += 1
                else:
                    blk_json = r_blk.json() or {}
                    api_type = str(blk_json.get("type") or btype)
                    media_obj = blk_json.get(api_type) if isinstance(blk_json.get(api_type), dict) else {}
                    s3_url = ""
                    if isinstance(media_obj.get("file"), dict):
                        s3_url = str(media_obj["file"].get("url") or "")
                    elif isinstance(media_obj.get("external"), dict):
                        s3_url = str(media_obj["external"].get("url") or "")
                    if not s3_url:
                        stats["failed"] += 1
                    else:
                        r_bin = _get_with_transient_retry(
                            s3_url,
                            timeout=60,
                            action_desc=f"Notion hydrate download({bid})",
                        )
                        if not r_bin.ok:
                            logger.warning(
                                f"Failed to download attachment {bid} (host={_safe_host(s3_url)}): HTTP {r_bin.status_code}"
                            )
                            stats["failed"] += 1
                        else:
                            b["_attachment_bytes"] = r_bin.content
                            b["_attachment_missing_in_zip"] = False
                            b.pop("_missing_attachment_warning", None)
                            b.pop("_missing_attachment_src", None)
                            fn = str(b.get("_attachment_filename") or os.path.basename(s3_url.split("?")[0]) or "attachment")
                            if btype in ("image", "file", "pdf", "video", "audio") and isinstance(b.get(btype), dict):
                                b[btype]["type"] = "file"
                                b[btype]["file"] = {"url": fn}
                            stats["hydrated"] += 1
            except Exception as e:
                logger.warning(f"Failed to hydrate attachment block {bid} via Notion API: {e}")
                stats["failed"] += 1

            now_ts = time.monotonic()
            if idx == total or idx % 10 == 0 or (now_ts - last_prog_ts >= 5.0):
                last_prog_ts = now_ts
                elapsed = now_ts - t_start
                pct = (idx / total) * 100.0
                print(
                    f"   ⏳ 添付補完進捗: {idx}/{total} ({pct:.1f}%) | "
                    f"成功={stats['hydrated']}, 失敗={stats['failed']} | 経過={elapsed:.1f}s | "
                    f"{node_title} / {att_label}",
                    flush=True,
                )
    finally:
        if use_session and sess_holder[0] is not None:
            try:
                sess_holder[0].close()
            except Exception:
                pass

    for node in touched_nodes:
        if hasattr(node, "missing_zip_attachments"):
            node.missing_zip_attachments = collect_missing_zip_attachments_from_blocks(node.blocks)

    elapsed_all = time.monotonic() - t_start
    print(
        f"✅ 添付ファイルAPI補完完了: 対象={total} 件, "
        f"成功={stats['hydrated']} 件, 失敗={stats['failed']} 件 (所要={elapsed_all:.1f}s)",
        flush=True,
    )
    return stats
