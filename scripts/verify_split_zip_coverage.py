#!/usr/bin/env python3
"""分割ZIPエクスポートの取り込み漏れ・謎フォルダ検査スクリプト。

指定した複数の分割ZIP（またはZIPディレクトリ）と、Notionでエクスポート指示した
唯一のルートページ（タイトルまたはページID/URL）を入力として、以下を検証・レポートします:

1. ZIP内の全HTML/CSVエントリの棚卸し（ID・深度・パス）
2. 親HTML/CSVが存在しない「ディレクトリのみの祖先フォルダ（謎フォルダ）」の検出と内訳表示
3. MultiZipExtractor による統合ツリー構築結果の確認（ルート一致・余剰ルート有無）
4. 指定ルート配下の全HTML/DB CSVが漏れなく統合ツリーに取り込まれているかの突合
5. 指定ルート外のHTML/CSV（外部リンクDBや権限欠落サブツリー等）の分類表示
"""

from __future__ import annotations

import argparse
import glob
import json
import logging
import os
import posixpath
import sys
import zipfile
from collections import defaultdict
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

# リポジトリルートをパスに追加
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from src.extractor import PageNode
from src.html_extractor import MultiZipExtractor, UUID_PATTERN, expand_bundle_zips, normalize_id


@dataclass
class RawZipEntry:
    zip_name: str
    zip_path: str
    entry_path: str
    kind: str  # "html" | "csv"
    depth: int
    norm_id: Optional[str]
    title: str
    is_all_csv: bool = False


def _clean_title_from_stem(stem: str) -> str:
    """ファイル名（拡張子なし）から末尾のNotion UUID等を除いたタイトルを推定する。"""
    s = stem
    if s.endswith("_all"):
        s = s[:-4]
    uids = UUID_PATTERN.findall(s)
    if uids:
        last_uid = uids[-1]
        idx = s.rfind(last_uid)
        if idx > 0:
            s = s[:idx].rstrip(" _-")
    return s.strip() or stem


def _extract_id_from_path(entry_path: str) -> Optional[str]:
    base = posixpath.basename(entry_path)
    uids = UUID_PATTERN.findall(base)
    if uids:
        return normalize_id(uids[-1])
    return None


def _scan_zips(zip_paths: List[str]) -> Tuple[List[RawZipEntry], Set[str]]:
    """全ZIPをスキャンし、HTML/CSVエントリ一覧と全ディレクトリパス集合を返す。"""
    entries: List[RawZipEntry] = []
    all_dirs: Set[str] = set()

    for zp in zip_paths:
        zname = os.path.basename(zp)
        with zipfile.ZipFile(zp, "r") as zf:
            for info in zf.infolist():
                raw_name = info.filename
                norm_name = posixpath.normpath(raw_name.rstrip("/"))
                if not norm_name or norm_name == ".":
                    continue
                if info.is_dir() or raw_name.endswith("/"):
                    all_dirs.add(norm_name)
                    continue

                parent = posixpath.dirname(norm_name)
                while parent and parent != ".":
                    all_dirs.add(parent)
                    parent = posixpath.dirname(parent)

                lower = norm_name.lower()
                if lower.endswith(".html"):
                    kind = "html"
                elif lower.endswith(".csv"):
                    kind = "csv"
                else:
                    continue

                parts = [p for p in norm_name.split("/") if p]
                depth = max(0, len(parts) - 1)
                stem = posixpath.splitext(posixpath.basename(norm_name))[0]
                is_all_csv = kind == "csv" and stem.endswith("_all")
                entries.append(
                    RawZipEntry(
                        zip_name=zname,
                        zip_path=zp,
                        entry_path=norm_name,
                        kind=kind,
                        depth=depth,
                        norm_id=_extract_id_from_path(norm_name),
                        title=_clean_title_from_stem(stem),
                        is_all_csv=is_all_csv,
                    )
                )
    return entries, all_dirs


