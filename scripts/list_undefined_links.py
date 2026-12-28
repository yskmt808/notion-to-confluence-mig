#!/usr/bin/env python3
"""
Confluence スペース内の全現行ページを REST API v2 (body-format=atlas_doc_format) で
軽量 1 パス走査し、UNDEFINED リンク（createpage.action）を 100% 確定検出・分類し、
確定できるケースのみ安全に自動修正（デフォルトは DRY-RUN、--apply で反映）するスクリプト。

分類:
- AUTO_FIX_PAGE       : レジストリ上で同一スペースの非集約ページが 1 件だけ一致し、
                        Confluence 実在確認も取れたもの（pageId ベース URL へ確定修正可）
- AUTO_FIX_AGG_ROW    : 非集約ページ一致 0 件かつ、同一スペースの集約 DB 行が 1 件だけ
                        一致したもの（集約詳細ページ #anchor URL へ確定修正可）
- AMBIGUOUS           : 候補が 2 件以上あり Confluence 側だけでは確定不能（要 redo / 調査）
- CANDIDATE_LIVE_ONLY : レジストリ一致なしだが、同スペースにベース名一致ページが 1 件だけ存在
                        （目視確認用、--apply では自動変更しない）
- NOT_FOUND           : レジストリ・同スペースのいずれにも候補なし（未移行/削除/別要因）

例:
  # 一覧・分類のみ（読み取り専用）
  python scripts/list_undefined_links.py --space-key MYSPACE --registry path/to/registry.json

  # CSV 出力（別調査用）
  python scripts/list_undefined_links.py --project my_proj --env prod --csv reports/undefined_links.csv

  # 確定ケース（AUTO_FIX_PAGE / AUTO_FIX_AGG_ROW）を自動修正
  python scripts/list_undefined_links.py --project my_proj --env prod --apply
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
import urllib.parse
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import requests

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.project_manager import resolve_project_dir

_RE_CONFLICT_SUFFIX = re.compile(r"\s+\((\d+|[0-9a-fA-F]{8}(?:-\d+)?)\)$")


def _norm_cf(title: str) -> str:
    return unicodedata.normalize("NFC", (title or "").strip()).casefold()


def _base_cf(title: str) -> str:
    return _norm_cf(_RE_CONFLICT_SUFFIX.sub("", (title or "").strip()).strip())


def _is_aggregated_entry(info: Dict[str, Any]) -> bool:
    if info.get("aggregated_page_title") or info.get("aggregated_anchor"):
        return True
    return str(info.get("node_type") or "") == "database_row" and "#" in str(info.get("url") or "")


def parse_createpage_url(url: str) -> Optional[Tuple[str, str]]:
    """Confluence の createpage.action URL から (space_key, title) を抽出する。"""
    if not url or "createpage.action" not in url:
        return None
    parsed = urllib.parse.urlparse(url)
    if not parsed.path.endswith("createpage.action"):
        return None
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    sk = (qs.get("spaceKey") or [""])[0].strip()
    title = (qs.get("title") or [""])[0].strip()
    if not title:
        return None
    return sk, title


def extract_adf_undefined_links(adf_doc: Any, default_space_key: str = "") -> List[Dict[str, str]]:
    """ADF JSON ツリーから createpage.action を指す UNDEFINED リンク情報を抽出する。"""
    found: List[Dict[str, str]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            ntype = node.get("type")
            if ntype in ("inlineCard", "blockCard"):
                u = str((node.get("attrs") or {}).get("url") or "")
                parsed = parse_createpage_url(u)
                if parsed:
                    sk, title = parsed
                    found.append({
                        "kind": str(ntype),
                        "space_key": sk or default_space_key,
                        "title": title,
                        "raw_url": u,
                    })
            for m in node.get("marks") or []:
                if isinstance(m, dict) and m.get("type") == "link":
                    href = str((m.get("attrs") or {}).get("href") or "")
                    parsed = parse_createpage_url(href)
                    if parsed:
                        sk, title = parsed
                        found.append({
                            "kind": "text_link",
                            "space_key": sk or default_space_key,
                            "title": title,
                            "raw_url": href,
                        })
            for ch in node.get("content") or []:
                _walk(ch)
        elif isinstance(node, list):
            for it in node:
                _walk(it)

    _walk(adf_doc)
    return found


def patch_adf_undefined_links(
    adf_doc: Any,
    fix_map: Dict[Tuple[str, str], Dict[str, str]],
    default_space_key: str = "",
) -> Tuple[Any, int]:
    """
    ADF JSON ツリー内の確定済み UNDEFINED リンクを置換する。
    fix_map[(space_key.casefold(), norm_cf(title))] = {"url": ..., "label": ..., "mode": "page"|"agg_row"}
    Returns: (patched_doc, replaced_count)
    """
    replaced = 0

    def _lookup(sk: str, title: str) -> Optional[Dict[str, str]]:
        eff_sk = (sk or default_space_key).strip().casefold()
        return fix_map.get((eff_sk, _norm_cf(title)))

    def _walk(node: Any) -> Any:
        nonlocal replaced
        if isinstance(node, list):
            return [_walk(it) for it in node]
        if not isinstance(node, dict):
            return node

        ntype = node.get("type")
        if ntype in ("inlineCard", "blockCard"):
            u = str((node.get("attrs") or {}).get("url") or "")
            parsed = parse_createpage_url(u)
            if parsed:
                sk, title = parsed
                fix = _lookup(sk, title)
                if fix:
                    replaced += 1
                    if fix.get("mode") == "agg_row":
                        # #anchor 付きジャンプはカード化せず通常リンクにする
                        return {
                            "type": "text",
                            "text": fix.get("label") or title,
                            "marks": [{"type": "link", "attrs": {"href": fix["url"]}}],
                        }
                    new_node = dict(node)
                    new_attrs = dict(node.get("attrs") or {})
                    new_attrs.pop("__confluenceMetadata", None)
                    new_attrs["url"] = fix["url"]
                    new_node["attrs"] = new_attrs
                    return new_node

        new_node = dict(node)
        marks = node.get("marks")
        if isinstance(marks, list):
            new_marks = []
            for m in marks:
                if isinstance(m, dict) and m.get("type") == "link":
                    href = str((m.get("attrs") or {}).get("href") or "")
                    parsed = parse_createpage_url(href)
                    if parsed:
                        sk, title = parsed
                        fix = _lookup(sk, title)
                        if fix:
                            replaced += 1
                            nm = dict(m)
                            na = dict(m.get("attrs") or {})
                            na.pop("__confluenceMetadata", None)
                            na["href"] = fix["url"]
                            nm["attrs"] = na
                            new_marks.append(nm)
                            continue
                new_marks.append(m)
            new_node["marks"] = new_marks

        if "content" in node and isinstance(node["content"], list):
            new_node["content"] = [_walk(ch) for ch in node["content"]]
        return new_node

    return _walk(adf_doc), replaced


def _resolve_next_url(base_url: str, next_link: str) -> str:
    if next_link.startswith(("http://", "https://")):
        return next_link
    base = base_url.rstrip("/")
    if base.endswith("/wiki"):
        if next_link.startswith("/wiki/"):
            return f"{base[:-5]}{next_link}"
        return f"{base}{next_link if next_link.startswith('/') else '/' + next_link}"
    return f"{base}{next_link if next_link.startswith('/') else '/' + next_link}"


def _http_request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    *,
    auth: Tuple[str, str],
    params: Optional[Dict[str, Any]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    timeout: int = 60,
    max_retries: int = 5,
    retry_statuses: Tuple[int, ...] = (429, 500, 502, 503, 504),
) -> requests.Response:
    for attempt in range(max_retries):
        res = session.request(method.upper(), url, params=params, json=json_body, auth=auth, timeout=timeout)
        if res.status_code in retry_statuses and attempt < max_retries - 1:
            ra = res.headers.get("Retry-After")
            try:
                wait_s = max(1.0, min(30.0, float(ra))) if ra else min(15.0, 2.0 ** attempt)
            except (TypeError, ValueError):
                wait_s = min(15.0, 2.0 ** attempt)
            time.sleep(wait_s)
            continue
        return res
    raise RuntimeError(f"Unexpected retry termination for {method} {url}")


def _get_space_id(session: requests.Session, base_url: str, auth: Tuple[str, str], space_key: str) -> Optional[str]:
    res = _http_request_with_retry(
        session,
        "get",
        f"{base_url}/api/v2/spaces",
        auth=auth,
        params={"keys": space_key, "limit": 5},
        timeout=30,
    )
    if res.status_code != 200:
        raise RuntimeError(f"Space lookup failed for {space_key!r}: HTTP {res.status_code} - {res.text[:200]}")
    results = (res.json() or {}).get("results") or []
    for sp in results:
        if str(sp.get("key") or "").casefold() == space_key.casefold():
            return str(sp["id"])
    return str(results[0]["id"]) if results else None


def _fetch_space_pages_adf(
    session: requests.Session,
    base_url: str,
    auth: Tuple[str, str],
    space_id: str,
    *,
    max_pages: Optional[int] = None,
    page_limit: int = 250,
    progress_label: str = "",
) -> List[Dict[str, Any]]:
    pages: List[Dict[str, Any]] = []
    next_url: Optional[str] = f"{base_url}/api/v2/spaces/{space_id}/pages"
    first_params: Dict[str, Any] = {
        "status": "current",
        "body-format": "atlas_doc_format",
        "limit": min(250, max(1, page_limit)),
    }
    is_first = True
    seen_urls: Set[str] = set()

    while next_url and next_url not in seen_urls:
        seen_urls.add(next_url)
        res = _http_request_with_retry(
            session,
            "get",
            next_url,
            auth=auth,
            params=(first_params if is_first else None),
            timeout=60,
        )
        is_first = False
        if res.status_code != 200:
            raise RuntimeError(f"Failed to list pages for spaceId={space_id}: HTTP {res.status_code} - {res.text[:200]}")
        data = res.json() or {}
        batch = data.get("results") or []
        if not isinstance(batch, list) or not batch:
            break
        pages.extend(batch)
        if progress_label:
            print(f"\r[SCAN] {progress_label}: {len(pages)} ページ取得済み...", end="", file=sys.stderr, flush=True)
        if max_pages and len(pages) >= max_pages:
            pages = pages[:max_pages]
            break
        nxt = (data.get("_links") or {}).get("next")
        next_url = _resolve_next_url(base_url, nxt) if nxt else None

    if progress_label:
        print("", file=sys.stderr)
    return pages


def load_registry_entries(paths: List[str], default_space_key: str = "") -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    seen_keys: Set[Tuple[str, str]] = set()
    for path in paths:
        if not path:
            continue
        if not os.path.exists(path):
            raise FileNotFoundError(f"レジストリが見つかりません: {path}")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            continue
        top_sk = str(data.get("space_key") or default_space_key or "").strip()
        raw_nodes = data.get("nodes")
        if not isinstance(raw_nodes, dict):
            raw_nodes = data.get("mapping") if isinstance(data.get("mapping"), dict) else data
        if not isinstance(raw_nodes, dict):
            continue
        for key, info in raw_nodes.items():
            if not isinstance(info, dict):
                continue
            cid = str(info.get("confluence_id") or "").strip()
            url = str(info.get("url") or info.get("web_url") or "").strip()
            if not cid and not url:
                continue
            sk = str(info.get("space_key") or top_sk or "").strip()
            nid = str(info.get("notion_id") or key)
            dedup_k = (nid, cid)
            if dedup_k in seen_keys:
                continue
            seen_keys.add(dedup_k)
            entries.append({
                "notion_id": nid,
                "confluence_id": cid,
                "title": str(info.get("title") or "").strip(),
                "raw_title": str(info.get("raw_title") or info.get("title") or "").strip(),
                "space_key": sk,
                "node_type": str(info.get("node_type") or "page").strip(),
                "url": url,
                "is_agg": _is_aggregated_entry(info),
                "aggregated_page_title": str(info.get("aggregated_page_title") or "").strip(),
            })
    return entries


def classify_and_collect_undefined_links(
    pages: List[Dict[str, Any]],
    *,
    space_key: str,
    web_base_url: str,
    registry_entries: Optional[List[Dict[str, Any]]] = None,
    verify_page_exists: Optional[Callable[[str], bool]] = None,
) -> List[Dict[str, Any]]:
    """取得済みページの ADF 本文から UNDEFINED リンクを抽出し、レジストリ＋実在ページで分類する。"""
    live_pages_by_id: Dict[str, Dict[str, Any]] = {}
    live_titles_by_base: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for p in pages:
        pid = str(p.get("id") or "")
        title = str(p.get("title") or "").strip()
        if pid:
            live_pages_by_id[pid] = p
        if title:
            live_titles_by_base[_base_cf(title)].append({"id": pid, "title": title})

    # レジストリ索引: (space_cf, norm_raw_title_or_base) -> entries
    reg_entries = registry_entries or []
    reg_by_space_raw: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    reg_by_space_title: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for e in reg_entries:
        if e["node_type"] not in ("page", "database_row"):
            continue
        sk_cf = e["space_key"].casefold() if e["space_key"] else space_key.casefold()
        if e["raw_title"]:
            reg_by_space_raw[(sk_cf, _norm_cf(e["raw_title"]))].append(e)
        if e["title"]:
            reg_by_space_title[(sk_cf, _norm_cf(e["title"]))].append(e)

    exists_cache: Dict[str, bool] = {}

    def _check_exists(target_sk: str, cid: str) -> bool:
        if not cid:
            return False
        if target_sk.casefold() == space_key.casefold() and cid in live_pages_by_id:
            return True
        if cid in exists_cache:
            return exists_cache[cid]
        if verify_page_exists is not None:
            ok = bool(verify_page_exists(cid))
            exists_cache[cid] = ok
            return ok
        return target_sk.casefold() == space_key.casefold() and cid in live_pages_by_id

    def _dedup_entries(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen: Set[Tuple[str, str, bool]] = set()
        for it in items:
            k = (it["confluence_id"], it["title"], it["is_agg"])
            if k not in seen:
                seen.add(k)
                out.append(it)
        return out

    findings: List[Dict[str, Any]] = []
    for p in pages:
        src_id = str(p.get("id") or "")
        src_title = str(p.get("title") or "")
        webui = str((p.get("_links") or {}).get("webui") or "")
        src_url = f"{web_base_url}{webui}" if (web_base_url and webui) else (
            f"{web_base_url}/spaces/{space_key}/pages/{src_id}" if (web_base_url and src_id) else ""
        )
        raw_adf = ((p.get("body") or {}).get("atlas_doc_format") or {}).get("value")
        if not raw_adf or "createpage.action" not in str(raw_adf):
            continue
        try:
            adf_doc = json.loads(raw_adf) if isinstance(raw_adf, str) else raw_adf
        except Exception:
            continue
        refs = extract_adf_undefined_links(adf_doc, default_space_key=space_key)
        if not refs:
            continue

        grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for ref in refs:
            gk = (ref["space_key"] or space_key, ref["title"])
            slot = grouped.setdefault(gk, {"count": 0, "kinds": set()})
            slot["count"] += 1
            slot["kinds"].add(ref["kind"])

        for (tgt_sk, tgt_title), meta in grouped.items():
            sk_cf = tgt_sk.casefold()
            t_cf = _norm_cf(tgt_title)
            is_same_space = sk_cf == space_key.casefold()

            raw_hits = reg_by_space_raw.get((sk_cf, t_cf), [])
            title_hits = reg_by_space_title.get((sk_cf, t_cf), [])
            all_hits = _dedup_entries(raw_hits + title_hits)

            standalone_hits = [h for h in all_hits if not h["is_agg"] and h["confluence_id"] and _check_exists(tgt_sk, h["confluence_id"])]
            agg_hits = [h for h in all_hits if h["is_agg"] and h["url"] and "#" in h["url"]]

            # base 名一致の同スペース実ページ（(2) 等）
            live_suffix_cands = (
                [c for c in live_titles_by_base.get(_base_cf(tgt_title), []) if _norm_cf(c["title"]) != t_cf]
                if is_same_space
                else []
            )

            classification = "NOT_FOUND"
            fix_url = ""
            fix_target_title = ""
            fix_mode = ""
            note_parts: List[str] = []
            cand_desc: List[str] = []

            if len(standalone_hits) == 1 and len(agg_hits) == 0:
                h = standalone_hits[0]
                classification = "AUTO_FIX_PAGE"
                fix_url = f"{web_base_url}/spaces/{tgt_sk}/pages/{h['confluence_id']}"
                fix_target_title = h["title"]
                fix_mode = "page"
                note_parts.append(f"レジストリ一意一致: pageId={h['confluence_id']} ({h['title']!r})")
            elif len(standalone_hits) == 0 and len(agg_hits) == 1:
                h = agg_hits[0]
                classification = "AUTO_FIX_AGG_ROW"
                fix_url = h["url"]
                fix_target_title = h["title"]
                fix_mode = "agg_row"
                note_parts.append(f"集約DB行一意一致: {h['aggregated_page_title'] or h['confluence_id']}")
            elif len(standalone_hits) + len(agg_hits) >= 2:
                classification = "AMBIGUOUS"
                for h in standalone_hits[:5]:
                    cand_desc.append(f"page:{h['confluence_id']}({h['title']})")
                for h in agg_hits[:5]:
                    cand_desc.append(f"agg:{h['confluence_id']}({h['title']})")
                note_parts.append(f"複数候補(独立={len(standalone_hits)}, 集約={len(agg_hits)})のため要redo/確認")
            else:
                if len(live_suffix_cands) == 1:
                    classification = "CANDIDATE_LIVE_ONLY"
                    c = live_suffix_cands[0]
                    cand_desc.append(f"live:{c['id']}({c['title']})")
                    note_parts.append("レジストリ未一致・同スペースベース名一致が1件")
                elif len(live_suffix_cands) >= 2:
                    classification = "AMBIGUOUS"
                    for c in live_suffix_cands[:5]:
                        cand_desc.append(f"live:{c['id']}({c['title']})")
                    note_parts.append(f"同スペースベース名一致が{len(live_suffix_cands)}件")
                elif all_hits:
                    stale_cands = [f"{'agg' if h['is_agg'] else 'page'}:{h['confluence_id']}({h['title']})" for h in all_hits[:5]]
                    cand_desc.extend(stale_cands)
                    note_parts.append("レジストリ記録ありだがConfluence実在確認不可/URL不足")

            findings.append({
                "classification": classification,
                "source_id": src_id,
                "source_title": src_title,
                "source_url": src_url,
                "target_space_key": tgt_sk,
                "target_title": tgt_title,
                "count": meta["count"],
                "adf_node_types": ",".join(sorted(meta["kinds"])),
                "fix_mode": fix_mode,
                "fix_url": fix_url,
                "fix_target_title": fix_target_title,
                "candidates": "; ".join(cand_desc),
                "note": " / ".join(note_parts),
                "applied": "",
            })

    cls_order = {
        "AUTO_FIX_PAGE": 0,
        "AUTO_FIX_AGG_ROW": 1,
        "AMBIGUOUS": 2,
        "CANDIDATE_LIVE_ONLY": 3,
        "NOT_FOUND": 4,
    }
    findings.sort(key=lambda r: (cls_order.get(r["classification"], 9), r["target_space_key"], r["target_title"].casefold(), r["source_title"].casefold()))
    return findings


def apply_fixes(
    session: requests.Session,
    base_url: str,
    auth: Tuple[str, str],
    space_key: str,
    findings: List[Dict[str, Any]],
) -> Tuple[int, int]:
    """AUTO_FIX_PAGE / AUTO_FIX_AGG_ROW を最新 version で安全に ADF PUT 更新する。"""
    by_page: Dict[str, Dict[Tuple[str, str], Dict[str, str]]] = defaultdict(dict)
    rows_by_page: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in findings:
        if r["classification"] in ("AUTO_FIX_PAGE", "AUTO_FIX_AGG_ROW") and r.get("fix_url"):
            key = (r["target_space_key"].casefold(), _norm_cf(r["target_title"]))
            by_page[r["source_id"]][key] = {
                "url": r["fix_url"],
                "label": r["target_title"],
                "mode": r["fix_mode"] or "page",
            }
            rows_by_page[r["source_id"]].append(r)

    updated_pages = 0
    failed_pages = 0
    for pid, fix_map in by_page.items():
        ok = False
        last_err = ""
        for _attempt in range(3):
            get_res = _http_request_with_retry(
                session,
                "get",
                f"{base_url}/api/v2/pages/{pid}",
                auth=auth,
                params={"body-format": "atlas_doc_format"},
                timeout=30,
            )
            if get_res.status_code != 200:
                last_err = f"GET HTTP {get_res.status_code}"
                break
            pdata = get_res.json() or {}
            ver = int(((pdata.get("version") or {}).get("number")) or 1)
            title = str(pdata.get("title") or "")
            raw_adf = ((pdata.get("body") or {}).get("atlas_doc_format") or {}).get("value") or "{}"
            adf_doc = json.loads(raw_adf) if isinstance(raw_adf, str) else raw_adf
            patched_doc, replaced_cnt = patch_adf_undefined_links(adf_doc, fix_map, default_space_key=space_key)
            if replaced_cnt == 0:
                ok = True
                for r in rows_by_page[pid]:
                    r["applied"] = "skipped_already_fixed"
                break
            put_res = _http_request_with_retry(
                session,
                "put",
                f"{base_url}/api/v2/pages/{pid}",
                auth=auth,
                json_body={
                    "id": pid,
                    "status": "current",
                    "title": title,
                    "body": {
                        "representation": "atlas_doc_format",
                        "value": json.dumps(patched_doc, ensure_ascii=False),
                    },
                    "version": {"number": ver + 1},
                },
                timeout=60,
            )
            if put_res.status_code == 200:
                ok = True
                updated_pages += 1
                for r in rows_by_page[pid]:
                    r["applied"] = f"updated(v{ver + 1})"
                print(f"[UPDATED] [{title}] (ID:{pid}, v{ver + 1}, 置換={replaced_cnt}箇所)")
                break
            if put_res.status_code == 409:
                time.sleep(1.0)
                continue
            last_err = f"PUT HTTP {put_res.status_code} - {put_res.text[:200]}"
            break

        if not ok:
            failed_pages += 1
            for r in rows_by_page[pid]:
                r["applied"] = f"error:{last_err}"
            print(f"[ERROR] page {pid} 更新失敗: {last_err}", file=sys.stderr)

    return updated_pages, failed_pages


def main(argv: Optional[List[str]] = None) -> int:
    from dotenv import load_dotenv

    load_dotenv(".env")
    parser = argparse.ArgumentParser(
        description="Confluence スペース内の UNDEFINED リンクを ADF ベースで確定検出し、一意に確定できるものを修正します。"
    )
    parser.add_argument("--space-key", default=os.environ.get("CONFLUENCE_SPACE_KEY", ""), help="対象スペースキー（既定: .env の CONFLUENCE_SPACE_KEY）")
    parser.add_argument("--registry", action="append", default=[], help="registry.json パス（複数指定可）")
    parser.add_argument("--project", default="", help="プロジェクト名またはディレクトリパス（--env と併用）")
    parser.add_argument("--env", choices=("test", "prod"), default="prod", help="--project 使用時の環境（既定: prod）")
    parser.add_argument("--csv", default="", help="結果を出力する CSV ファイルパス")
    parser.add_argument("--max-pages", type=int, default=0, help="デバッグ用: スキャンする最大ページ数（0=全件）")
    parser.add_argument("--apply", action="store_true", help="AUTO_FIX_PAGE / AUTO_FIX_AGG_ROW のリンクを実際に更新する（既定は DRY-RUN）")
    args = parser.parse_args(argv)

    space_key = str(args.space_key or "").strip()
    if not space_key:
        parser.error("--space-key を指定するか .env に CONFLUENCE_SPACE_KEY を設定してください。")

    reg_paths: List[str] = list(args.registry)
    if args.project:
        proj_dir = resolve_project_dir(args.project)
        p = os.path.join(proj_dir, args.env, "registry.json")
        if p not in reg_paths:
            reg_paths.append(p)

    base_url = (os.environ.get("CONFLUENCE_API_URL") or os.environ.get("CONFLUENCE_URL") or "").strip().rstrip("/")
    web_base_url = (os.environ.get("CONFLUENCE_URL") or base_url).strip().rstrip("/")
    if base_url and not base_url.endswith("/wiki"):
        base_url = f"{base_url}/wiki"
    if web_base_url and not web_base_url.endswith("/wiki"):
        web_base_url = f"{web_base_url}/wiki"
    username = (os.environ.get("CONFLUENCE_USERNAME") or os.environ.get("CONFLUENCE_SCOPED_USERNAME") or "").strip()
    token = (os.environ.get("CONFLUENCE_API_TOKEN") or os.environ.get("CONFLUENCE_SCOPED_API_TOKEN") or "").strip()
    if not (base_url and username and token):
        raise RuntimeError(
            "Confluence 認証情報が .env に見つかりません "
            "(CONFLUENCE_URL / CONFLUENCE_USERNAME / CONFLUENCE_API_TOKEN)。"
        )

    auth = (username, token)
    session = requests.Session()
    space_id = _get_space_id(session, base_url, auth, space_key)
    if not space_id:
        print(f"[ERROR] スペース {space_key!r} が見つかりませんでした。", file=sys.stderr)
        return 2

    reg_entries = load_registry_entries(reg_paths, default_space_key=space_key) if reg_paths else []
    if reg_paths:
        print(f"[INFO] レジストリ読み込み: {len(reg_entries)} 件 ({', '.join(reg_paths)})", file=sys.stderr)

    pages = _fetch_space_pages_adf(
        session,
        base_url,
        auth,
        space_id,
        max_pages=(args.max_pages or None),
        progress_label=space_key,
    )

    def _verify_page_exists(cid: str) -> bool:
        r = _http_request_with_retry(
            session,
            "get",
            f"{base_url}/api/v2/pages/{cid}",
            auth=auth,
            timeout=20,
        )
        if r.status_code != 200:
            return False
        return str((r.json() or {}).get("status") or "").lower() == "current"

    findings = classify_and_collect_undefined_links(
        pages,
        space_key=space_key,
        web_base_url=web_base_url,
        registry_entries=reg_entries,
        verify_page_exists=_verify_page_exists,
    )

    counts_by_cls: Dict[str, int] = defaultdict(int)
    for r in findings:
        counts_by_cls[r["classification"]] += 1
    src_pages_cnt = len({r["source_id"] for r in findings})
    print(f"スキャン完了: {len(pages)} ページ / UNDEFINED リンク: {len(findings)} 件（対象ページ: {src_pages_cnt} 件）")
    for cls_name in ("AUTO_FIX_PAGE", "AUTO_FIX_AGG_ROW", "AMBIGUOUS", "CANDIDATE_LIVE_ONLY", "NOT_FOUND"):
        print(f"  - {cls_name:20s}: {counts_by_cls.get(cls_name, 0)} 件")

    for r in findings:
        extra = f"  [{r['note']}]" if r["note"] else ""
        if r["candidates"] and r["classification"] in ("AMBIGUOUS", "CANDIDATE_LIVE_ONLY", "NOT_FOUND"):
            extra += f"  cands={r['candidates']}"
        print(
            f"[{r['classification']}] [{r['source_title']}] (ID:{r['source_id']}) -> "
            f"space={r['target_space_key']} title={r['target_title']!r} (x{r['count']}){extra}"
        )

    if args.apply:
        if not reg_paths:
            print("[ERROR] --apply には --registry または --project が必要です。", file=sys.stderr)
            return 2
        fixable = [r for r in findings if r["classification"] in ("AUTO_FIX_PAGE", "AUTO_FIX_AGG_ROW")]
        if fixable:
            upd_cnt, fail_cnt = apply_fixes(session, base_url, auth, space_key, findings)
            print(f"自動修正完了: 更新ページ={upd_cnt} 件, 失敗={fail_cnt} 件")
            if fail_cnt > 0:
                return 1
        else:
            print("自動修正対象（AUTO_FIX_PAGE / AUTO_FIX_AGG_ROW）はありませんでした。")

    if args.csv:
        out_dir = os.path.dirname(os.path.abspath(args.csv))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(args.csv, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=[
                    "classification",
                    "source_id",
                    "source_title",
                    "source_url",
                    "target_space_key",
                    "target_title",
                    "count",
                    "adf_node_types",
                    "fix_mode",
                    "fix_url",
                    "fix_target_title",
                    "candidates",
                    "note",
                    "applied",
                ],
            )
            writer.writeheader()
            writer.writerows(findings)
        print(f"CSV を出力しました: {args.csv}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
