#!/usr/bin/env python3
"""
Confluence ページ本文 (Storage Format) 内の <ac:link><ri:page .../></ac:link> を
読み取り専用で検索・周辺コンテキスト表示する診断スクリプト。

使用例:
  python scripts/inspect_page_ri_links.py <PAGE_ID> --target "<対象タイトルの一部>"
  python scripts/inspect_page_ri_links.py <PAGE_ID> --prev --target "<対象タイトルの一部>"
  python scripts/inspect_page_ri_links.py <PAGE_ID> --version 5 --target "<対象タイトルの一部>"
  python scripts/inspect_page_ri_links.py <PAGE_ID> --limit 30
"""

from __future__ import annotations

import argparse
import html
import os
import re
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.repair_failed_attachments import _build_confluence_clients  # noqa: E402

_AC_LINK_RE = re.compile(r"<ac:link\b[^>]*>.*?</ac:link>", re.IGNORECASE | re.DOTALL)
_RI_PAGE_RE = re.compile(r"<ri:page\b[^>]*/>", re.IGNORECASE)
_ATTR_TITLE_RE = re.compile(r'ri:content-title="([^"]*)"', re.IGNORECASE)
_ATTR_SPACE_RE = re.compile(r'ri:space-key="([^"]*)"', re.IGNORECASE)
_ATTR_ANCHOR_RE = re.compile(r'ac:anchor="([^"]*)"', re.IGNORECASE)
_LINK_BODY_RE = re.compile(r"<ac:link-body>(.*?)</ac:link-body>", re.IGNORECASE | re.DOTALL)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_EXPAND_OPEN_RE = re.compile(
    r'<ac:structured-macro\b[^>]*ac:name="expand"[^>]*>.*?<ac:parameter\b[^>]*ac:name="title"[^>]*>(.*?)</ac:parameter>',
    re.IGNORECASE | re.DOTALL,
)
_EXPAND_MACRO_RE = re.compile(r'<ac:structured-macro\b[^>]*ac:name="expand"[^>]*>|</ac:structured-macro>', re.IGNORECASE)
_HEADING_RE = re.compile(r"<h([2-6])\b[^>]*>(.*?)</h\1>", re.IGNORECASE | re.DOTALL)
_ANCHOR_MACRO_RE = re.compile(
    r'<ac:structured-macro\b[^>]*ac:name="anchor"[^>]*>\s*<ac:parameter\b[^>]*>\s*([^<]+?)\s*</ac:parameter>\s*</ac:structured-macro>',
    re.IGNORECASE | re.DOTALL,
)


def _clean_text(raw_html: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(_TAG_STRIP_RE.sub(" ", raw_html or ""))).strip()


def _find_enclosing_expand(body: str, pos: int) -> str:
    """pos より手前で開かれて閉じていない最も内側の expand タイトル（簡易推定）を返す。"""
    stack: list[tuple[int, str]] = []
    # ネストする expand/structured-macro の厳密な追跡は重いので直近の expand 開始をスタック化
    macro_token_re = re.compile(r"<ac:structured-macro\b[^>]*>|</ac:structured-macro>", re.IGNORECASE)
    for m in macro_token_re.finditer(body, 0, pos):
        tok = m.group(0)
        if tok.lower().startswith("<ac:structured-macro"):
            is_exp = 'ac:name="expand"' in tok.lower()
            title = ""
            if is_exp:
                mt = _EXPAND_OPEN_RE.match(body, m.start())
                if mt:
                    title = _clean_text(mt.group(1))
            stack.append((1 if is_exp else 0, title))
        elif stack:
            stack.pop()
    for is_exp, title in reversed(stack):
        if is_exp:
            return title or "(無題expand)"
    return ""


def _fetch_page_for_inspect(client, page_id: str, version: int | None = None, prev: bool = False):
    """現在バージョン、または --prev / --version で指定された過去バージョンの Storage Format を取得する。"""
    if version is None and not prev:
        return client.get_page_by_id(page_id, expand="body.storage,version,space,title"), None

    cur = client.get_page_by_id(page_id, expand="version,space,title")
    if not cur:
        return None, None
    cur_ver = int(((cur.get("version") or {}).get("number")) or 0)
    target_ver = (cur_ver - 1) if prev else int(version or 0)
    if target_ver <= 0:
        raise ValueError(f"無効なバージョン番号です: target_ver={target_ver} (current=v{cur_ver})")
    if target_ver == cur_ver:
        return client.get_page_by_id(page_id, expand="body.storage,version,space,title"), cur_ver
    if target_ver > cur_ver:
        raise ValueError(f"指定バージョンが現在より新しいです: target_ver=v{target_ver} > current=v{cur_ver}")

    url = f"{client.base_url}/rest/api/content/{page_id}"
    res = client._http_request(
        "get",
        url,
        action=f"get_page_version({page_id},v{target_ver})",
        params={"status": "historical", "version": target_ver, "expand": "body.storage,version,space,title"},
        auth=client.auth,
        timeout=30,
    )
    if res.status_code != 200:
        print(f"❌ 過去バージョン取得失敗: page_id={page_id}, v{target_ver}, HTTP {res.status_code} - {res.text[:200]}")
        return None, cur_ver
    return res.json(), cur_ver