def _dir_matches_entry(dir_path: str, entry: RawZipEntry) -> bool:
    """Notionのフォルダ命名規則（UUIDなし、または短縮UUID付き）を考慮してディレクトリがエントリに対応するか判定する。"""
    if posixpath.dirname(dir_path) != posixpath.dirname(entry.entry_path):
        return False
    stem_path = posixpath.splitext(entry.entry_path)[0]
    if stem_path.endswith("_all"):
        stem_path = stem_path[:-4]
    if dir_path == stem_path:
        return True

    dir_base = posixpath.basename(dir_path)
    if dir_base == entry.title:
        return True

    # 重複名DBなどで "タイトル 4167-e63e" のように短縮UUIDが付くケース
    if entry.norm_id and dir_base.startswith(entry.title + " "):
        suffix = dir_base[len(entry.title) + 1 :].strip()
        if "-" in suffix:
            head, tail = suffix.split("-", 1)
            compact_id = entry.norm_id.replace("-", "")
            if head and tail and compact_id.startswith(head.lower()) and compact_id.endswith(tail.lower()):
                return True
    return False


def _find_directory_only_folders(
    entries: List[RawZipEntry],
    all_dirs: Set[str],
) -> Dict[str, List[RawZipEntry]]:
    """対応する .html / .csv がどのZIPにも存在しないディレクトリ（謎フォルダ）を抽出する。"""
    entries_by_parent: Dict[str, List[RawZipEntry]] = defaultdict(list)
    for e in entries:
        entries_by_parent[posixpath.dirname(e.entry_path)].append(e)

    mystery_dirs: Dict[str, List[RawZipEntry]] = {}
    for d in sorted(all_dirs):
        parent = posixpath.dirname(d)
        if any(_dir_matches_entry(d, e) for e in entries_by_parent.get(parent, [])):
            continue
        # 配下に直接または間接的にHTML/CSVがあるものだけを対象にする
        prefix = d + "/"
        children = [e for e in entries if e.entry_path.startswith(prefix)]
        if children:
            mystery_dirs[d] = children
    return mystery_dirs


def _parse_root_selector(root_arg: str) -> Tuple[Optional[str], str]:
    """--root 引数から (正規化ID or None, タイトル文字列) を返す。"""
    uids = UUID_PATTERN.findall(root_arg)
    norm_id = normalize_id(uids[-1]) if uids else None
    return norm_id, root_arg.strip()


def _find_target_root_dir_prefixes(
    entries: List[RawZipEntry],
    all_dirs: Set[str],
    root_id: Optional[str],
    root_title: str,
) -> Tuple[List[str], List[RawZipEntry]]:
    """ZIP内で指定ルートに対応するエントリおよび配下ディレクトリプレフィックスを特定する。"""
    matched_entries: List[RawZipEntry] = []
    prefixes: Set[str] = set()

    for e in entries:
        id_hit = bool(root_id and e.norm_id == root_id)
        title_hit = (not root_id) and (
            e.title == root_title or e.title.lower() == root_title.lower()
        )
        if id_hit or title_hit:
            matched_entries.append(e)
            for d in all_dirs:
                if _dir_matches_entry(d, e):
                    prefixes.add(d + "/")
            stem_path = posixpath.splitext(e.entry_path)[0]
            if stem_path.endswith("_all"):
                stem_path = stem_path[:-4]
            prefixes.add(stem_path + "/")
            parent_dir = posixpath.dirname(e.entry_path)
            title_dir = posixpath.join(parent_dir, e.title) if parent_dir and parent_dir != "." else e.title
            prefixes.add(title_dir + "/")

    # ルートのHTML/CSVが無くディレクトリ名だけ一致する場合もフォールバックで拾う
    if not prefixes:
        for d in sorted(all_dirs):
            base = posixpath.basename(d)
            d_uid = _extract_id_from_path(base)
            d_title = _clean_title_from_stem(base)
            if (root_id and d_uid == root_id) or (
                not root_id and d_title.lower() == root_title.lower()
            ):
                prefixes.add(d + "/")

    return sorted(prefixes), matched_entries


