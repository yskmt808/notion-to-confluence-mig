"""
Step 1 (Notion HTML エクスポート ZIP 解析) の結果ツリーをキャッシュし、
同一 ZIP に対する複数回実行時に HTML/CSV パースをスキップするためのモジュール。
"""

from __future__ import annotations

import hashlib
import logging
import os
import pickle
import tempfile
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

STEP1_CACHE_VERSION = 1


def compute_zip_fingerprint(zip_paths: List[str]) -> List[Dict[str, Any]]:
    """対象 ZIP ファイル群の絶対パス・サイズ・更新時刻(ns)からなる指紋を返す。"""
    fp: List[Dict[str, Any]] = []
    for p in zip_paths:
        ap = os.path.abspath(p)
        st = os.stat(ap)
        fp.append({
            "path": ap,
            "size": int(st.st_size),
            "mtime_ns": int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))),
        })
    return fp


def default_step1_cache_path(zip_paths: List[str], enriched: bool = False) -> str:
    """ZIP ファイル群に対応するデフォルトの Step 1 キャッシュファイルパスを返す。"""
    abs_paths = [os.path.abspath(p) for p in zip_paths]
    key_str = "\n".join(abs_paths)
    digest = hashlib.sha1(key_str.encode("utf-8")).hexdigest()[:12]
    prefix = "step1_enriched_cache_" if enriched else "step1_cache_"
    hidden_prefix = f".notion_mig_{prefix}"
    first_dir = os.path.dirname(abs_paths[0]) if abs_paths else "."
    if first_dir and os.path.isdir(first_dir) and os.access(first_dir, os.W_OK):
        return os.path.join(first_dir, f"{hidden_prefix}{digest}.pkl")
    return os.path.join("reports", f"{prefix}{digest}.pkl")


def load_step1_cache_payload(cache_path: str, zip_paths: List[str]) -> Optional[Dict[str, Any]]:
    """キャッシュが存在し ZIP の指紋と一致する場合にペイロード辞書を返す。"""
    if not cache_path or not os.path.exists(cache_path):
        return None
    try:
        current_fp = compute_zip_fingerprint(zip_paths)
        with open(cache_path, "rb") as f:
            payload = pickle.load(f)
        if not isinstance(payload, dict):
            return None
        if payload.get("version") != STEP1_CACHE_VERSION:
            logger.info(f"Step 1 cache version mismatch ({payload.get('version')}); re-extracting.")
            return None
        if payload.get("zip_fingerprint") != current_fp:
            logger.info("Step 1 cache invalidated because ZIP files changed; re-extracting.")
            return None
        if payload.get("tree") is None:
            return None
        return payload
    except Exception as e:
        logger.warning(f"Failed to load Step 1 cache from {cache_path}: {e}")
        return None


def load_step1_cache(cache_path: str, zip_paths: List[str]) -> Optional[Any]:
    """キャッシュが存在し ZIP の指紋と一致する場合に保存済み PageNode ツリーを返す。"""
    payload = load_step1_cache_payload(cache_path, zip_paths)
    return payload.get("tree") if payload else None


def save_step1_cache(
    cache_path: str,
    zip_paths: List[str],
    tree: Any,
    enriched: bool = False,
    enrich_summary: Optional[Dict[str, Any]] = None,
    workspace_users: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """PageNode ツリー（および任意の API 補完結果）と ZIP 指紋をアトミックにキャッシュファイルへ保存する。"""
    if not cache_path or tree is None:
        return False
    try:
        fp = compute_zip_fingerprint(zip_paths)
        parent = os.path.dirname(os.path.abspath(cache_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload = {
            "version": STEP1_CACHE_VERSION,
            "zip_fingerprint": fp,
            "tree": tree,
            "enriched": bool(enriched),
            "enrich_summary": enrich_summary,
            "workspace_users": workspace_users,
        }
        fd, tmp_path = tempfile.mkstemp(prefix=".step1_cache_", suffix=".tmp", dir=parent or ".")
        try:
            with os.fdopen(fd, "wb") as f:
                pickle.dump(payload, f, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp_path, cache_path)
            return True
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            raise
    except Exception as e:
        logger.debug(f"Could not save Step 1 cache to {cache_path}: {e}")
        return False