def inspect_ri_links(
    page_id: str,
    target: str = "",
    context_chars: int = 250,
    limit: int = 50,
    version: int | None = None,
    prev: bool = False,
    missing_space_only: bool = False,
) -> int:
    client, _ = _build_confluence_clients()
    try:
        page, cur_ver = _fetch_page_for_inspect(client, page_id, version=version, prev=prev)
    except ValueError as e:
        print(f"❌ {e}")
        return 1
    if not page:
        print(f"❌ ページを取得できませんでした: page_id={page_id}")
        return 1

    title = page.get("title") or ""
    space_key = ((page.get("space") or {}).get("key")) or ""
    ver = ((page.get("version") or {}).get("number")) or "?"
    body = (((page.get("body") or {}).get("storage") or {}).get("value")) or ""

    cur_info = f" (current=v{cur_ver})" if (cur_ver is not None and str(ver) != str(cur_ver)) else ""
    print(f"=== PAGE: {title} (id={page_id}, space={space_key}, v{ver}{cur_info}, len={len(body)}) ===")
    target_cf = (target or "").strip().casefold()

    hits = 0
    with_space = 0
    without_space = 0
    for m in _AC_LINK_RE.finditer(body):
        frag = m.group(0)
        if not _RI_PAGE_RE.search(frag):
            continue
        mt = _ATTR_TITLE_RE.search(frag)
        ms = _ATTR_SPACE_RE.search(frag)
        ma = _ATTR_ANCHOR_RE.search(frag)
        mb = _LINK_BODY_RE.search(frag)
        ri_title = html.unescape(mt.group(1)) if mt else ""
        ri_space = html.unescape(ms.group(1)) if ms else ""
        ac_anchor = html.unescape(ma.group(1)) if ma else ""
        body_text = _clean_text(mb.group(1)) if mb else ""
        if target_cf and (target_cf not in ri_title.casefold() and target_cf not in body_text.casefold()):
            continue
        if missing_space_only and ri_space:
            continue

        if ri_space:
            with_space += 1
        else:
            without_space += 1

        hits += 1
        if hits > limit:
            print(f"... (limit={limit} 件で打ち切り)")
            break

        start, end = m.start(), m.end()
        pre_wide = body[max(0, start - 2000):start]
        headings = _HEADING_RE.findall(pre_wide)
        nearest_heading = _clean_text(headings[-1][1])[:80] if headings else "-"
        anchors = _ANCHOR_MACRO_RE.findall(pre_wide)
        nearest_anchor = anchors[-1].strip() if anchors else "-"
        in_unresolved = "unresolved-start:" in body[max(0, start - 300):start]
        enclosing_expand = _find_enclosing_expand(body, start)

        ctx_before = body[max(0, start - context_chars):start]
        ctx_after = body[end:min(len(body), end + context_chars)]
        print(f"\n[{hits}] ri:content-title={ri_title!r} | ri:space-key={ri_space!r} | ac:anchor={ac_anchor!r} | link-body={body_text!r}")
        print(f"    section_heading={nearest_heading!r} | prev_anchor={nearest_anchor!r} | in_unresolved_marker={in_unresolved} | enclosing_expand={enclosing_expand!r}")
        print(f"    LINK: {frag}")
        print(f"    CTX : ...{ctx_before}[[HERE]]{ctx_after}...")

    print(f"\n=== 合計マッチ: {hits} 件 (ri:space-key あり={with_space}, なし={without_space}) ===")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Confluence ページ内の <ri:page> リンクと周辺構造を読み取り専用で診断する")
    parser.add_argument("page_id", help="対象の Confluence page_id")
    parser.add_argument("--target", default="", help="ri:content-title / link-body の部分一致フィルタ")
    parser.add_argument("--context", type=int, default=200, help="前後表示文字数（既定: 200）")
    parser.add_argument("--limit", type=int, default=50, help="最大表示件数（既定: 50）")
    ver_group = parser.add_mutually_exclusive_group()
    ver_group.add_argument("--prev", action="store_true", help="1 つ前のバージョン（current - 1）を取得して診断する")
    ver_group.add_argument("--version", type=int, default=None, help="指定した過去バージョン番号を取得して診断する")
    parser.add_argument("--missing-space-only", action="store_true", help="ri:space-key が無いリンクのみ表示する")
    args = parser.parse_args()
    return inspect_ri_links(
        str(args.page_id).strip(),
        target=args.target,
        context_chars=args.context,
        limit=args.limit,
        version=args.version,
        prev=args.prev,
        missing_space_only=args.missing_space_only,
    )


if __name__ == "__main__":
    raise SystemExit(main())