def _collect_subtree_nodes(root: PageNode) -> Dict[str, List[PageNode]]:
    """サブツリー内の全 PageNode を norm_id -> [PageNode, ...] で収集する。"""
    by_id: Dict[str, List[PageNode]] = defaultdict(list)

    def _walk(node: PageNode) -> None:
        nid = normalize_id(node.id) if node.id else ""
        if nid:
            by_id[nid].append(node)
        for ch in node.children or []:
            _walk(ch)

    _walk(root)
    return by_id


def _match_extracted_root(
    top_roots: List[PageNode],
    root_id: Optional[str],
    root_title: str,
) -> Optional[PageNode]:
    for r in top_roots:
        if root_id and normalize_id(r.id) == root_id:
            return r
    for r in top_roots:
        if r.title == root_title or r.title.lower() == root_title.lower():
            return r
    return None


def inspect_split_zips(
    zip_paths: List[str],
    root_selector: str,
    max_workers: Optional[int] = None,
) -> Dict[str, Any]:
    zip_paths = expand_bundle_zips(zip_paths)
    entries, all_dirs = _scan_zips(zip_paths)
    mystery_dirs = _find_directory_only_folders(entries, all_dirs)
    root_id, root_title = _parse_root_selector(root_selector)
    root_prefixes, root_raw_entries = _find_target_root_dir_prefixes(
        entries, all_dirs, root_id, root_title
    )

    def _is_under_target_root(e: RawZipEntry) -> bool:
        if e in root_raw_entries:
            return True
        return any(e.entry_path.startswith(p) for p in root_prefixes)

    under_root_entries = [e for e in entries if _is_under_target_root(e)]
    outside_root_entries = [e for e in entries if not _is_under_target_root(e)]

    # MultiZipExtractor で実際の統合ツリーを構築
    tree = MultiZipExtractor(zip_paths, max_workers=max_workers).extract_tree()
    if getattr(tree, "_is_virtual_container", False) or tree.id in ("multi_zip_root", "multi_block_root_page"):
        top_roots = list(tree.children or [])
    else:
        top_roots = [tree]

    target_root_node = _match_extracted_root(top_roots, root_id, root_title)
    extra_roots = [r for r in top_roots if r is not target_root_node]

    target_nodes_by_id: Dict[str, List[PageNode]] = (
        _collect_subtree_nodes(target_root_node) if target_root_node else {}
    )
    all_extracted_by_id: Dict[str, Tuple[PageNode, PageNode]] = {}
    for top in top_roots:
        for nid, nodes in _collect_subtree_nodes(top).items():
            all_extracted_by_id[nid] = (top, nodes[0])

    # ID単位で突合（_all.csv と通常 .csv の重複をまとめる）
    missing_under_root: List[Dict[str, Any]] = []
    misplaced_under_root: List[Dict[str, Any]] = []
    non_notion_attachment_files: List[Dict[str, Any]] = []
    covered_under_root_ids: Set[str] = set()

    seen_missing_keys: Set[str] = set()
    for e in under_root_entries:
        if not e.norm_id:
            # 32桁Notion UUIDを持たない .csv / .html はページ・DBではなくページに添付された一般ファイル
            non_notion_attachment_files.append(asdict(e))
            continue
        key = e.norm_id
        if e.norm_id in target_nodes_by_id:
            covered_under_root_ids.add(e.norm_id)
            continue
        if e.norm_id in all_extracted_by_id:
            landed_root, landed_node = all_extracted_by_id[e.norm_id]
            if key not in seen_missing_keys:
                seen_missing_keys.add(key)
                misplaced_under_root.append(
                    {
                        "entry": asdict(e),
                        "landed_under_root": landed_root.title,
                        "landed_under_root_id": landed_root.id,
                        "landed_node_type": landed_node.node_type,
                    }
                )
            continue
        if key not in seen_missing_keys:
            seen_missing_keys.add(key)
            missing_under_root.append(asdict(e))

    outside_html_unextracted: List[Dict[str, Any]] = []
    outside_csv_unextracted: List[Dict[str, Any]] = []
    outside_extracted_elsewhere: List[Dict[str, Any]] = []
    seen_outside_keys: Set[str] = set()
    for e in outside_root_entries:
        key = e.norm_id or f"{e.kind}:{e.entry_path}"
        if key in seen_outside_keys:
            continue
        seen_outside_keys.add(key)
        if e.norm_id and e.norm_id in all_extracted_by_id:
            landed_root, landed_node = all_extracted_by_id[e.norm_id]
            outside_extracted_elsewhere.append(
                {
                    **asdict(e),
                    "landed_under_root": landed_root.title,
                    "landed_under_root_id": landed_root.id,
                    "landed_in_target_root": (landed_root is target_root_node),
                    "landed_node_type": landed_node.node_type,
                }
            )
        elif e.kind == "csv":
            outside_csv_unextracted.append(asdict(e))
        else:
            outside_html_unextracted.append(asdict(e))

    # 謎フォルダのサマリ（親が謎フォルダで、さらに親も謎フォルダならトップ側の境界も分かるように全一覧）
    mystery_summary = [
        {
            "dir_path": d,
            "depth": len([p for p in d.split("/") if p]) - 1,
            "descendant_file_count": len(children),
            "zips": sorted({c.zip_name for c in children}),
            "sample_children": [c.entry_path for c in children[:5]],
        }
        for d, children in mystery_dirs.items()
    ]

    return {
        "zip_count": len(zip_paths),
        "zip_files": [os.path.basename(p) for p in zip_paths],
        "root_selector": root_selector,
        "root_prefixes": root_prefixes,
        "raw_counts": {
            "total_html_csv_entries": len(entries),
            "under_root_entries": len(under_root_entries),
            "outside_root_entries": len(outside_root_entries),
        },
        "extracted": {
            "top_roots": [
                {
                    "id": r.id,
                    "title": r.title,
                    "node_type": r.node_type,
                    "subtree_unique_ids": len(_collect_subtree_nodes(r)),
                    "source_html_path": getattr(r, "_source_html_path", None),
                }
                for r in top_roots
            ],
            "target_root_found": target_root_node is not None,
            "extra_top_root_count": len(extra_roots),
            "target_subtree_unique_ids": len(target_nodes_by_id),
        },
        "coverage": {
            "covered_under_root_unique_ids": len(covered_under_root_ids),
            "missing_under_root": missing_under_root,
            "misplaced_under_root": misplaced_under_root,
            "non_notion_attachment_files_under_root": non_notion_attachment_files,
            "outside_root_extracted": outside_extracted_elsewhere,
            "outside_root_unextracted_html": outside_html_unextracted,
            "outside_root_unextracted_csv": outside_csv_unextracted,
        },
        "directory_only_folders": mystery_summary,
    }


