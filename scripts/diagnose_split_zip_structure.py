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
    parser.add_argument("--grep", default="", help="詳細表示するパス部分文字列（例: Tasks）")
    parser.add_argument(
        "--trace-fast",
        action="store_true",
        help="HTML本文パースをスキップしてMultiZipExtractorのツリー結合結果だけを高速トレースする",
    )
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

    if args.trace_fast:
        import logging
        from src.html_extractor import MultiZipExtractor

        logging.basicConfig(
            level=logging.WARNING,
            format="%(asctime)s [%(levelname)s] %(message)s",
        )
        print("\n--- --trace-fast: HTML本文パース省略による高速ツリー結合トレース (実行中...) ---", flush=True)
        orig_parse = HtmlZipExtractor._parse_single_html_payload

        def _fast_parse(self, zf, html_file, db_csv_map, force_parse_body=False):
            uids = UUID_PATTERN.findall(html_file)
            nid = normalize_id(uids[-1]) if uids else "root"
            is_db = (nid in db_csv_map) and not force_parse_body
            stem = posixpath.splitext(posixpath.basename(html_file))[0]
            title = _clean_title(stem)
            return {
                "node_id": nid,
                "is_database": is_db,
                "title": title,
                "icon": None,
                "has_explicit_icon": False,
                "cover": None,
                "blocks": [],
                "comments": [],
                "page_properties": {},
                "col_html_types": {},
                "ext_synced": [],
                "dir_cands": self._compute_child_dir_candidates(html_file),
                "child_ref_ids": set(),
            }

        prev_min = os.environ.get("NOTION_MIG_ZIP_MP_MIN_FILES")
        os.environ["NOTION_MIG_ZIP_MP_MIN_FILES"] = "999999999"
        HtmlZipExtractor._parse_single_html_payload = _fast_parse
        orig_merge = MultiZipExtractor._merge_split_zip_roots
        pre_merge_ids: Set[str] = set()
        pre_merge_nodes_by_id: Dict[str, List[str]] = defaultdict(list)

        def _wrapped_merge(roots_list):
            def _w_id(x, root_desc):
                nid_x = normalize_id(x.id)
                pre_merge_ids.add(nid_x)
                pre_merge_nodes_by_id[nid_x].append(
                    f"{x.title}({x.node_type}, deeper_csv={getattr(x, '_zip_deeper_csv_root', False)}, "
                    f"src={getattr(x, '_source_html_path', None)}, root={root_desc})"
                )
                for c in x.children or []:
                    _w_id(c, root_desc)
            for rr in roots_list:
                _w_id(rr, f"{rr.title}({normalize_id(rr.id)}, deeper_csv={getattr(rr, '_zip_deeper_csv_root', False)})")
            res = orig_merge(roots_list)
            post_ids = set()
            def _p_id(x):
                post_ids.add(normalize_id(x.id))
                for c in x.children or []:
                    _p_id(c)
            for rr in res:
                _p_id(rr)
            dropped_roots = [
                f"{rr.title}({normalize_id(rr.id)}, deeper_csv={getattr(rr, '_zip_deeper_csv_root', False)}, src={getattr(rr, '_source_html_path', None)})"
                for rr in roots_list
                if normalize_id(rr.id) not in post_ids
            ]
            print(f"  [merge-debug] pre_roots={len(roots_list)}, post_roots={len(res)}, pre_ids={len(pre_merge_ids)}, post_ids={len(post_ids)}, dropped_root_ids={len(dropped_roots)}")
            for dr in dropped_roots[:10]:
                print(f"    [dropped-root] {dr}")
            setattr(tree, "_debug_dropped_roots", dropped_roots) if False else None
            _debug_merge_summary["text"] = (
                f"pre_roots={len(roots_list)}, post_roots={len(res)}, "
                f"pre_ids={len(pre_merge_ids)}, post_ids={len(post_ids)}, dropped={len(dropped_roots)}"
            )
            _debug_merge_summary["dropped"] = dropped_roots[:10]
            _debug_merge_summary["dropped_infra_root"] = [
                f"{rr.title}({normalize_id(rr.id)}, deeper_csv={getattr(rr, '_zip_deeper_csv_root', False)}, src={getattr(rr, '_source_html_path', None)})"
                for rr in roots_list
                if normalize_id(rr.id) not in post_ids
                and any(
                    (getattr(rr, "_source_html_path", "") or "").startswith(pref.rstrip("/"))
                    for pref in root_prefixes
                )
            ][:10]
            return res

        _debug_merge_summary: Dict[str, Any] = {}

        MultiZipExtractor._merge_split_zip_roots = staticmethod(_wrapped_merge)
        try:
            tree = MultiZipExtractor(zip_paths).extract_tree()
            setattr(tree, "_debug_pre_merge_ids", pre_merge_ids)
        finally:
            MultiZipExtractor._merge_split_zip_roots = orig_merge
            HtmlZipExtractor._parse_single_html_payload = orig_parse
            if prev_min is None:
                os.environ.pop("NOTION_MIG_ZIP_MP_MIN_FILES", None)
            else:
                os.environ["NOTION_MIG_ZIP_MP_MIN_FILES"] = prev_min

        top_roots = list(tree.children or []) if getattr(tree, "_is_virtual_container", False) else [tree]
        target_root = next(
            (r for r in top_roots if (root_id and normalize_id(r.id) == root_id) or (not root_id and r.title.lower() == root_title.lower())),
            None,
        )

        def _collect_map(n):
            m = {}
            def _w(x):
                m[normalize_id(x.id)] = x
                for c in x.children or []:
                    _w(c)
            _w(n)
            return m

        target_map = _collect_map(target_root) if target_root else {}
        all_map = {}
        id_to_top_root = {}
        for tr in top_roots:
            tr_map = _collect_map(tr)
            all_map.update(tr_map)
            for k_id in tr_map:
                id_to_top_root[k_id] = tr

        def _find_node_trail(root_n, target_nid: str) -> Optional[str]:
            stack = [(root_n, [f"{root_n.title}({root_n.node_type}, id={normalize_id(root_n.id)})"])]
            while stack:
                cur, trail = stack.pop()
                if normalize_id(cur.id) == target_nid:
                    return " -> ".join(trail)
                for ch in reversed(cur.children or []):
                    stack.append((ch, trail + [f"{ch.title}({ch.node_type}, id={normalize_id(ch.id)})"]))
            return None

        missing_samples = []
        misplaced_sample_by_tr: Dict[str, Tuple[str, str, str, Any]] = {}
        misplaced_by_top_root: Dict[str, int] = defaultdict(int)
        missing_cnt = 0
        misplaced_cnt = 0
        seen_ids = set()
        for zn, p in under_root:
            uids = UUID_PATTERN.findall(posixpath.basename(p))
            nid = normalize_id(uids[-1]) if uids else None
            if not nid or nid in seen_ids:
                continue
            seen_ids.add(nid)
            if nid in target_map:
                continue
            if nid in all_map:
                misplaced_cnt += 1
                tr_dest = id_to_top_root.get(nid)
                if tr_dest is not None:
                    tr_label = (
                        f"{tr_dest.title} (id={normalize_id(tr_dest.id)}, "
                        f"type={tr_dest.node_type}, deeper_csv={getattr(tr_dest, '_zip_deeper_csv_root', False)}, "
                        f"src={getattr(tr_dest, '_source_html_path', None)})"
                    )
                else:
                    tr_label = "<unknown>"
                misplaced_by_top_root[tr_label] += 1
                if tr_label not in misplaced_sample_by_tr:
                    misplaced_sample_by_tr[tr_label] = (zn, p, nid, tr_dest)
                continue
            missing_cnt += 1
            if len(missing_samples) < 10:
                missing_samples.append((zn, p, nid))

        print(f"高速トレース結果: top_roots={len(top_roots)}, target_ids={len(target_map)}, MISSING={missing_cnt}, MISPLACED={misplaced_cnt}")

        # 全ZIPエントリに対するタイトル / 短縮UUID逆引き（迷い込みトップルート自身の親探し用）
        entries_by_short_uid: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
        entries_by_title: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
        for ezn, ep in all_entries:
            ebase = posixpath.basename(ep)
            euids = UUID_PATTERN.findall(ebase)
            if euids:
                raw_u = re.sub(r"[^0-9a-fA-F]", "", euids[-1]).lower()
                if len(raw_u) == 32:
                    entries_by_short_uid[f"{raw_u[:4]}-{raw_u[-4:]}"].append((ezn, ep))
            et = _clean_title(posixpath.splitext(ebase)[0])
            if et:
                entries_by_title[et].append((ezn, ep))

        # 迷い込み先トップルートの「親ディレクトリ」パターン別に集計（類似ルートを1グループへ集約）
        misplaced_by_tr_parent_dir: Dict[str, int] = defaultdict(int)
        rep_tr_by_parent_dir: Dict[str, Any] = {}
        for tr_label, cnt in misplaced_by_top_root.items():
            _, _, _, tr_dest = misplaced_sample_by_tr[tr_label]
            tr_src = (getattr(tr_dest, "_source_html_path", "") or "").replace("\\", "/")
            tr_pdir = posixpath.dirname(tr_src) or "<no_src>"
            misplaced_by_tr_parent_dir[tr_pdir] += cnt
            if tr_pdir not in rep_tr_by_parent_dir:
                rep_tr_by_parent_dir[tr_pdir] = tr_dest

        top_pdir_groups = sorted(misplaced_by_tr_parent_dir.items(), key=lambda x: -x[1])[:8]
        if top_pdir_groups:
            print("  [MISPLACED トップルート親フォルダ別集計 Top 8]")
            for tr_pdir, cnt in top_pdir_groups:
                tr_dest = rep_tr_by_parent_dir[tr_pdir]
                tr_src = (getattr(tr_dest, "_source_html_path", "") or "").replace("\\", "/")
                print(f"    {cnt:6d} 件 | pdir={tr_pdir}")
                print(f"             代表top_root: {tr_dest.title} (id={normalize_id(tr_dest.id)}, type={tr_dest.node_type}, src={tr_src})")
                # 親フォルダ〜最大3階層上の各フォルダ名について、candidate_dir / short_uid / title 一致を探す
                cur_d = tr_pdir if tr_pdir != "<no_src>" else ""
                for hop in range(1, 4):
                    if not cur_d or cur_d == ".":
                        break
                    bname = posixpath.basename(cur_d)
                    m_s = re.search(r"\s+([0-9a-fA-F]{4}-[0-9a-fA-F]{4})$", bname)
                    short_hits = entries_by_short_uid.get(m_s.group(1).lower(), []) if m_s else []
                    base_title = re.sub(r"\s+[0-9a-fA-F]{4}-[0-9a-fA-F]{4}$", "", bname).strip()
                    title_hits = [x for x in entries_by_title.get(base_title, []) if x[1] != tr_src]
                    # 上位1階層目ディレクトリに一致するものに絞る
                    up_d = posixpath.dirname(cur_d)
                    up_title = re.sub(r"\s+[0-9a-fA-F]{4}-[0-9a-fA-F]{4}$", "", posixpath.basename(up_d)).strip() if up_d else ""
                    if up_title:
                        near_title_hits = [x for x in title_hits if f"/{up_title}" in x[1]]
                        if near_title_hits:
                            title_hits = near_title_hits
                    cand_p = candidate_dir_to_parents.get(cur_d, [])
                    def _fmt_hits(hits):
                        out = []
                        for hzn, hp in hits[:2]:
                            hu = UUID_PATTERN.findall(posixpath.basename(hp))
                            hnid = normalize_id(hu[-1]) if hu else ""
                            out.append(f"{hzn}:{hp}(in_target={hnid in target_map})")
                        return out
                    print(
                        f"             [祖+{hop}] {bname} -> dir候補={len(cand_p)}, "
                        f"shortUUID一致={_fmt_hits(short_hits) or 'なし'}, "
                        f"同名一致={_fmt_hits(title_hits) or 'なし'}"
                    )
                    cur_d = up_d
        for zn, p, nid in missing_samples:
            parent_d = posixpath.dirname(p)
            parent_cands = candidate_dir_to_parents.get(parent_d, [])
            parent_status = []
            for pzn, pp in parent_cands[:3]:
                puids = UUID_PATTERN.findall(posixpath.basename(pp))
                pnid = normalize_id(puids[-1]) if puids else ""
                pnode = all_map.get(pnid)
                parent_status.append(
                    f"{pzn}:{posixpath.basename(pp)} -> in_tree={pnode is not None}, "
                    f"node_type={getattr(pnode, 'node_type', None)}, children={len(getattr(pnode, 'children', []) or [])}"
                )
            print(f"  [TRACE-MISSING] {zn} :: {p} (id={nid})")
            print(f"      親候補({parent_d}): {parent_status or ['なし']}")

        if missing_samples:
            sample_zn, sample_p, sample_nid = missing_samples[0]
            sample_zp = next((zp for zp in zip_paths if os.path.basename(zp) == sample_zn), None)
            sample_pd = posixpath.dirname(sample_p)
            sample_pcands = candidate_dir_to_parents.get(sample_pd, [])
            if sample_zp:
                print(f"\n  [詳細トレース] {sample_zn} 単体抽出時の状態:")
                ex = HtmlZipExtractor(sample_zp)
                HtmlZipExtractor._parse_single_html_payload = _fast_parse
                try:
                    z_roots = ex.extract_root_nodes(include_deeper_unparented=True)
                finally:
                    HtmlZipExtractor._parse_single_html_payload = orig_parse
                z_map = {}
                for zr in z_roots:
                    z_map.update(_collect_map(zr))
                print(f"      consumed_filesに本人あり? {sample_p in getattr(ex, '_consumed_files', set())}")
                print(f"      単体抽出ツリーに本人あり? {sample_nid in z_map}")
                # 本人が単体抽出ツリーのどの親配下にいるかパス表示
                def _find_path(node, target_id, trail):
                    if normalize_id(node.id) == target_id:
                        return trail + [f"{node.title}({node.node_type}, deeper_csv={getattr(node, '_zip_deeper_csv_root', False)})"]
                    for ch in node.children or []:
                        res = _find_path(ch, target_id, trail + [f"{node.title}({node.node_type}, deeper_csv={getattr(node, '_zip_deeper_csv_root', False)})"])
                        if res:
                            return res
                    return None
                for zr in z_roots:
                    p_trail = _find_path(zr, sample_nid, [])
                    if p_trail:
                        print(f"      単体抽出内の親パス: {' -> '.join(p_trail)}")
                        break
                # global_db_csv_map あり vs なし、および _merge_split_zip_roots 前後の切り分け
                print(f"      MultiZipExtractor 統合前(pre-merge)に本人あり? {sample_nid in getattr(tree, '_debug_pre_merge_ids', set())}")
                print(f"      pre-merge 本人詳細: {pre_merge_nodes_by_id.get(sample_nid, [])[:3]}")
                print(f"      target_root._child_dir_candidates: {getattr(target_root, '_child_dir_candidates', None)}")
                for _, pp in sample_pcands[:2]:
                    puids = UUID_PATTERN.findall(posixpath.basename(pp))
                    pnid = normalize_id(puids[-1]) if puids else ""
                    print(f"      pre-merge 親({pnid})詳細: {pre_merge_nodes_by_id.get(pnid, [])[:3]}")
                for _, pp in sample_pcands[:2]:
                    puids = UUID_PATTERN.findall(posixpath.basename(pp))
                    pnid = normalize_id(puids[-1]) if puids else ""
                    pn = z_map.get(pnid)
                    print(
                        f"      親 {posixpath.basename(pp)} ({pnid}): "
                        f"in_single_zip={pn is not None}, type={getattr(pn, 'node_type', None)}, "
                        f"children={len(getattr(pn, 'children', []) or [])}, "
                        f"deeper_csv={getattr(pn, '_zip_deeper_csv_root', False)}"
                    )
                print(f"      [merge-summary] {_debug_merge_summary.get('text')}")
                for dr in _debug_merge_summary.get("dropped_infra_root") or []:
                    print(f"      [dropped-target-root] {dr}")
                for dr in _debug_merge_summary.get("dropped") or []:
                    print(f"      [dropped-root] {dr}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
