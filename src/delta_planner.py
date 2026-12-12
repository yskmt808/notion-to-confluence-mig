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
import tempfile
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

from src.extractor import is_empty_database_row, normalize_notion_id

logger = logging.getLogger(__name__)

SNAPSHOT_VERSION = 1


def _strip_ephemeral_for_hash(obj: Any) -> Any:
    """ハッシュ計算用に一時バイナリ・ランタイム専用キーを除外した正規化構造を返す。"""
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k in sorted(obj.keys()):
            ks = str(k)
            if ks in (
                "_attachment_bytes",
                "_local_bytes",
                "_attachment_zip_path",
                "_attachment_uploaded",
            ):
                continue
            out[ks] = _strip_ephemeral_for_hash(obj[k])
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
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".snapshot_", suffix=".tmp", dir=parent or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")))
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise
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

    # 既存エントリ一覧を取得し、行タイトル -> entry_index (0-based) マップを作成
    entries = client.get_database_entries(db_conf_id, expected_count=0, timeout_sec=5) or []
    title_to_entry_idx: Dict[str, int] = {}
    for idx, ent in enumerate(entries):
        vals = ent.get("values") if isinstance(ent, dict) else None
        if not isinstance(vals, dict):
            continue
        for v in vals.values():
            if isinstance(v, dict):
                txt = str(v.get("value") or v.get("title") or "").strip()
            elif isinstance(v, str):
                txt = v.strip()
            else:
                txt = ""
            if txt and txt not in title_to_entry_idx:
                title_to_entry_idx[txt] = idx
                break

    # converter で最新の全行CSVを生成し、<data> セクションから行ごとのCSV値を取得
    full_csv = converter.generate_database_csv(
        db_node,
        child_link_map or {},
        use_text_title=use_text_title,
        add_hidden_link_col=add_hidden_link_col,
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
        e_idx = title_to_entry_idx.get(rtitle)
        if e_idx is None and prev_title:
            e_idx = title_to_entry_idx.get(prev_title)
        if e_idx is None:
            return False, {"reason": f"entry_index_not_found_for_update:{rtitle}"}
        ops_lines.append(f"update,{e_idx},{csv_line}")
        updated_cnt += 1

    # 削除は entry_index 降順で指定
    del_indices: List[int] = []
    for rid in row_delta.deleted_row_ids:
        prev_title = ((prev_snapshot_rows or {}).get(rid) or {}).get("title", "").strip()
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

    return True, {"added": added_cnt, "updated": updated_cnt, "deleted": deleted_cnt}