def _print_report(report: Dict[str, Any], max_list: int = 30) -> None:
    print("=" * 72)
    print("分割ZIP 取り込み漏れ検査レポート")
    print("=" * 72)
    print(f"対象ZIP数          : {report['zip_count']} ({', '.join(report['zip_files'])})")
    print(f"指定ルート          : {report['root_selector']}")
    print(f"検出ルートプレフィクス: {report['root_prefixes'] or ['(未検出)']}")
    rc = report["raw_counts"]
    print(
        f"ZIP内HTML/CSV総数   : {rc['total_html_csv_entries']} "
        f"(指定ルート配下: {rc['under_root_entries']} / 配下外: {rc['outside_root_entries']})"
    )

    ext = report["extracted"]
    print("-" * 72)
    print(f"統合ツリー トップルート数: {len(ext['top_roots'])}")
    sorted_tops = sorted(ext["top_roots"], key=lambda r: -r["subtree_unique_ids"])
    for r in sorted_tops[:max_list]:
        print(
            f"  - [{r['node_type']}] {r['title']} (id={r['id']}, "
            f"subtree_ids={r['subtree_unique_ids']}, src={r.get('source_html_path')})"
        )
    if len(sorted_tops) > max_list:
        print(f"  ... 他 {len(sorted_tops) - max_list} 件")
    print(f"指定ルートをトップとして検出: {'YES' if ext['target_root_found'] else 'NO'}")
    print(f"余剰トップルート数          : {ext['extra_top_root_count']}")
    # 余剰トップルートのパス接頭辞（第1〜2階層）とサイズ集計
    extra_only = [
        r for r in ext["top_roots"]
        if r.get("title") != next((x.get("title") for x in ext["top_roots"] if x["subtree_unique_ids"] == ext["target_subtree_unique_ids"]), None)
        or r["subtree_unique_ids"] != ext["target_subtree_unique_ids"]
    ]
    if extra_only:
        prefix_counts: Dict[str, Tuple[int, int]] = {}
        for r in extra_only:
            sp = (r.get("source_html_path") or "").replace("\\", "/")
            segs = [s for s in sp.split("/") if s]
            pref = "/".join(segs[:2]) if len(segs) >= 2 else (segs[0] if segs else "<no_src>")
            c_roots, c_ids = prefix_counts.get(pref, (0, 0))
            prefix_counts[pref] = (c_roots + 1, c_ids + r["subtree_unique_ids"])
        print("  [余剰トップルート 親フォルダ傾向 Top 10]")
        for pref, (c_roots, c_ids) in sorted(prefix_counts.items(), key=lambda x: (-x[1][1], -x[1][0]))[:10]:
            print(f"    {c_roots:4d} ルート / 合計 {c_ids:6d} IDs | prefix={pref}")

    cov = report["coverage"]
    print("-" * 72)
    print(f"指定ルート配下の取り込み済みユニークID数: {cov['covered_under_root_unique_ids']}")
    print(f"指定ルート配下の添付HTML/CSV (UUIDなし除外): {len(cov.get('non_notion_attachment_files_under_root') or [])} 件")
    print(f"指定ルート配下の取り込み漏れ (MISSING)  : {len(cov['missing_under_root'])} 件")
    for item in cov["missing_under_root"][:max_list]:
        print(
            f"  [MISSING][{item['kind']}][depth={item['depth']}] "
            f"{item['zip_name']} :: {item['entry_path']} (id={item['norm_id']})"
        )
    if len(cov["missing_under_root"]) > max_list:
        print(f"  ... 他 {len(cov['missing_under_root']) - max_list} 件")

    print(f"別ルートへ迷子 (MISPLACED)             : {len(cov['misplaced_under_root'])} 件")
    for item in cov["misplaced_under_root"][:max_list]:
        e = item["entry"]
        print(
            f"  [MISPLACED -> {item['landed_under_root']}] "
            f"{e['zip_name']} :: {e['entry_path']} (id={e['norm_id']})"
        )

    print("-" * 72)
    print(
        f"指定ルート外の未取り込み HTML : {len(cov['outside_root_unextracted_html'])} 件 "
        "(外部参照ページ・中間親権限欠落サブツリー等)"
    )
    for item in cov["outside_root_unextracted_html"][:max_list]:
        print(
            f"  [OUTSIDE-HTML][depth={item['depth']}] "
            f"{item['zip_name']} :: {item['entry_path']} (id={item['norm_id']})"
        )

    print(
        f"指定ルート外の未取り込み CSV  : {len(cov['outside_root_unextracted_csv'])} 件 "
        "(外部リンクDB等)"
    )
    for item in cov["outside_root_unextracted_csv"][:max_list]:
        print(
            f"  [OUTSIDE-CSV][depth={item['depth']}] "
            f"{item['zip_name']} :: {item['entry_path']} (id={item['norm_id']})"
        )

    out_ext = cov["outside_root_extracted"]
    in_target_out = [x for x in out_ext if x.get("landed_in_target_root")]
    in_extra_out = [x for x in out_ext if not x.get("landed_in_target_root")]
    print(
        f"指定ルート外だが統合ツリーに取り込まれた件数: {len(out_ext)} 件 "
        f"(指定ルート配下へ混入: {len(in_target_out)} 件 / 余剰トップルート側: {len(in_extra_out)} 件)"
    )
    if in_target_out:
        print("  [要確認: 指定ルート配下へ入ったルート外エントリ (先頭表示)]")
        for item in in_target_out[:max_list]:
            print(
                f"    [IN-TARGET <- {item['zip_name']}] {item['entry_path']} "
                f"(id={item['norm_id']}, type={item.get('landed_node_type')})"
            )
    if in_extra_out:
        by_landed: Dict[Tuple[str, str], int] = defaultdict(int)
        for item in in_extra_out:
            by_landed[(item.get("landed_under_root") or "", item.get("landed_under_root_id") or "")] += 1
        print("  [余剰トップルート側への着地先 Top 10]")
        for (ltitle, lid), cnt in sorted(by_landed.items(), key=lambda x: -x[1])[:10]:
            print(f"    {cnt:5d} 件 -> {ltitle} (id={lid})")
    for item in out_ext[:max_list]:
        print(
            f"  [OUTSIDE-EXTRACTED -> {item['landed_under_root']}] "
            f"{item['zip_name']} :: {item['entry_path']} (id={item['norm_id']})"
        )

    print("-" * 72)
    mdirs = report["directory_only_folders"]
    print(f"親HTML/CSVが存在しないフォルダ（謎フォルダ）: {len(mdirs)} 件")
    for m in mdirs[:max_list]:
        print(
            f"  [DIR-ONLY][depth={m['depth']}][files={m['descendant_file_count']}] "
            f"{m['dir_path']} (zips={', '.join(m['zips'])})"
        )
        for sample in m["sample_children"][:2]:
            print(f"      └─ {sample}")
    if len(mdirs) > max_list:
        print(f"  ... 他 {len(mdirs) - max_list} 件")
    print("=" * 72)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="分割ZIPと指定ルートページを突合して取り込み漏れ・謎フォルダを検査します。"
    )
    parser.add_argument(
        "--zip",
        action="append",
        dest="zips",
        default=[],
        help="検査対象のZIPファイルパス（複数回指定可）",
    )
    parser.add_argument(
        "--zip-dir",
        help="検査対象の *.zip が入ったディレクトリパス",
    )
    parser.add_argument(
        "--root",
        required=True,
        help="Notionでエクスポート指示した唯一のルートページ（タイトル、32桁ID、またはNotion URL）",
    )
    parser.add_argument(
        "--json-out",
        help="検査結果JSONを保存するファイルパス",
    )
    parser.add_argument(
        "--max-list",
        type=int,
        default=30,
        help="各セクションの標準出力最大表示件数 (デフォルト: 30)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="HTML並列パースに使うCPUワーカー数（未指定時はCPUコア数に応じて自動設定）",
    )
    args = parser.parse_args()

    if args.workers is not None and args.workers < 1:
        parser.error("--workers には 1 以上の整数を指定してください。")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    zip_paths: List[str] = list(args.zips)
    if args.zip_dir:
        zip_paths.extend(sorted(glob.glob(os.path.join(args.zip_dir, "*.zip"))))
    zip_paths = [os.path.abspath(p) for p in zip_paths]

    if not zip_paths:
        parser.error("--zip または --zip-dir で少なくとも1つのZIPファイルを指定してください。")
    zip_paths = expand_bundle_zips(zip_paths)

    report = inspect_split_zips(zip_paths, args.root, max_workers=args.workers)
    _print_report(report, max_list=args.max_list)

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(f"JSONレポートを出力しました: {args.json_out}")

    cov = report["coverage"]
    ext = report["extracted"]
    if not ext["target_root_found"] or cov["missing_under_root"] or cov["misplaced_under_root"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
