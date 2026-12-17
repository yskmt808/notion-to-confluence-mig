#!/usr/bin/env python3
"""分割ZIPのファイル名・ディレクトリ構造のみを数秒で高速診断するスクリプト（HTMLパースなし）。

MISSING / MISPLACED が大量に発生した際、50分かかるフル解析を待たずに
「どの階層の親HTMLが欠けているか」「重複名・短縮UUIDフォルダがどう分かれているか」を特定します。
"""

from __future__ import annotations

import argparse
import glob
import os
import posixpath
import re
import sys
import unicodedata
import zipfile
from collections import defaultdict
from typing import Dict, List, Optional, Set, Tuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from src.html_extractor import HtmlZipExtractor, UUID_PATTERN, normalize_id


def _clean_title(stem: str) -> str:
    s = stem[:-4] if stem.endswith("_all") else stem
    uids = UUID_PATTERN.findall(s)
    if uids:
        idx = s.rfind(uids[-1])
        if idx > 0:
            s = s[:idx].rstrip(" _-")
    return s.strip() or stem


def main() -> int:
    parser = argparse.ArgumentParser(description="分割ZIP構造の高速診断（HTMLパースなし）")
    parser.add_argument("--zip-dir", required=True, help="ZIPディレクトリパス")
    parser.add_argument("--root", required=True, help="ルートページ名または32桁ID")
    parser.add_argument("--grep", default="", help="詳細表示するパス部分文字列（例: 楽々チェックシート）")
    args = parser.parse_args()

    zip_paths = sorted(glob.glob(os.path.join(args.zip_dir, "*.zip")))
    if not zip_paths:
        print(f"ZIPが見つかりません: {args.zip_dir}")
        return 1

    root_uids = UUID_PATTERN.findall(args.root)
    root_id = normalize_id(root_uids[-1]) if root_uids else None
    root_title = args.root.strip()

    all_entries: List[Tuple[str, str]] = []  # (zip_name, norm_path)
    all_dirs: Set[str] = set()
    dir_file_counts: Dict[str, int] = defaultdict(int)
    html_by_norm_dir: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    csv_by_norm_dir: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    candidate_dir_to_parents: Dict[str, List[Tuple[str, str]]] = defaultdict(list)

    for zp in zip_paths:
        zname = os.path.basename(zp)
        with zipfile.ZipFile(zp, "r") as zf:
            for info in zf.infolist():
                raw = info.filename
                p = unicodedata.normalize("NFC", posixpath.normpath(raw.rstrip("/")))
                if not p or p == ".":
                    continue
                if info.is_dir() or raw.endswith("/"):
                    all_dirs.add(p)
                    continue
                parent = posixpath.dirname(p)
                while parent and parent != ".":
                    all_dirs.add(parent)
                    parent = posixpath.dirname(parent)
                if p.endswith(".html") or p.endswith(".csv"):
                    all_entries.append((zname, p))
                    d = posixpath.dirname(p)
                    dir_file_counts[d] += 1
                    if p.endswith(".html"):
                        html_by_norm_dir[d].append((zname, p))
                        for cand in HtmlZipExtractor._compute_child_dir_candidates(p):
                            cand_n = unicodedata.normalize("NFC", cand.rstrip("/"))
                            candidate_dir_to_parents[cand_n].append((zname, p))
                    else:
                        csv_by_norm_dir[d].append((zname, p))
                        fake_h = re.sub(r"_all$", "", posixpath.splitext(p)[0]) + ".html"
                        for cand in HtmlZipExtractor._compute_child_dir_candidates(fake_h):
                            cand_n = unicodedata.normalize("NFC", cand.rstrip("/"))
                            candidate_dir_to_parents[cand_n].append((zname, p))

    # ルートプレフィックス検出
    root_prefixes: Set[str] = set()
    for _, p in all_entries:
        base = posixpath.basename(p)
        uids = UUID_PATTERN.findall(base)
        nid = normalize_id(uids[-1]) if uids else None
        title = _clean_title(posixpath.splitext(base)[0])
        if (root_id and nid == root_id) or (not root_id and title.lower() == root_title.lower()):
            parent_d = posixpath.dirname(p)
            root_prefixes.add((posixpath.join(parent_d, title) if parent_d != "." else title) + "/")
            for cand in HtmlZipExtractor._compute_child_dir_candidates(p):
                root_prefixes.add(unicodedata.normalize("NFC", cand))

    under_root = [(zn, p) for zn, p in all_entries if any(p.startswith(pref) for pref in root_prefixes)]
    print(f"ZIP数: {len(zip_paths)} / 全HTML・CSV: {len(all_entries)} / 指定ルート配下: {len(under_root)}")
    print(f"ルートプレフィックス: {sorted(root_prefixes)}")

    # 1. 指定ルート配下で「親候補が1つも見つからないディレクトリ」を集計
    unmatched_dirs: List[Tuple[int, str]] = []
    ambiguous_dirs: List[Tuple[int, str, int]] = []
    for d in sorted(all_dirs):
        if not any((d + "/").startswith(pref) or d == pref.rstrip("/") for pref in root_prefixes):
            continue
        cnt = dir_file_counts.get(d, 0)
        if cnt == 0:
            continue
        parents = candidate_dir_to_parents.get(d, [])
        if not parents:
            unmatched_dirs.append((cnt, d))
        elif len({p for _, p in parents}) > 1:
            ambiguous_dirs.append((cnt, d, len({p for _, p in parents})))

    unmatched_dirs.sort(reverse=True)
    ambiguous_dirs.sort(reverse=True)

    print("\n--- 親HTML/CSVが見つからないフォルダ (直接ファイル数降順 Top 20) ---")
    for cnt, d in unmatched_dirs[:20]:
        sample = (html_by_norm_dir.get(d) or csv_by_norm_dir.get(d) or [("", "")])[0]
        print(f"  [{cnt:6d} files] {d}  (例: {sample[0]} :: {posixpath.basename(sample[1])})")

    print("\n--- 同名親候補が複数競合しているフォルダ (直接ファイル数降順 Top 20) ---")
    for cnt, d, pcnt in ambiguous_dirs[:20]:
        parents = sorted({f"{zn}:{posixpath.basename(pp)}" for zn, pp in candidate_dir_to_parents[d]})[:3]
        print(f"  [{cnt:6d} files, 親候補={pcnt}] {d}  <- {parents}")

    # 2. CSVとHTMLの対応が片側のみのDB（単独CSV、またはHTMLのみ）
    standalone_csv_under_root = []
    for d, clist in csv_by_norm_dir.items():
        if not any((d + "/").startswith(pref) for pref in root_prefixes):
            continue
        h_ids = {
            normalize_id(UUID_PATTERN.findall(posixpath.basename(hp))[-1])
            for _, hp in html_by_norm_dir.get(d, [])
            if UUID_PATTERN.findall(posixpath.basename(hp))
        }
        for zn, cp in clist:
            if cp.endswith("_all.csv"):
                continue
            cuids = UUID_PATTERN.findall(posixpath.basename(cp))
            cid = normalize_id(cuids[-1]) if cuids else None
            if cid and cid not in h_ids:
                standalone_csv_under_root.append((zn, cp, cid))

    print(f"\n--- 指定ルート配下の単独CSV（対応HTMLが同フォルダにないDB）: {len(standalone_csv_under_root)} 件 ---")
    for zn, cp, cid in standalone_csv_under_root[:20]:
        print(f"  {zn} :: {cp} (id={cid})")

    if args.grep:
        kw = unicodedata.normalize("NFC", args.grep)
        matched = [(zn, p) for zn, p in all_entries if kw in p]
        print(f"\n--- '--grep {kw}' 一致エントリ: {len(matched)} 件 ---")
        by_zip_dir: Dict[Tuple[str, str, str], int] = defaultdict(int)
        for zn, p in matched:
            ext = posixpath.splitext(p)[1]
            by_zip_dir[(zn, posixpath.dirname(p), ext)] += 1
        for (zn, d, ext), cnt in sorted(by_zip_dir.items())[:30]:
            print(f"  [{cnt:5d} {ext}] {zn} :: {d}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
