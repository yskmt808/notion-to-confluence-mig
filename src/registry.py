"""
複数回実行（分割移行）を跨ぐリンク・DBビュー連結および未解決参照の事後自動更新のための
双方向移行レジストリ管理モジュール (SPECIFICATION.md 7.2)。
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import tempfile
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


def normalize_notion_id(raw_id: Optional[str]) -> str:
    """Notion UUID をハイフンなし32桁小文字hexへ正規化する。"""
    if not raw_id:
        return ""
    return str(raw_id).replace("-", "").strip().lower()


def empty_registry() -> Dict[str, Any]:
    """空のレジストリデータ構造を返す。"""
    return {
        "version": 1,
        "updated_at": "",
        "nodes": {},
        "unresolved_references": [],
        "resolved_references": [],
    }


def _normalize_node_entry(nid: str, info: Dict[str, Any], default_space_key: str = "") -> Dict[str, Any]:
    norm_id = normalize_notion_id(info.get("notion_id") or nid)
    title = str(info.get("title") or "")
    raw_title = str(info.get("raw_title") or title)
    conf_id = str(info.get("confluence_id")) if info.get("confluence_id") is not None else ""
    entry: Dict[str, Any] = {
        "notion_id": norm_id or str(nid),
        "raw_title": raw_title,
        "title": title,
        "confluence_id": conf_id,
        "space_key": str(info.get("space_key") or default_space_key or ""),
        "url": str(info.get("url") or ""),
        "node_type": str(info.get("node_type") or "page"),
    }
    if isinstance(info.get("views"), dict):
        entry["views"] = dict(info["views"])
    if isinstance(info.get("views_info"), list):
        entry["views_info"] = list(info["views_info"])
    if info.get("aggregated_page_title"):
        entry["aggregated_page_title"] = info["aggregated_page_title"]
    if info.get("aggregated_anchor"):
        entry["aggregated_anchor"] = info["aggregated_anchor"]
    return entry


def load_registry_file(path: str, default_space_key: str = "") -> Dict[str, Any]:
    """レジストリJSONまたは migration_result.json を読み込み、正規化済みレジストリ辞書を返す。"""
    reg = empty_registry()
    if not path or not os.path.exists(path):
        return reg

    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        return reg

    space_key = str(data.get("space_key") or default_space_key or "")
    raw_nodes = data.get("nodes")
    if not isinstance(raw_nodes, dict):
        raw_nodes = data.get("mapping") if isinstance(data.get("mapping"), dict) else data

    if isinstance(raw_nodes, dict):
        for nid, ninfo in raw_nodes.items():
            if not isinstance(ninfo, dict):
                continue
            if ninfo.get("confluence_id") is None and not ninfo.get("url"):
                continue
            entry = _normalize_node_entry(str(nid), ninfo, default_space_key=space_key)
            key = entry["notion_id"] or str(nid)
            reg["nodes"][key] = entry

    if isinstance(data.get("unresolved_references"), list):
        reg["unresolved_references"] = [
            dict(item) for item in data["unresolved_references"] if isinstance(item, dict)
        ]
    if isinstance(data.get("resolved_references"), list):
        reg["resolved_references"] = [
            dict(item) for item in data["resolved_references"] if isinstance(item, dict)
        ]
    if data.get("updated_at"):
        reg["updated_at"] = str(data["updated_at"])
    return reg


def load_external_registry_maps(
    paths: List[str], default_space_key: str = ""
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """複数のレジストリ/結果ファイルを読み込み、(external_migration_map, unresolved_references) を返す。"""
    ext_map: Dict[str, Dict[str, Any]] = {}
    unresolved: List[Dict[str, Any]] = []
    seen_ref_ids = set()

    for p in paths:
        if not p:
            continue
        if not os.path.exists(p):
            logger.warning(f"Registry / link-registry file not found: {p}")
            continue
        try:
            reg = load_registry_file(p, default_space_key=default_space_key)
            for nid, entry in reg["nodes"].items():
                norm_id = normalize_notion_id(nid)
                ext_map[nid] = entry
                if norm_id and norm_id != nid:
                    ext_map[norm_id] = entry
            for ref in reg["unresolved_references"]:
                ref_id = ref.get("id") or ref.get("marker_id")
                if ref_id and ref_id in seen_ref_ids:
                    continue
                if ref_id:
                    seen_ref_ids.add(ref_id)
                unresolved.append(ref)
        except Exception as e:
            logger.warning(f"Failed to load registry file {p}: {e}")

    return ext_map, unresolved


def save_registry_file(path: str, registry_data: Dict[str, Any]) -> None:
    """レジストリJSONを親ディレクトリ作成・アトミック書き込みで保存する。"""
    if not path:
        return
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)

    payload = {
        "version": 1,
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "nodes": registry_data.get("nodes", {}),
        "unresolved_references": registry_data.get("unresolved_references", []),
        "resolved_references": registry_data.get("resolved_references", []),
    }

    fd, tmp_path = tempfile.mkstemp(prefix=".registry_", suffix=".tmp", dir=parent or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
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


def merge_nodes_into_registry(
    registry_data: Dict[str, Any],
    migration_map: Dict[str, Dict[str, Any]],
    space_key: str = "",
    raw_titles_by_id: Optional[Dict[str, str]] = None,
    external_updates: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """今回の移行結果および外部DBビュー更新をレジストリの nodes へマージする。"""
    nodes = registry_data.setdefault("nodes", {})
    raw_map = raw_titles_by_id or {}

    def _merge_one(nid: str, info: Dict[str, Any]) -> None:
        if not isinstance(info, dict) or not info.get("confluence_id"):
            return
        norm_id = normalize_notion_id(nid)
        key = norm_id or str(nid)
        raw_t = info.get("raw_title") or raw_map.get(nid) or raw_map.get(norm_id) or info.get("title") or ""
        merged = dict(info)
        merged["raw_title"] = raw_t
        if not merged.get("space_key") and space_key:
            merged["space_key"] = space_key
        nodes[key] = _normalize_node_entry(key, merged, default_space_key=space_key)

    if external_updates:
        for nid, info in external_updates.items():
            _merge_one(nid, info)
    for nid, info in migration_map.items():
        _merge_one(nid, info)

    return registry_data
