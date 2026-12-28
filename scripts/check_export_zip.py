#!/usr/bin/env python3
"""
Notion エクスポート ZIP の正常性・欠損チェッカー。

ローカル解析のみ（API 呼び出し不要）で以下を検査する:
1. ZIP アーカイブ健全性（開閉・内包バンドルZIP・任意 --crc・0バイト/極小ファイル・NFC/NFD・長大パス）
2. DB CSV ↔ レコード詳細 HTML の突合（HTML欠損行数・一部欠損パターン）
3. ZIP内参照の閉包チェック（child_page HTML 欠損・未解決外部ページ/DB、任意 --registry で他グループ既知分を除外）
4. ZIP 未収録添付ファイル（_missing_in_zip / _missing_attachment_warning）

さらに --check-notion-api 指定時は、レコード数が閾値（既定: 20件）以上の DB に絞って
軽量な 2 段階 Notion API 検査を実行する（api-enrich の --enrich-skip-row-query は変更不要）:
- レベル1: POST /v1/databases/{id}/query で API 側総件数・行ID集合と ZIP CSV を突合
- レベル2: ZIP に詳細 HTML がない行を少数サンプリング（既定: 5件）し、
           GET /v1/blocks/{row_id}/children?page_size=1 で本文ブロック有無を確定確認
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
import unicodedata
import zipfile
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import requests

# repo ルートを import パスに追加
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.extractor import (  # noqa: E402
    collect_unresolved_external_dbs_from_blocks,
    extract_subtrees_container,
    get_node_missing_zip_attachments,
    get_node_unresolved_external_pages,
    mark_unresolved_external_references,
    normalize_notion_id,
)
from src.html_extractor import (  # noqa: E402
    HtmlZipExtractor,
    MultiZipExtractor,
    _list_bundle_inner_zips,
    close_cached_zip_handles,
    expand_bundle_zips,
    extract_uuids,
    is_notion_page_html_filename,
)
from src.registry import load_registry_file  # noqa: E402

NOTION_API_VERSION = "2022-06-28"
DEFAULT_API_ROW_THRESHOLD = 20
DEFAULT_API_SAMPLE_SIZE = 5
DEFAULT_API_MAX_PAGES_PER_DB = 50
TINY_HTML_BYTES = 80
LONG_PATH_CHARS = 240

_UUID_32_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def format_notion_uuid(raw_id: str) -> Optional[str]:
    norm = normalize_notion_id(raw_id)
    if not norm or not _UUID_32_RE.match(norm):
        return None
    return f"{norm[:8]}-{norm[8:12]}-{norm[12:16]}-{norm[16:20]}-{norm[20:]}"


def resolve_zip_paths(zip_args: List[str], zip_dir: Optional[str]) -> List[str]:
    paths: List[str] = []
    for p in zip_args or []:
        if p:
            paths.append(os.path.abspath(p))
    if zip_dir:
        d = os.path.abspath(zip_dir)
        if not os.path.isdir(d):
            raise FileNotFoundError(f"ZIPディレクトリが見つかりません: {d}")
        for entry in sorted(os.listdir(d)):
            if entry.lower().endswith(".zip") and not entry.startswith("."):
                paths.append(os.path.join(d, entry))
    # 重複除去（順序維持）
    seen: Set[str] = set()
    uniq: List[str] = []
    for p in paths:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def check_zip_archives(zip_paths: List[str], verify_crc: bool = False) -> Dict[str, Any]:
    """ZIP ファイル群自体の健全性（破損・0バイト・極小HTML・NFC/NFD・長大パス）を検査する。"""
    report: Dict[str, Any] = {
        "zip_count": len(zip_paths),
        "expanded_zip_paths": [],
        "corrupt_zips": [],
        "crc_errors": [],
        "zero_byte_html": [],
        "zero_byte_csv": [],
        "tiny_html": [],
        "nfd_entries_count": 0,
        "long_path_entries": [],
        "total_entries": 0,
        "html_count": 0,
        "csv_count": 0,
    }

    try:
        expanded = expand_bundle_zips(zip_paths)
    except Exception as exc:
        report["corrupt_zips"].append({"path": ",".join(zip_paths), "error": str(exc)})
        return report

    report["expanded_zip_paths"] = expanded

    for zp in expanded:
        try:
            with zipfile.ZipFile(zp, "r") as zf:
                inner_zips = _list_bundle_inner_zips(zf)
                if inner_zips:
                    # 通常は expand_bundle_zips で展開済みだが念のため記録
                    report["total_entries"] += len(inner_zips)
                if verify_crc:
                    bad = zf.testzip()
                    if bad is not None:
                        report["crc_errors"].append({"zip": os.path.basename(zp), "entry": bad})
                for info in zf.infolist():
                    name = info.filename.replace("\\", "/")
                    if not name or name.endswith("/") or name.startswith("__MACOSX/"):
                        continue
                    report["total_entries"] += 1
                    if name != unicodedata.normalize("NFC", name):
                        report["nfd_entries_count"] += 1
                    if len(name) >= LONG_PATH_CHARS:
                        report["long_path_entries"].append(name)
                    lower = name.lower()
                    if lower.endswith(".html") or lower.endswith(".htm"):
                        report["html_count"] += 1
                        if info.file_size == 0:
                            report["zero_byte_html"].append(name)
                        elif info.file_size < TINY_HTML_BYTES:
                            report["tiny_html"].append({"entry": name, "size": info.file_size})
                    elif lower.endswith(".csv"):
                        report["csv_count"] += 1
                        if info.file_size == 0:
                            report["zero_byte_csv"].append(name)
        except Exception as exc:
            report["corrupt_zips"].append({"path": zp, "error": str(exc)})

    return report


def _load_registry_known_sets(registry_path: str) -> Tuple[Set[str], Set[str], Set[str], Set[str]]:
    reg = load_registry_file(registry_path)
    nodes = reg.get("nodes") or {}
    known_node_ids: Set[str] = set()
    known_node_titles: Set[str] = set()
    known_db_ids: Set[str] = set()
    known_db_titles: Set[str] = set()
    for mid, minfo in nodes.items():
        if not isinstance(minfo, dict):
            continue
        nid = normalize_notion_id(minfo.get("notion_id") or mid)
        title = str(minfo.get("title") or "").strip()
        ntype = str(minfo.get("node_type") or "")
        if nid:
            known_node_ids.add(nid)
        if title:
            known_node_titles.add(title)
        if ntype == "database":
            if nid:
                known_db_ids.add(nid)
            if title:
                known_db_titles.add(title)
    return known_node_ids, known_node_titles, known_db_ids, known_db_titles


def analyze_extracted_tree(
    root_node: Any,
    registry_path: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """PageNode ツリーから DB 詳細HTML欠損・未解決参照・ZIP未収録添付を集計する。"""
    if registry_path:
        k_ids, k_titles, k_db_ids, k_db_titles = _load_registry_known_sets(registry_path)
        mark_unresolved_external_references(
            root_node,
            extra_known_node_ids=k_ids,
            extra_known_node_titles=k_titles,
            extra_known_db_ids=k_db_ids,
            extra_known_db_titles=k_db_titles,
        )

    db_stats: List[Dict[str, Any]] = []
    missing_child_pages: List[Dict[str, Any]] = []
    unresolved_page_refs: List[Dict[str, Any]] = []
    unresolved_db_refs: List[Dict[str, Any]] = []
    missing_attachments: List[Dict[str, Any]] = []
    total_pages = 0
    total_rows = 0

    def _walk(node: Any, parent_path: str = "") -> None:
        nonlocal total_pages, total_rows
        if node is None:
            return
        if getattr(node, "_is_virtual_container", False):
            for ch in (getattr(node, "children", None) or []):
                _walk(ch, parent_path)
            return

        ntype = str(getattr(node, "node_type", "page") or "page")
        nid = str(getattr(node, "id", "") or "")
        title = str(getattr(node, "title", "") or "(無題)")
        cur_path = f"{parent_path} / {title}" if parent_path else title
        children = getattr(node, "children", None) or []

        if ntype == "database":
            row_ids: List[str] = []
            with_html = 0
            without_html_rows: List[Dict[str, str]] = []
            for ch in children:
                if getattr(ch, "node_type", "") == "database_row":
                    total_rows += 1
                    rid = str(getattr(ch, "id", "") or "")
                    rnorm = normalize_notion_id(rid)
                    if rnorm:
                        row_ids.append(rnorm)
                    if getattr(ch, "_source_html_path", None) or getattr(ch, "_api_backfilled", False):
                        with_html += 1
                    else:
                        without_html_rows.append({
                            "id": rid,
                            "norm_id": rnorm,
                            "title": str(getattr(ch, "title", "") or "(無題)"),
                        })
            row_total = with_html + len(without_html_rows)
            partial_html = 0 < with_html < row_total
            db_stats.append({
                "db_id": nid,
                "norm_id": normalize_notion_id(nid),
                "title": title,
                "path": cur_path,
                "total_rows": row_total,
                "with_html_rows": with_html,
                "without_html_rows": len(without_html_rows),
                "partial_html": partial_html,
                "row_norm_ids": row_ids,
                "sample_candidate_rows": without_html_rows,
            })
        elif ntype == "page":
            total_pages += 1

        # 未解決ページ参照（child_page はエクスポート欠損サインとして分離）
        for ref in get_node_unresolved_external_pages(node):
            entry = {
                "source_id": nid,
                "source_title": title,
                "source_path": cur_path,
                "target_id": ref.get("target_id") or "",
                "target_title": ref.get("title") or "",
                "kind": ref.get("kind") or ref.get("type") or "",
            }
            if entry["kind"] == "child_page":
                missing_child_pages.append(entry)
            else:
                unresolved_page_refs.append(entry)

        # 未解決DB参照
        blocks = getattr(node, "blocks", None) or []
        if blocks:
            for dref in collect_unresolved_external_dbs_from_blocks(blocks):
                unresolved_db_refs.append({
                    "source_id": nid,
                    "source_title": title,
                    "source_path": cur_path,
                    "target_id": dref.get("target_id") or "",
                    "target_title": dref.get("title") or "",
                    "kind": dref.get("kind") or dref.get("type") or "",
                })

        # ZIP未収録添付ファイル
        for miss in get_node_missing_zip_attachments(node):
            missing_attachments.append({
                "source_id": nid,
                "source_title": title,
                "source_path": cur_path,
                "filename": miss.get("filename") or "",
                "type": miss.get("type") or "",
            })

        for ch in children:
            _walk(ch, cur_path)

    _walk(root_node)

    summary = {
        "total_pages": total_pages,
        "total_databases": len(db_stats),
        "total_db_rows": total_rows,
        "missing_child_pages": missing_child_pages,
        "unresolved_page_refs": unresolved_page_refs,
        "unresolved_db_refs": unresolved_db_refs,
        "missing_attachments": missing_attachments,
        "partial_html_dbs_count": sum(1 for d in db_stats if d["partial_html"]),
    }
    return db_stats, summary


class LightweightNotionChecker:
    """閾値超えDB向けの軽量 Notion API チェッカー（レベル1: /query 件数・ID突合、レベル2: 欠損HTML行の本文有無サンプリング）。"""

    def __init__(
        self,
        token: str,
        rate_limit: float = 3.0,
        timeout: int = 30,
        max_retries: int = 3,
        session: Optional[requests.Session] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        self.token = token
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_API_VERSION,
            "Content-Type": "application/json",
        }
        self.min_interval = (1.0 / rate_limit) if rate_limit > 0 else 0.0
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = session or requests.Session()
        self.sleep_fn = sleep_fn
        self._last_req_ts = 0.0

    def _throttle(self) -> None:
        if self.min_interval <= 0:
            return
        now = time.monotonic()
        wait = self.min_interval - (now - self._last_req_ts)
        if wait > 0:
            self.sleep_fn(wait)
        self._last_req_ts = time.monotonic()

    def _request(self, method: str, url: str, json_body: Optional[Dict[str, Any]] = None) -> requests.Response:
        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            self._throttle()
            try:
                resp = self.session.request(
                    method,
                    url,
                    headers=self.headers,
                    json=json_body,
                    timeout=self.timeout,
                )
                if resp.status_code == 429 and attempt < self.max_retries:
                    retry_after = resp.headers.get("Retry-After")
                    wait_s = float(retry_after) if retry_after and retry_after.replace(".", "", 1).isdigit() else (1.5 * (attempt + 1))
                    self.sleep_fn(wait_s)
                    continue
                if resp.status_code in (500, 502, 503, 504) and attempt < self.max_retries:
                    self.sleep_fn(1.5 * (attempt + 1))
                    continue
                return resp
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    self.sleep_fn(1.5 * (attempt + 1))
                    continue
                raise
        raise last_exc or RuntimeError("Notion API request failed")

    def query_database_row_ids(
        self,
        db_id: str,
        max_pages: int = DEFAULT_API_MAX_PAGES_PER_DB,
    ) -> Dict[str, Any]:
        """POST /v1/databases/{id}/query で行ID集合と件数のみを軽量取得する。"""
        fmt_id = format_notion_uuid(db_id)
        if not fmt_id:
            return {"status": "skipped_invalid_id", "row_ids": set(), "truncated": False, "pages_fetched": 0}

        url = f"https://api.notion.com/v1/databases/{fmt_id}/query"
        row_ids: Set[str] = set()
        cursor: Optional[str] = None
        pages_fetched = 0
        truncated = False

        while True:
            payload: Dict[str, Any] = {"page_size": 100}
            if cursor:
                payload["start_cursor"] = cursor
            resp = self._request("POST", url, json_body=payload)
            if resp.status_code in (403, 404):
                return {
                    "status": "skipped_inaccessible",
                    "http_status": resp.status_code,
                    "row_ids": set(),
                    "truncated": False,
                    "pages_fetched": pages_fetched,
                }
            if resp.status_code != 200:
                return {
                    "status": "error",
                    "http_status": resp.status_code,
                    "error": resp.text[:300],
                    "row_ids": row_ids,
                    "truncated": True,
                    "pages_fetched": pages_fetched,
                }
            data = resp.json()
            pages_fetched += 1
            for item in (data.get("results") or []):
                if isinstance(item, dict) and item.get("id"):
                    rn = normalize_notion_id(item["id"])
                    if rn:
                        row_ids.add(rn)
            if not data.get("has_more"):
                break
            cursor = data.get("next_cursor")
            if not cursor:
                break
            if max_pages > 0 and pages_fetched >= max_pages:
                truncated = True
                break

        return {
            "status": "ok",
            "row_ids": row_ids,
            "truncated": truncated,
            "pages_fetched": pages_fetched,
        }

    def check_row_has_body(self, row_id: str) -> Dict[str, Any]:
        """GET /v1/blocks/{row_id}/children?page_size=1 で本文ブロック有無のみを確認する。"""
        fmt_id = format_notion_uuid(row_id)
        if not fmt_id:
            return {"status": "skipped_invalid_id", "has_body": False}
        url = f"https://api.notion.com/v1/blocks/{fmt_id}/children?page_size=1"
        resp = self._request("GET", url)
        if resp.status_code in (403, 404):
            return {"status": "skipped_inaccessible", "http_status": resp.status_code, "has_body": False}
        if resp.status_code != 200:
            return {"status": "error", "http_status": resp.status_code, "error": resp.text[:200], "has_body": False}
        data = resp.json()
        has_body = len(data.get("results") or []) > 0
        return {"status": "ok", "has_body": has_body}


def run_api_checks_on_dbs(
    db_stats: List[Dict[str, Any]],
    checker: LightweightNotionChecker,
    row_threshold: int = DEFAULT_API_ROW_THRESHOLD,
    sample_size: int = DEFAULT_API_SAMPLE_SIZE,
    max_pages_per_db: int = DEFAULT_API_MAX_PAGES_PER_DB,
    show_progress: bool = False,
) -> Dict[str, Any]:
    """レコード数が row_threshold 以上の DB を対象にレベル1・レベル2の軽量 API 検査を実行する。"""
    checked_dbs = 0
    skipped_dbs = 0
    error_dbs = 0
    row_count_mismatch_dbs: List[Dict[str, Any]] = []
    confirmed_missing_html_dbs: List[Dict[str, Any]] = []

    target_dbs = [d for d in db_stats if d["total_rows"] >= row_threshold]
    target_total = len(target_dbs)
    target_idx = 0
    start_ts = time.monotonic()
    if show_progress:
        print(
            f"🔎 Notion API 検査開始: 対象 {target_total}/{len(db_stats)} DB "
            f"(閾値>={row_threshold}行, サンプル<={sample_size}件)",
            flush=True,
        )

    for db in db_stats:
        if db["total_rows"] < row_threshold:
            db["api_check"] = {"status": "below_threshold"}
            continue

        target_idx += 1
        db_t0 = time.monotonic()
        if show_progress:
            print(
                f"  [{target_idx}/{target_total}] {db['title']} "
                f"(ZIP={db['total_rows']}行, HTMLなし={db['without_html_rows']}行) ...",
                end=" ",
                flush=True,
            )

        # レベル1: /query で総件数と ID 集合を突合
        qres = checker.query_database_row_ids(db["db_id"], max_pages=max_pages_per_db)
        api_entry: Dict[str, Any] = {
            "status": qres["status"],
            "http_status": qres.get("http_status"),
            "pages_fetched": qres.get("pages_fetched", 0),
            "truncated": bool(qres.get("truncated")),
            "api_row_count": len(qres.get("row_ids") or set()),
            "missing_in_zip_count": 0,
            "missing_in_zip_sample": [],
            "extra_in_zip_count": 0,
            "sampled_missing_html": 0,
            "confirmed_missing_html_rows": [],
        }

        if qres["status"] == "skipped_inaccessible" or qres["status"] == "skipped_invalid_id":
            skipped_dbs += 1
            db["api_check"] = api_entry
            if show_progress:
                reason = f"HTTP {qres.get('http_status')}" if qres.get("http_status") else qres["status"]
                print(f"SKIP ({reason})", flush=True)
            continue
        if qres["status"] == "error":
            error_dbs += 1
            api_entry["error"] = qres.get("error", "")
            db["api_check"] = api_entry
            if show_progress:
                print(f"ERROR (HTTP {qres.get('http_status')})", flush=True)
            continue

        checked_dbs += 1
        api_ids: Set[str] = qres["row_ids"]
        all_zip_ids: Set[str] = set(db.get("row_norm_ids") or [])
        zip_real_uuid_ids: Set[str] = {rid for rid in all_zip_ids if _UUID_32_RE.match(rid)}
        synthetic_row_count = max(0, int(db["total_rows"]) - len(zip_real_uuid_ids))
        missing_in_zip = sorted(api_ids - zip_real_uuid_ids)
        extra_in_zip = sorted(zip_real_uuid_ids - api_ids) if not qres.get("truncated") else []
        truly_missing_rows = max(0, len(api_ids) - int(db["total_rows"]), len(missing_in_zip) - synthetic_row_count)

        api_entry["synthetic_row_count"] = synthetic_row_count
        api_entry["zip_real_uuid_count"] = len(zip_real_uuid_ids)
        api_entry["unmatched_api_uuid_count"] = len(missing_in_zip)
        api_entry["missing_in_zip_count"] = truly_missing_rows
        api_entry["missing_in_zip_sample"] = missing_in_zip[:10]
        api_entry["extra_in_zip_count"] = len(extra_in_zip)

        if truly_missing_rows > 0:
            row_count_mismatch_dbs.append({
                "db_id": db["db_id"],
                "title": db["title"],
                "path": db["path"],
                "zip_rows": db["total_rows"],
                "api_rows": len(api_ids),
                "synthetic_rows": synthetic_row_count,
                "unmatched_api_uuid_count": len(missing_in_zip),
                "missing_in_zip_count": truly_missing_rows,
                "truncated": bool(qres.get("truncated")),
            })

        # レベル2: 詳細 HTML がない（仮ID / ZIP側未一致の）行がある DB だけ、
        # 実 UUID (missing_in_zip) を少数サンプリングして Notion API 上の本文ブロック有無を確認
        sample_candidates: List[Tuple[str, str]] = []
        seen_cand_ids: Set[str] = set()
        for c in (db.get("sample_candidate_rows") or []):
            cid = str(c.get("id") or "")
            if format_notion_uuid(cid):
                cn = normalize_notion_id(cid)
                if cn not in seen_cand_ids:
                    seen_cand_ids.add(cn)
                    sample_candidates.append((cid, str(c.get("title") or cid)))
        for mu in missing_in_zip:
            if mu not in seen_cand_ids:
                seen_cand_ids.add(mu)
                sample_candidates.append((mu, mu[:8]))

        if sample_candidates and sample_size > 0 and (db["without_html_rows"] > 0 or synthetic_row_count > 0):
            for cand_id, cand_title in sample_candidates[:sample_size]:
                api_entry["sampled_missing_html"] += 1
                bres = checker.check_row_has_body(cand_id)
                if bres.get("status") == "ok" and bres.get("has_body"):
                    api_entry["confirmed_missing_html_rows"].append({
                        "id": cand_id,
                        "title": cand_title,
                    })
            if api_entry["confirmed_missing_html_rows"]:
                confirmed_missing_html_dbs.append({
                    "db_id": db["db_id"],
                    "title": db["title"],
                    "path": db["path"],
                    "without_html_rows": db["without_html_rows"],
                    "sampled": api_entry["sampled_missing_html"],
                    "confirmed_rows": api_entry["confirmed_missing_html_rows"],
                })

        db["api_check"] = api_entry
        if show_progress:
            db_sec = time.monotonic() - db_t0
            elapsed = time.monotonic() - start_ts
            conf_cnt = len(api_entry["confirmed_missing_html_rows"])
            tag = "❌" if (truly_missing_rows > 0 or conf_cnt) else "OK"
            trunc_tag = " [truncated]" if api_entry["truncated"] else ""
            synth_tag = f", 仮ID={synthetic_row_count}" if synthetic_row_count else ""
            print(
                f"{tag} (API={len(api_ids)}行{trunc_tag}{synth_tag}, 実欠落={truly_missing_rows}, "
                f"サンプル={api_entry['sampled_missing_html']}, 本文あり={conf_cnt}) "
                f"[{db_sec:.1f}s / 累計{elapsed:.1f}s]",
                flush=True,
            )

    return {
        "row_threshold": row_threshold,
        "sample_size": sample_size,
        "checked_dbs": checked_dbs,
        "skipped_dbs": skipped_dbs,
        "error_dbs": error_dbs,
        "row_count_mismatch_dbs": row_count_mismatch_dbs,
        "confirmed_missing_html_dbs": confirmed_missing_html_dbs,
    }


def find_unconsumed_zip_htmls(
    expanded_zip_paths: List[str],
    root_node: Any,
    scope_dirs_nfc: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    ZIP 内に実在する .html のうち、抽出済み PageNode ツリーに取り込まれなかったものを検出する。
    さらに、1つの親 HTML の dir_candidates が複数の非空フォルダに同時ヒットしている箇所
    （例: `Root abcd-1234/` と `Root/` の併存）も検知する。
    scope_dirs_nfc が指定されている場合、そのフォルダ配下のみを未取り込み・フォルダ併存判定の対象にする。
    """
    def _in_scope(path_nfc: str) -> bool:
        if not scope_dirs_nfc:
            return True
        return any(path_nfc.startswith(sd) for sd in scope_dirs_nfc)
    consumed_paths_nfc: Set[str] = set()
    tree_node_ids: Set[str] = set()

    def _collect(node: Any) -> None:
        if node is None:
            return
        nid = normalize_notion_id(getattr(node, "id", "") or "")
        if nid:
            tree_node_ids.add(nid)
        src_p = getattr(node, "_source_html_path", None)
        if src_p:
            norm_p = unicodedata.normalize("NFC", str(src_p).replace("\\", "/")).lstrip("/")
            consumed_paths_nfc.add(norm_p)
        for ch in (getattr(node, "children", None) or []):
            _collect(ch)

    _collect(root_node)

    all_zip_htmls: List[Dict[str, Any]] = []
    unconsumed_uuid_htmls: List[Dict[str, Any]] = []
    unconsumed_non_uuid_htmls: List[Dict[str, Any]] = []
    split_dir_conflicts: List[Dict[str, Any]] = []

    for zp in expanded_zip_paths:
        zname = os.path.basename(zp)
        try:
            with zipfile.ZipFile(zp, "r") as zf:
                nonempty_dirs: Dict[str, int] = {}
                html_entries: List[str] = []
                for info in zf.infolist():
                    name = info.filename.replace("\\", "/")
                    if not name or name.endswith("/") or name.startswith("__MACOSX/"):
                        continue
                    parent = os.path.dirname(name)
                    if parent:
                        pk = unicodedata.normalize("NFC", parent.rstrip("/") + "/")
                        nonempty_dirs[pk] = nonempty_dirs.get(pk, 0) + 1
                    if name.lower().endswith(".html") or name.lower().endswith(".htm"):
                        html_entries.append(name)

                for hpath in html_entries:
                    h_nfc = unicodedata.normalize("NFC", hpath).lstrip("/")
                    if not _in_scope(h_nfc):
                        continue
                    cands = HtmlZipExtractor._compute_child_dir_candidates(hpath)
                    hit_dirs = []
                    for c in cands:
                        c_nfc = unicodedata.normalize("NFC", c).lstrip("/")
                        if c_nfc in nonempty_dirs:
                            hit_dirs.append({"dir": c, "direct_files": nonempty_dirs[c_nfc]})
                    if len(hit_dirs) >= 2:
                        split_dir_conflicts.append({
                            "zip": zname,
                            "html": hpath,
                            "hit_dirs": hit_dirs,
                        })

                    uids = extract_uuids(os.path.basename(hpath))
                    norm_uid = normalize_notion_id(uids[-1]) if uids else ""
                    has_uuid = is_notion_page_html_filename(hpath)
                    all_zip_htmls.append({"zip": zname, "path": hpath, "norm_uid": norm_uid, "has_uuid": has_uuid})
                    if h_nfc in consumed_paths_nfc or (norm_uid and norm_uid in tree_node_ids):
                        continue
                    rec = {
                        "zip": zname,
                        "path": hpath,
                        "norm_uid": norm_uid,
                        "depth": hpath.count("/"),
                    }
                    if has_uuid:
                        unconsumed_uuid_htmls.append(rec)
                    else:
                        unconsumed_non_uuid_htmls.append(rec)
        except Exception:
            continue

    # 未取り込み UUID HTML を最浅の親フォルダ/ファイル単位でグルーピング（大量配下を1行で要約）
    unconsumed_dir_set: Set[str] = {
        unicodedata.normalize("NFC", os.path.splitext(r["path"])[0]).rstrip("/") + "/"
        for r in unconsumed_uuid_htmls
    }
    unconsumed_groups: Dict[str, Dict[str, Any]] = {}
    for r in sorted(unconsumed_uuid_htmls, key=lambda x: (x["depth"], x["path"])):
        p_nfc = unicodedata.normalize("NFC", r["path"])
        owner = None
        parts = p_nfc.split("/")
        for i in range(1, len(parts)):
            prefix = "/".join(parts[:i]) + "/"
            if prefix in unconsumed_dir_set:
                owner = prefix.rstrip("/")
                break
        top_key = owner or (os.path.splitext(p_nfc)[0] if (os.path.splitext(p_nfc)[0].rstrip("/") + "/") in unconsumed_dir_set else p_nfc)
        key = f"{r['zip']}::{top_key}"
        slot = unconsumed_groups.setdefault(
            key,
            {
                "zip": r["zip"],
                "top_path": top_key,
                "top_depth": top_key.count("/"),
                "html_count": 0,
            },
        )
        slot["html_count"] += 1

    grouped_list = sorted(unconsumed_groups.values(), key=lambda x: (-x["html_count"], x["top_depth"], x["top_path"]))
    return {
        "total_zip_htmls": len(all_zip_htmls),
        "consumed_paths_count": len(consumed_paths_nfc),
        "unconsumed_uuid_count": len(unconsumed_uuid_htmls),
        "unconsumed_uuid_groups": grouped_list,
        "unconsumed_uuid_samples": unconsumed_uuid_htmls[:30],
        "unconsumed_non_uuid_count": len(unconsumed_non_uuid_htmls),
        "unconsumed_non_uuid_samples": unconsumed_non_uuid_htmls[:20],
        "split_dir_conflicts": split_dir_conflicts,
    }


