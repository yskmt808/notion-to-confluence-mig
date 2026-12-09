#!/usr/bin/env python3
"""Confluence の指定ページ/DBをルートとするサブツリーを、深さ優先（帰りがけ順: 子→親）で削除するスクリプト。

デフォルトは DRY-RUN（削除順序の一覧表示のみ）で動作し、--apply 指定時に削除を実行します。
"""

import argparse
import os
import sys
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Set, Tuple

import requests
from dotenv import load_dotenv


def _normalize_base_url(raw_url: str) -> str:
    u = (raw_url or "").strip().rstrip("/")
    if u and not u.endswith("/wiki"):
        u = f"{u}/wiki"
    return u


def _resolve_next_url(base_url: str, next_link: str) -> str:
    if next_link.startswith(("http://", "https://")):
        return next_link
    parsed = urllib.parse.urlparse(base_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if next_link.startswith("/wiki/"):
        return f"{origin}{next_link}"
    if next_link.startswith("/"):
        return f"{base_url}{next_link}"
    return f"{base_url}/{next_link}"


def detect_node_info(
    base_url: str,
    auth: Tuple[str, str],
    node_id: str,
) -> Tuple[str, str]:
    """指定IDが page / database / folder のどれかとタイトルを判定する。"""
    for ntype, endpoint in (
        ("page", f"{base_url}/api/v2/pages/{node_id}"),
        ("database", f"{base_url}/api/v2/databases/{node_id}"),
        ("folder", f"{base_url}/api/v2/folders/{node_id}"),
    ):
        res = requests.get(endpoint, auth=auth, timeout=20)
        if res.status_code == 200:
            data = res.json() or {}
            return ntype, str(data.get("title") or node_id)

    v1_res = requests.get(f"{base_url}/rest/api/content/{node_id}", auth=auth, timeout=20)
    if v1_res.status_code == 200:
        data = v1_res.json() or {}
        return str(data.get("type") or "page"), str(data.get("title") or node_id)

    raise RuntimeError(f"Confluence ノード (ID: {node_id}) が見つかりません (HTTP {v1_res.status_code})。")


def get_direct_children(
    base_url: str,
    auth: Tuple[str, str],
    node_id: str,
    node_type: str,
) -> List[Dict[str, str]]:
    """指定ページ/DB/フォルダの直下の子要素一覧を取得する（v2 direct-children 優先、v1 フォールバック）。"""
    v2_segment = {
        "page": "pages",
        "database": "databases",
        "folder": "folders",
    }.get(node_type, "pages")
    next_url: Optional[str] = f"{base_url}/api/v2/{v2_segment}/{node_id}/direct-children?limit=250"
    visited_urls: Set[str] = set()
    children: List[Dict[str, str]] = []
    v2_failed = False

    while next_url and next_url not in visited_urls:
        visited_urls.add(next_url)
        res = requests.get(next_url, auth=auth, timeout=30)
        if res.status_code == 429:
            wait_sec = min(float(res.headers.get("Retry-After") or 2.0), 30.0)
            time.sleep(wait_sec)
            visited_urls.discard(next_url)
            continue
        if not res.ok:
            v2_failed = True
            break
        data = res.json() or {}
        for item in (data.get("results") or []):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            children.append({
                "id": str(item["id"]),
                "type": str(item.get("type") or "page").lower(),
                "title": str(item.get("title") or item["id"]),
            })
        next_link = (data.get("_links") or {}).get("next")
        next_url = _resolve_next_url(base_url, next_link) if next_link else None

    if not v2_failed:
        return children

    # v1 フォールバック（ページ配下の子ページ取得）
    v1_children: List[Dict[str, str]] = []
    v1_url: Optional[str] = f"{base_url}/rest/api/content/{node_id}/child/page?limit=200"
    v1_visited: Set[str] = set()
    while v1_url and v1_url not in v1_visited:
        v1_visited.add(v1_url)
        r_v1 = requests.get(v1_url, auth=auth, timeout=30)
        if not r_v1.ok:
            break
        d_v1 = r_v1.json() or {}
        for item in (d_v1.get("results") or []):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            v1_children.append({
                "id": str(item["id"]),
                "type": str(item.get("type") or "page").lower(),
                "title": str(item.get("title") or item["id"]),
            })
        nl = (d_v1.get("_links") or {}).get("next")
        v1_url = _resolve_next_url(base_url, nl) if nl else None
    return v1_children


def collect_dfs_post_order(
    base_url: str,
    auth: Tuple[str, str],
    root_id: str,
    keep_root: bool = False,
) -> List[Dict[str, Any]]:
    """ルートから深さ優先探索（帰りがけ順: 子→親）で削除対象リストを構築する。"""
    root_type, root_title = detect_node_info(base_url, auth, root_id)
    visited: Set[str] = set()
    deletion_order: List[Dict[str, Any]] = []

    def _dfs(nid: str, ntype: str, title: str, depth: int) -> None:
        if nid in visited:
            return
        visited.add(nid)
        for ch in get_direct_children(base_url, auth, nid, ntype):
            _dfs(ch["id"], ch["type"], ch["title"], depth + 1)
        if depth == 0 and keep_root:
            return
        deletion_order.append({
            "id": nid,
            "type": ntype,
            "title": title,
            "depth": depth,
        })

    _dfs(str(root_id), root_type, root_title, 0)
    return deletion_order


def delete_confluence_node(
    base_url: str,
    auth: Tuple[str, str],
    node_id: str,
    node_type: str,
    max_retries: int = 4,
) -> bool:
    """単一の Confluence ページ/DB/フォルダを削除する（429/5xx リトライ対応）。"""
    if node_type == "database":
        url = f"{base_url}/api/v2/databases/{node_id}"
    elif node_type == "folder":
        url = f"{base_url}/api/v2/folders/{node_id}"
    else:
        url = f"{base_url}/rest/api/content/{node_id}"

    for attempt in range(max_retries):
        res = requests.delete(url, auth=auth, timeout=30)
        if res.status_code in (200, 204, 404):
            return True
        if res.status_code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
            wait_sec = min(2.0 * (2 ** attempt), 20.0)
            if res.status_code == 429:
                try:
                    wait_sec = max(wait_sec, min(float(res.headers.get("Retry-After") or 0), 30.0))
                except (TypeError, ValueError):
                    pass
            time.sleep(wait_sec)
            continue
        return False
    return False


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(
        description="Confluence の指定サブツリーを深さ優先（子→親）で削除するスクリプト"
    )
    parser.add_argument("page_id", help="削除対象サブツリーのルート Confluence ページ/DB ID")
    parser.add_argument(
        "--keep-root",
        action="store_true",
        help="ルートページ自体は残し、配下の子孫のみを削除する",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="実際に削除を実行する（未指定時は DRY-RUN）",
    )
    parser.add_argument("--url", type=str, default=os.getenv("CONFLUENCE_API_URL") or os.getenv("CONFLUENCE_URL") or "")
    parser.add_argument("--user", type=str, default=os.getenv("CONFLUENCE_USERNAME") or os.getenv("CONFLUENCE_SCOPED_USERNAME") or "")
    parser.add_argument("--token", type=str, default=os.getenv("CONFLUENCE_API_TOKEN") or os.getenv("CONFLUENCE_SCOPED_API_TOKEN") or "")
    args = parser.parse_args()

    base_url = _normalize_base_url(args.url)
    user = (args.user or "").strip()
    token = (args.token or "").strip()
    if not base_url or not user or not token:
        print("❌ Confluence の URL / ユーザー名 / API トークン（.env または引数）が不足しています。")
        return 1

    auth = (user, token)
    plan = collect_dfs_post_order(base_url, auth, str(args.page_id).strip(), keep_root=args.keep_root)

    print(f"\n🗑️ Confluence サブツリー削除計画 (深さ優先・子→親 / 計 {len(plan)} 件)")
    print("=" * 75)
    for idx, item in enumerate(plan, 1):
        indent = "  " * item["depth"]
        print(f"  {idx:>4}. {indent}[{item['type']}] {item['title']} (ID: {item['id']}, depth={item['depth']})")
    print("=" * 75)

    if not args.apply:
        print("💡 DRY-RUN のため削除は行っていません。実行するには --apply を付けて再実行してください。")
        return 0

    deleted = 0
    failed = 0
    total = len(plan)
    for idx, item in enumerate(plan, 1):
        ok = delete_confluence_node(base_url, auth, item["id"], item["type"])
        if ok:
            deleted += 1
            print(f"  ✓ [{idx}/{total}] 削除完了: [{item['type']}] {item['title']} (ID: {item['id']})")
        else:
            failed += 1
            print(f"  ❌ [{idx}/{total}] 削除失敗: [{item['type']}] {item['title']} (ID: {item['id']})")

    print(f"\n完了: 削除成功 {deleted} 件 / 失敗 {failed} 件")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
