"""
Step 1 (Notion HTML エクスポート ZIP 解析) の結果ツリーをキャッシュし、
同一 ZIP に対する複数回実行時に HTML/CSV パースをスキップするためのモジュール。
"""

from __future__ import annotations

import gc
import hashlib
import logging
import os
import pickle
import tempfile
from typing import Any, Dict, List, Optional

from src.atomic_io import replace_file_with_retry

logger = logging.getLogger(__name__)

STEP1_CACHE_VERSION = 1
_PARSER_SOURCE_FILES = ("html_extractor.py", "extractor.py")


def compute_parser_fingerprint() -> str:
    """Step 1 でパース結果ツリーを生成するパーサー群の内容ハッシュを返す。"""
    src_dir = os.path.dirname(os.path.abspath(__file__))
    h = hashlib.sha1()
    for fname in _PARSER_SOURCE_FILES:
        fpath = os.path.join(src_dir, fname)
        h.update(fname.encode("utf-8"))
        h.update(b"\0")
        try:
            with open(fpath, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
        except OSError:
            h.update(b"missing")
        h.update(b"\0")
    return h.hexdigest()[:16]


def normalize_subtree_scope(subtree_queries: Optional[List[str]]) -> Optional[List[str]]:
    """サブツリー指定リストをキャッシュキー用の正規化済みソートリストへ変換する（未指定時は None）。"""
    if not subtree_queries:
        return None
    norm_items: List[str] = []
    seen = set()
    for q in subtree_queries:
        s = str(q or "").strip()
        if not s:
            continue
        hex_only = s.replace("-", "").lower()
        key = hex_only if (len(hex_only) == 32 and all(c in "0123456789abcdef" for c in hex_only)) else s
        if key not in seen:
            seen.add(key)
            norm_items.append(key)
    if not norm_items:
        return None
    norm_items.sort()
    return norm_items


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


def default_step1_cache_path(
    zip_paths: List[str],
    enriched: bool = False,
    subtree_scope: Optional[List[str]] = None,
    exclude_child_subtrees: bool = False,
    skip_row_query: bool = False,
) -> str:
    """ZIP ファイル群に対応するデフォルトの Step 1 キャッシュファイルパスを返す。"""
    abs_paths = [os.path.abspath(p) for p in zip_paths]
    key_str = "\n".join(abs_paths)
    digest = hashlib.sha1(key_str.encode("utf-8")).hexdigest()[:12]
    scope_suffix = ""
    if enriched and (subtree_scope or exclude_child_subtrees or skip_row_query):
        scope_parts = list(subtree_scope or [])
        if exclude_child_subtrees:
            scope_parts.append("__exclude_child_subtrees__")
        if skip_row_query:
            scope_parts.append("__skip_row_query__")
        scope_digest = hashlib.sha1("\n".join(scope_parts).encode("utf-8")).hexdigest()[:8]
        scope_suffix = f"_{scope_digest}"
    prefix = "step1_enriched_cache_" if enriched else "step1_cache_"
    hidden_prefix = f".notion_mig_{prefix}"
    first_dir = os.path.dirname(abs_paths[0]) if abs_paths else "."
    if first_dir and os.path.isdir(first_dir) and os.access(first_dir, os.W_OK):
        return os.path.join(first_dir, f"{hidden_prefix}{digest}{scope_suffix}.pkl")
    return os.path.join("reports", f"{prefix}{digest}{scope_suffix}.pkl")


def load_step1_cache_payload(
    cache_path: str,
    zip_paths: List[str],
    expected_subtree_scope: Optional[List[str]] = None,
    expected_exclude_child_subtrees: bool = False,
    check_subtree_scope: bool = False,
    expected_skip_row_query: bool = False,
) -> Optional[Dict[str, Any]]:
    """キャッシュが存在し ZIP の指紋と一致する場合にペイロード辞書を返す。"""
    if not cache_path or not os.path.exists(cache_path):
        return None
    try:
        current_fp = compute_zip_fingerprint(zip_paths)
        was_gc = gc.isenabled()
        if was_gc:
            gc.disable()
        try:
            with open(cache_path, "rb", buffering=1024 * 1024) as f:
                payload = pickle.load(f)
        finally:
            if was_gc:
                gc.enable()
        if not isinstance(payload, dict):
            return None
        if payload.get("version") != STEP1_CACHE_VERSION:
            logger.info(f"Step 1 cache version mismatch ({payload.get('version')}); re-extracting.")
            return None
        if payload.get("parser_fingerprint") != compute_parser_fingerprint():
            logger.info("Step 1 cache invalidated because parser code changed; re-extracting.")
            return None
        if payload.get("zip_fingerprint") != current_fp:
            logger.info("Step 1 cache invalidated because ZIP files changed; re-extracting.")
            return None
        if payload.get("tree") is None:
            return None
        if check_subtree_scope:
            cached_scope = payload.get("subtree_scope")
            cached_excl = bool(payload.get("exclude_child_subtrees", False))
            # cached_scope is None (全体キャッシュ) は任意のサブツリー指定を満たす。
            # サブツリー限定キャッシュは同一スコープ指定時のみ再利用する。
            if cached_scope is not None and cached_scope != expected_subtree_scope:
                logger.info(
                    f"Step 1 enriched cache subtree scope mismatch "
                    f"(cached={cached_scope}, requested={expected_subtree_scope}); re-enriching."
                )
                return None
            # 子サブツリー除外済みキャッシュは、除外なし実行では再利用不可
            if cached_excl and not expected_exclude_child_subtrees:
                logger.info(
                    "Step 1 enriched cache was pruned with --exclude-child-subtrees; re-enriching full subtree."
                )
                return None
            # --enrich-skip-row-query キャッシュは通常の完全補完実行では再利用不可
            cached_skip_row = bool(
                payload.get("skip_row_query")
                or ((payload.get("enrich_summary") or {}).get("skip_row_query") if isinstance(payload.get("enrich_summary"), dict) else False)
            )
            if cached_skip_row and not expected_skip_row_query:
                logger.info(
                    "Step 1 enriched cache was created with --enrich-skip-row-query; re-enriching with full row query."
                )
                return None
        tree_obj = payload.get("tree")
        if tree_obj is not None and getattr(tree_obj, "id", None) == "multi_block_root_page":
            setattr(tree_obj, "_is_virtual_container", True)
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
    subtree_scope: Optional[List[str]] = None,
    exclude_child_subtrees: bool = False,
    skip_row_query: bool = False,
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
            "parser_fingerprint": compute_parser_fingerprint(),
            "zip_fingerprint": fp,
            "tree": tree,
            "enriched": bool(enriched),
            "enrich_summary": enrich_summary,
            "workspace_users": workspace_users,
            "subtree_scope": list(subtree_scope) if subtree_scope else None,
            "exclude_child_subtrees": bool(exclude_child_subtrees),
            "skip_row_query": bool(skip_row_query),
        }
        fd, tmp_path = tempfile.mkstemp(prefix=".step1_cache_", suffix=".tmp", dir=parent or ".")
        try:
            was_gc = gc.isenabled()
            if was_gc:
                gc.disable()
            try:
                with os.fdopen(fd, "wb", buffering=4 * 1024 * 1024) as f:
                    pickle.dump(payload, f, protocol=pickle.HIGHEST_PROTOCOL)
            finally:
                if was_gc:
                    gc.enable()
            expected_size = os.path.getsize(tmp_path)
            replace_file_with_retry(
                tmp_path,
                cache_path,
                verify_dst_fn=lambda dst: expected_size > 0 and os.path.getsize(dst) == expected_size,
            )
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