def collect_scope_dirs_for_subtree(subtree_root: Any) -> List[str]:
    """--subtree 指定時のルートノードに対応する ZIP 内ディレクトリプレフィックス群（NFC正規化）を返す。"""
    dirs: Set[str] = set()

    def _add_node(node: Any) -> None:
        if node is None:
            return
        if getattr(node, "_is_virtual_container", False):
            for ch in (getattr(node, "children", None) or []):
                _add_node(ch)
            return
        src_p = getattr(node, "_source_html_path", None)
        if src_p:
            for c in HtmlZipExtractor._compute_child_dir_candidates(str(src_p)):
                dirs.add(unicodedata.normalize("NFC", c).lstrip("/"))

    _add_node(subtree_root)
    return sorted(dirs)


def find_nodes_in_tree(root_node: Any, queries: List[str], limit: int = 30) -> List[Dict[str, Any]]:
    """ツリー内からタイトル部分一致またはNotion ID一致するノードを詳細情報付きで返す。"""
    q_norms = [(q.strip(), normalize_notion_id(q)) for q in queries if q and q.strip()]
    if not q_norms:
        return []

    def _count_descendants(node: Any) -> int:
        cnt = 0
        stack = list(getattr(node, "children", None) or [])
        while stack:
            cur = stack.pop()
            cnt += 1
            chs = getattr(cur, "children", None) or []
            if chs:
                stack.extend(chs)
        return cnt

    hits: List[Dict[str, Any]] = []

    def _walk(node: Any, depth: int, parent_path: str) -> None:
        if node is None:
            return
        if getattr(node, "_is_virtual_container", False):
            for ch in (getattr(node, "children", None) or []):
                _walk(ch, depth, parent_path)
            return
        title = str(getattr(node, "title", "") or "(無題)")
        nid = str(getattr(node, "id", "") or "")
        nid_norm = normalize_notion_id(nid)
        cur_path = f"{parent_path} / {title}" if parent_path else title
        matched = False
        for q_raw, q_id in q_norms:
            if (q_id and nid_norm and q_id == nid_norm) or (q_raw.casefold() in title.casefold()):
                matched = True
                break
        if matched:
            children = getattr(node, "children", None) or []
            hits.append({
                "id": nid,
                "node_type": str(getattr(node, "node_type", "page") or "page"),
                "title": title,
                "depth": depth,
                "path": cur_path,
                "direct_children": len(children),
                "descendants": _count_descendants(node),
                "source_html_path": getattr(node, "_source_html_path", None) or "",
            })
        for ch in (getattr(node, "children", None) or []):
            _walk(ch, depth + 1, cur_path)

    _walk(root_node, 0, "")
    hits.sort(key=lambda h: (h["depth"], -h["descendants"], h["path"]))
    return hits[:limit]


