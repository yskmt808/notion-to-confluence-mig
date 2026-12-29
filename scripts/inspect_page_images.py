#!/usr/bin/env python3
"""
Confluence ページの添付ファイル一覧と本文内の <ac:image> / 添付参照を
読み取り専用で一覧表示する診断スクリプト（署名クエリ・トークンは出力しない）。

使用例:
  python scripts/inspect_page_images.py <PAGE_ID>
"""

from __future__ import annotations

import argparse
import html
import os
import re
import sys
import unicodedata
import urllib.parse

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.repair_failed_attachments import (  # noqa: E402
    _build_confluence_clients,
    _resolve_existing_attachments_meta,
)

_IMG_RE = re.compile(r"<ac:image\b[^>]*>.*?</ac:image>", re.IGNORECASE | re.DOTALL)
_ANCHOR_RE = re.compile(
    r'<ac:structured-macro\b[^>]*ac:name="anchor"[^>]*>\s*<ac:parameter\b[^>]*>\s*([^<]+?)\s*</ac:parameter>\s*</ac:structured-macro>',
    re.IGNORECASE | re.DOTALL,
)
_ATT_TAG_RE = re.compile(r'ri:filename="([^"]+)"', re.IGNORECASE)
_URL_TAG_RE = re.compile(r'ri:value="([^"]+)"', re.IGNORECASE)
_NOTE_RE = re.compile(
    r'<ac:structured-macro\b[^>]*ac:name="note"[^>]*>.*?</ac:structured-macro>',
    re.IGNORECASE | re.DOTALL,
)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def inspect_page(page_id: str) -> int:
    client, _ = _build_confluence_clients()
    meta = _resolve_existing_attachments_meta(client, page_id)
    page = client.get_page_by_id(page_id, expand="body.storage,version,space,title")
    if not page:
        print(f"❌ ページを取得できませんでした: page_id={page_id}")
        return 1

    title = page.get("title") or ""
    space_key = ((page.get("space") or {}).get("key")) or ""
    ver = ((page.get("version") or {}).get("number")) or "?"
    body = (((page.get("body") or {}).get("storage") or {}).get("value")) or ""

    print(f"=== PAGE: {title} (id={page_id}, space={space_key}, v{ver}) ===")
    print(f"\nATTACHMENTS ({len(meta)} 件):")
    for fn, info in sorted(meta.items()):
        print(f"  - {fn} | id={info.get('id') or '?'} | size={info.get('file_size')} | mime={info.get('media_type') or '?'}")

    # 参照されているファイル名カウント（どの添付が重複参照/未参照か確認）
    ref_counts: dict[str, int] = {}
    img_matches = list(_IMG_RE.finditer(body))
    print(f"\nIMAGES ({len(img_matches)} 箇所):")
    for idx, m in enumerate(img_matches, start=1):
        frag = m.group(0)
        prefix = body[max(0, m.start() - 300):m.start()]
        anchors = _ANCHOR_RE.findall(prefix)
        anchor_hint = f" (prev_anchor={anchors[-1].strip()})" if anchors else ""

        ma = _ATT_TAG_RE.search(frag)
        mu = _URL_TAG_RE.search(frag)
        if ma:
            raw_fn = html.unescape(ma.group(1))
            nfc_fn = unicodedata.normalize("NFC", raw_fn)
            ref_counts[nfc_fn] = ref_counts.get(nfc_fn, 0) + 1
            info = meta.get(nfc_fn)
            norm_note = " [NFD->NFC]" if raw_fn != nfc_fn else ""
            if info is None:
                status = "MISSING_ATTACHMENT"
            elif info.get("file_size") == 0:
                status = "EMPTY_0B"
            elif not str(info.get("media_type") or "").startswith("image/"):
                status = f"NON_IMAGE_MIME({info.get('media_type') or '?'})"
            else:
                status = f"OK(size={info.get('file_size')}, mime={info.get('media_type')})"
            print(f"  [{idx}] ri:attachment = {raw_fn}{norm_note} -> {status}{anchor_hint}")
        elif mu:
            raw_u = html.unescape(mu.group(1))
            pu = urllib.parse.urlparse(raw_u)
            clean_path = urllib.parse.unquote(pu.path or "")
            print(f"  [{idx}] ri:url = {pu.scheme}://{pu.netloc}{clean_path}{anchor_hint}")
        else:
            snippet = re.sub(r"\s+", " ", frag)[:160]
            print(f"  [{idx}] OTHER = {snippet}{anchor_hint}")

    unused = [fn for fn in sorted(meta.keys()) if fn not in ref_counts]
    if unused:
        print(f"\nUNREFERENCED_BY_IMAGE_TAG ({len(unused)} 件):")
        for fn in unused:
            info = meta[fn]
            print(f"  - {fn} | size={info.get('file_size')} | mime={info.get('media_type') or '?'}")

    notes = []
    for nm in _NOTE_RE.finditer(body):
        txt = re.sub(r"\s+", " ", html.unescape(_TAG_STRIP_RE.sub(" ", nm.group(0)))).strip()
        if any(kw in txt for kw in ("未収録", "画像", "添付", "取り込め", "未対応", "PDF", "動画", "音声")):
            notes.append(txt[:200])
    if notes:
        print(f"\nRELATED_NOTES ({len(notes)} 件):")
        for idx, t in enumerate(notes, start=1):
            print(f"  [{idx}] {t}")

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Confluence ページの画像・添付ファイル状態を読み取り専用で診断する")
    parser.add_argument("page_id", help="対象の Confluence page_id")
    args = parser.parse_args()
    return inspect_page(str(args.page_id).strip())


if __name__ == "__main__":
    raise SystemExit(main())