def evaluate_verdict(
    archive_report: Dict[str, Any],
    tree_summary: Dict[str, Any],
    api_summary: Optional[Dict[str, Any]] = None,
) -> Tuple[str, List[str], List[str]]:
    """検査結果から OK / WARN / FAIL と理由リストを判定する。"""
    fails: List[str] = []
    warns: List[str] = []

    if archive_report.get("corrupt_zips"):
        fails.append(f"破損/読込不可ZIP: {len(archive_report['corrupt_zips'])} 件")
    if archive_report.get("crc_errors"):
        fails.append(f"CRCエラー: {len(archive_report['crc_errors'])} 件")

    if api_summary:
        if api_summary.get("confirmed_missing_html_dbs"):
            fails.append(f"API確定・詳細HTML欠損DB: {len(api_summary['confirmed_missing_html_dbs'])} 件")
        if api_summary.get("row_count_mismatch_dbs"):
            fails.append(f"API突合・ZIP行欠落DB: {len(api_summary['row_count_mismatch_dbs'])} 件")
        if api_summary.get("error_dbs"):
            warns.append(f"API検査エラーDB: {api_summary['error_dbs']} 件")

    if archive_report.get("zero_byte_html"):
        warns.append(f"0バイトHTML: {len(archive_report['zero_byte_html'])} 件")
    if archive_report.get("zero_byte_csv"):
        warns.append(f"0バイトCSV: {len(archive_report['zero_byte_csv'])} 件")
    if archive_report.get("tiny_html"):
        warns.append(f"極小HTML(<{TINY_HTML_BYTES}B): {len(archive_report['tiny_html'])} 件")
    if archive_report.get("long_path_entries"):
        warns.append(f"長大パス(>={LONG_PATH_CHARS}文字): {len(archive_report['long_path_entries'])} 件")

    if tree_summary.get("missing_child_pages"):
        warns.append(f"child_page HTML欠損: {len(tree_summary['missing_child_pages'])} 件")
    if tree_summary.get("unconsumed_uuid_count"):
        fails.append(f"ZIP内に実在するがツリー未取り込みのページHTML (UUID付き): {tree_summary['unconsumed_uuid_count']} 件")
    if tree_summary.get("split_dir_conflicts"):
        warns.append(f"同一親HTMLに複数の子フォルダ候補が併存: {len(tree_summary['split_dir_conflicts'])} 件")
    if tree_summary.get("partial_html_dbs_count"):
        warns.append(f"一部のみ詳細HTML欠損のDB: {tree_summary['partial_html_dbs_count']} 件")
    if tree_summary.get("missing_attachments"):
        warns.append(f"ZIP未収録添付ファイル: {len(tree_summary['missing_attachments'])} 件")
    if tree_summary.get("unresolved_page_refs"):
        warns.append(f"未解決の外部/欠損ページ参照: {len(tree_summary['unresolved_page_refs'])} 件")
    if tree_summary.get("unresolved_db_refs"):
        warns.append(f"未解決の外部/欠損DB参照: {len(tree_summary['unresolved_db_refs'])} 件")

    if fails:
        return "FAIL", fails, warns
    if warns:
        return "WARN", fails, warns
    return "OK", fails, warns


def _strip_internal_db_fields(db_stats: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    cleaned: List[Dict[str, Any]] = []
    for d in db_stats:
        c = {k: v for k, v in d.items() if k not in ("row_norm_ids", "sample_candidate_rows")}
        cleaned.append(c)
    return cleaned


def _write_csv_report(csv_path: str, db_stats: List[Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(csv_path)), exist_ok=True)
    fieldnames = [
        "db_id",
        "title",
        "path",
        "total_rows",
        "with_html_rows",
        "without_html_rows",
        "partial_html",
        "api_status",
        "api_row_count",
        "missing_in_zip_count",
        "extra_in_zip_count",
        "sampled_missing_html",
        "confirmed_missing_html_count",
    ]
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for d in db_stats:
            api = d.get("api_check") or {}
            writer.writerow({
                "db_id": d["db_id"],
                "title": d["title"],
                "path": d["path"],
                "total_rows": d["total_rows"],
                "with_html_rows": d["with_html_rows"],
                "without_html_rows": d["without_html_rows"],
                "partial_html": "yes" if d["partial_html"] else "no",
                "api_status": api.get("status", ""),
                "api_row_count": api.get("api_row_count", ""),
                "missing_in_zip_count": api.get("missing_in_zip_count", ""),
                "extra_in_zip_count": api.get("extra_in_zip_count", ""),
                "sampled_missing_html": api.get("sampled_missing_html", ""),
                "confirmed_missing_html_count": len(api.get("confirmed_missing_html_rows") or []),
            })


def print_summary(
    verdict: str,
    fails: List[str],
    warns: List[str],
    archive_report: Dict[str, Any],
    tree_summary: Optional[Dict[str, Any]],
    api_summary: Optional[Dict[str, Any]],
) -> None:
    icon = {"OK": "✅", "WARN": "⚠️", "FAIL": "❌"}.get(verdict, "•")
    print(f"\n{icon} エクスポートZIP正常性チェック結果: {verdict}")
    print("=" * 68)
    print(
        f"- 対象ZIP: {len(archive_report.get('expanded_zip_paths') or [])} 件 "
        f"(エントリ={archive_report.get('total_entries', 0)}, "
        f"HTML={archive_report.get('html_count', 0)}, CSV={archive_report.get('csv_count', 0)}, "
        f"NFD={archive_report.get('nfd_entries_count', 0)})"
    )
    if tree_summary:
        print(
            f"- ツリー集計: ページ={tree_summary['total_pages']} | "
            f"DB={tree_summary['total_databases']} (行={tree_summary['total_db_rows']}) | "
            f"一部HTML欠損DB={tree_summary['partial_html_dbs_count']}"
        )
        print(
            f"- 参照/添付: child_page欠損={len(tree_summary['missing_child_pages'])} | "
            f"未解決ページ={len(tree_summary['unresolved_page_refs'])} | "
            f"未解決DB={len(tree_summary['unresolved_db_refs'])} | "
            f"ZIP未収録添付={len(tree_summary['missing_attachments'])}"
        )
        unconsumed_cnt = int(tree_summary.get("unconsumed_uuid_count") or 0)
        split_cnt = len(tree_summary.get("split_dir_conflicts") or [])
        if unconsumed_cnt or split_cnt:
            print(f"- ZIP内未取り込みHTML (UUID付き): {unconsumed_cnt} 件 | 分裂フォルダ候補競合: {split_cnt} 件")
            for g in (tree_summary.get("unconsumed_uuid_groups") or [])[:15]:
                print(
                    f"    ❌ 未取り込み: [{g['zip']}] {g['top_path']} (depth={g['top_depth']}, 配下HTML={g['html_count']}件)"
                )
            for sc in (tree_summary.get("split_dir_conflicts") or [])[:10]:
                dirs_s = ", ".join(f"{hd['dir']}({hd['direct_files']}件)" for hd in sc["hit_dirs"])
                print(f"    ⚠️ フォルダ併存: [{sc['zip']}] {sc['html']} -> {dirs_s}")
    if api_summary:
        print(
            f"- Notion API検査 (閾値>={api_summary['row_threshold']}行, サンプル<={api_summary['sample_size']}件): "
            f"検査済={api_summary['checked_dbs']}DB | スキップ={api_summary['skipped_dbs']}DB | エラー={api_summary['error_dbs']}DB"
        )
        if api_summary["row_count_mismatch_dbs"]:
            for m in api_summary["row_count_mismatch_dbs"][:10]:
                print(
                    f"    ❌ 行欠落: {m['title']} (ZIP={m['zip_rows']}, API={m['api_rows']}, "
                    f"ZIP不足={m['missing_in_zip_count']}{' [truncated]' if m['truncated'] else ''})"
                )
        if api_summary["confirmed_missing_html_dbs"]:
            for m in api_summary["confirmed_missing_html_dbs"][:10]:
                names = ", ".join(r["title"] for r in m["confirmed_rows"][:5])
                print(
                    f"    ❌ 詳細HTML欠損確定: {m['title']} (HTMLなし={m['without_html_rows']}行, "
                    f"サンプル={m['sampled']}件中 {len(m['confirmed_rows'])}件に本文あり: {names})"
                )
    if fails:
        print("\n[FAIL 要因]")
        for f in fails:
            print(f"  - {f}")
    if warns:
        print("\n[WARN 要因]")
        for w in warns:
            print(f"  - {w}")
    print("=" * 68)


def main(argv: Optional[List[str]] = None) -> int:
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    parser = argparse.ArgumentParser(description="Notion エクスポート ZIP の正常性・欠損チェッカー")
    parser.add_argument("--zip", action="append", default=[], help="検査対象 ZIP パス（複数指定可）")
    parser.add_argument("--zip-dir", default="", help="検査対象 ZIP を格納したディレクトリ")
    parser.add_argument("--api-backfill-dir", default="", help="api_backfill 共有キャッシュディレクトリ（指定時はオーバーレイ後のツリーを検査）")
    parser.add_argument("--subtree", action="append", default=[], help="検査対象サブツリー（Notion ID または一意タイトル、複数指定可。指定時はその配下のみ未取り込み判定）")
    parser.add_argument("--find", action="append", default=[], help="ツリー内でタイトル部分一致/Notion ID一致するノードの階層・件数・HTMLパスを表示（複数指定可）")
    parser.add_argument("--registry", default="", help="既存レジストリ JSON（他グループ既知ページ/DBの除外に使用）")
    parser.add_argument("--crc", action="store_true", help="zipfile.testzip() による CRC 破損検査も実行（巨大ZIPでは低速）")
    parser.add_argument("--check-notion-api", action="store_true", help="閾値以上の DB に軽量 Notion API 検査を実行")
    parser.add_argument("--notion-token", default="", help="Notion API トークン（未指定時は環境変数 NOTION_TOKEN）")
    parser.add_argument(
        "--api-row-threshold",
        type=int,
        default=DEFAULT_API_ROW_THRESHOLD,
        help=f"API 検査対象とする DB の最小レコード数（既定: {DEFAULT_API_ROW_THRESHOLD}）",
    )
    parser.add_argument(
        "--api-sample-size",
        type=int,
        default=DEFAULT_API_SAMPLE_SIZE,
        help=f"詳細 HTML 欠損行の本文有無サンプリング上限件数（既定: {DEFAULT_API_SAMPLE_SIZE}）",
    )
    parser.add_argument(
        "--api-max-pages-per-db",
        type=int,
        default=DEFAULT_API_MAX_PAGES_PER_DB,
        help=f"/query の最大ページング回数（1ページ=100行、0で無制限、既定: {DEFAULT_API_MAX_PAGES_PER_DB}）",
    )
    parser.add_argument("--workers", type=int, default=None, help="ZIP 並列解析ワーカー数")
    parser.add_argument("--fail-on-warn", action="store_true", help="WARN でも終了コード 1 を返す")
    parser.add_argument("--json-out", default="", help="JSON レポート出力先")
    parser.add_argument("--csv-out", default="", help="DB 単位 CSV レポート出力先")
    args = parser.parse_args(argv)

    zip_paths = resolve_zip_paths(args.zip, args.zip_dir or None)
    if not zip_paths:
        print("❌ --zip または --zip-dir で検査対象の ZIP を指定してください。", file=sys.stderr)
        return 2

    archive_report = check_zip_archives(zip_paths, verify_crc=bool(args.crc))
    tree_summary: Optional[Dict[str, Any]] = None
    db_stats: List[Dict[str, Any]] = []
    api_summary: Optional[Dict[str, Any]] = None

    if not archive_report["corrupt_zips"] and archive_report["expanded_zip_paths"]:
        try:
            extractor = MultiZipExtractor(archive_report["expanded_zip_paths"], max_workers=args.workers)
            full_root_node = extractor.extract_tree()
            target_root = full_root_node
            scope_dirs_nfc: Optional[List[str]] = None
            if args.subtree:
                target_root, _ = extract_subtrees_container(full_root_node, args.subtree)
                scope_dirs_nfc = collect_scope_dirs_for_subtree(target_root)
            if args.api_backfill_dir and os.path.isdir(args.api_backfill_dir):
                from src.api_backfill import overlay_backfill_onto_tree
                ov = overlay_backfill_onto_tree(target_root, args.api_backfill_dir)
                print(
                    f"🩹 api_backfill オーバーレイ適用: DB={ov['dbs_applied']}件, "
                    f"実UUID置換={ov['rows_replaced_id']}行, 本文補完={ov['rows_hydrated_body']}行",
                    flush=True,
                )
            db_stats, tree_summary = analyze_extracted_tree(target_root, registry_path=args.registry or None)
            unconsumed_info = find_unconsumed_zip_htmls(
                archive_report["expanded_zip_paths"],
                full_root_node,
                scope_dirs_nfc=scope_dirs_nfc,
            )
            tree_summary.update(unconsumed_info)
            if args.find:
                find_hits = find_nodes_in_tree(target_root, args.find)
                print(f"\n🔎 --find 検索結果 ({len(find_hits)} 件): {', '.join(args.find)}")
                for h in find_hits:
                    print(
                        f"  - [{h['node_type']}] depth={h['depth']} | 子={h['direct_children']}/子孫={h['descendants']} | "
                        f"id={h['id']} | {h['path']}"
                    )
                    if h["source_html_path"]:
                        print(f"      html={h['source_html_path']}")
        finally:
            close_cached_zip_handles()

        if args.check_notion_api:
            token = (args.notion_token or os.getenv("NOTION_TOKEN") or "").strip()
            if not token:
                print("❌ --check-notion-api には --notion-token または環境変数 NOTION_TOKEN が必要です。", file=sys.stderr)
                return 2
            checker = LightweightNotionChecker(token=token)
            api_summary = run_api_checks_on_dbs(
                db_stats=db_stats,
                checker=checker,
                row_threshold=max(1, int(args.api_row_threshold)),
                sample_size=max(0, int(args.api_sample_size)),
                max_pages_per_db=max(0, int(args.api_max_pages_per_db)),
                show_progress=True,
            )

    verdict, fails, warns = evaluate_verdict(archive_report, tree_summary or {}, api_summary)
    print_summary(verdict, fails, warns, archive_report, tree_summary, api_summary)

    if args.json_out:
        out_dir = os.path.dirname(os.path.abspath(args.json_out))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        payload = {
            "verdict": verdict,
            "fails": fails,
            "warns": warns,
            "archive": archive_report,
            "tree": tree_summary,
            "databases": _strip_internal_db_fields(db_stats),
            "api_check": api_summary,
        }
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"💾 JSONレポートを保存しました: {args.json_out}")

    if args.csv_out and db_stats:
        _write_csv_report(args.csv_out, db_stats)
        print(f"💾 CSVレポートを保存しました: {args.csv_out}")

    if verdict == "FAIL":
        return 1
    if verdict == "WARN" and args.fail_on_warn:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
