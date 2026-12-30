#!/usr/bin/env python3
"""
分割エクスポートZIPを高速スキャン（namelistのみ・HTMLパースなし・API呼び出しゼロ）し、
「同一親フォルダ内の同名兄弟DB（またはページ）が無印フォルダを共有している」
MultiZipExtractor._merge_split_zip_roots() 誤結合バグの影響対象を全件検出する読み取り専用スクリプト。

出力内容:
- グループごとの影響対象件数（衝突グループ数 / 無印フォルダ内 .html 件数）
- 各衝突箇所の親パス・DB名・競合UUID一覧（triage上の migration_mode と CSV有無・suffix付きフォルダ有無）
- 無印フォルダが存在するZIP名と直下 .html 件数
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import posixpath
import re
import sys
import unicodedata
import zipfile
from typing import Any, Dict, List, Optional, Set, Tuple

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.db_triage import load_db_triage_overrides  # noqa: E402
from src.html_extractor import UUID_PATTERN, expand_bundle_zips, normalize_id  # noqa: E402
from src.project_manager import load_groups, resolve_group_source, resolve_project_dir  # noqa: E402
from src.registry import normalize_notion_id  # noqa: E402

_DIR_SUFFIX_RE = re.compile(r"\s+(?:[0-9a-fA-F]{4}-[0-9a-fA-F]{4}|[0-9a-fA-F]{32})$")
_FILE_UUID_CSV_RE = re.compile(r"^(.*?)\s+([0-9a-fA-F]{32})(?:_all)?\.csv$", re.IGNORECASE)
_FILE_UUID_HTML_RE = re.compile(r"^(.*?)\s+([0-9a-fA-F]{32})\.html$", re.IGNORECASE)


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s or "")


def _canon_path(dir_path: str) -> Tuple[str, str]:
    """ディレクトリパスから各セグメント末尾の短縮/フルUUIDを除去した正規化パスと末尾セグメントのサフィックスを返す。"""
    p = _nfc(dir_path).replace("\\", "/").strip("/")
    if not p:
        return "", ""
    parts = [x for x in p.split("/") if x]
    canon_parts: List[str] = []
    last_suffix = ""
    for i, seg in enumerate(parts):
        m = _DIR_SUFFIX_RE.search(seg)
        if m and seg[:m.start()].strip():
            canon_parts.append(seg[:m.start()].strip())
            if i == len(parts) - 1:
                last_suffix = m.group(0).strip().lower()
        else:
            canon_parts.append(seg.strip())
    return "/".join(canon_parts), last_suffix


def _list_group_zips(proj_dir: str, group_row: Dict[str, str], phase: str) -> List[str]:
    src_flag, src_path = resolve_group_source(proj_dir, group_row, phase=phase)
    if src_flag == "--zip":
        raw_zips = [src_path] if os.path.isfile(src_path) else []
    else:
        raw_zips = sorted(glob.glob(os.path.join(src_path, "*.zip")))
    if not raw_zips:
        return []
    return expand_bundle_zips(raw_zips)


_PRIVATE_SHARED_NAMES = ("プライベート、シェア", "Private & Shared", "プライベート & シェア")


def _is_under_private_shared(canon_path: str) -> bool:
    segs = [s for s in canon_path.split("/") if s]
    return any(s in _PRIVATE_SHARED_NAMES for s in segs)


def _resolve_subtree_root_prefixes(
    zip_paths: List[str],
    subtree_ids: List[str],
) -> List[str]:
    """subtree_ids (UUIDまたはタイトル) に一致するルートノードの正規化ディレクトリプレフィックス一覧を返す。"""
    norm_queries: Set[str] = set()
    title_queries: Set[str] = set()
    for q in subtree_ids:
        qs = _nfc(q).strip()
        if not qs:
            continue
        nid = normalize_notion_id(qs)
        if nid and len(nid) == 32 and re.fullmatch(r"[0-9a-f]{32}", nid):
            norm_queries.add(nid)
        else:
            title_queries.add(qs.lower())

    matched_prefixes: List[str] = []
    seen: Set[str] = set()
    for zp in zip_paths:
        try:
            with zipfile.ZipFile(zp, "r") as zf:
                names = zf.namelist()
        except Exception:
            continue
        for raw_name in names:
            norm_name = _nfc(raw_name).replace("\\", "/")
            if not norm_name or norm_name.endswith("/"):
                continue
            parent_dir, fname = posixpath.split(norm_name)
            m_html = _FILE_UUID_HTML_RE.match(fname)
            m_csv = _FILE_UUID_CSV_RE.match(fname) if not m_html else None
            m = m_html or m_csv
            if not m:
                continue
            base_title = m.group(1).strip()
            uid = normalize_notion_id(m.group(2)) or ""
            if (uid and uid in norm_queries) or (base_title and base_title.lower() in title_queries):
                canon_parent, _ = _canon_path(parent_dir)
                prefix = f"{canon_parent}/{base_title}" if canon_parent else base_title
                if prefix and prefix not in seen:
                    seen.add(prefix)
                    matched_prefixes.append(prefix)
    return matched_prefixes


def _matches_any_prefix(canon_path: str, prefixes: List[str]) -> bool:
    for p in prefixes:
        if canon_path == p or canon_path.startswith(p + "/"):
            return True
    return False


def scan_zips_for_shared_folder_siblings(
    zip_paths: List[str],
    triage_modes: Optional[Dict[str, str]] = None,
    include_pages: bool = False,
    root_prefixes: Optional[List[str]] = None,
    only_private_shared: bool = False,
) -> List[Dict[str, Any]]:
    """
    ZIP群の namelist のみを走査し、同一 (canon_parent_dir, base_name) に
    複数 UUID が競合しつつ無印フォルダ（suffix なし）に直下 .html が存在する箇所を返す。
    """
    triage_map = {
        (normalize_notion_id(k) or k): v
        for k, v in (triage_modes or {}).items()
    }
    # canon_dir_key (= "canon_parent/base_name") -> info
    by_canon_key: Dict[str, Dict[str, Any]] = {}
    # 無印フォルダ直下 HTML 件数: canon_dir_key -> {zip_basename: count}
    unsuffixed_html_by_zip: Dict[str, Dict[str, int]] = {}
    # suffix 付きフォルダ直下 HTML 件数: (canon_dir_key, short_suffix) -> {zip_basename: count}
    suffixed_html_by_zip: Dict[Tuple[str, str], Dict[str, int]] = {}
    # DB CSV または HTML から見た各 UUID のメタ
    db_csv_zips: Dict[str, Set[str]] = {}
    html_zips: Dict[str, Set[str]] = {}

    def _ensure_key(canon_key: str) -> Dict[str, Any]:
        ent = by_canon_key.get(canon_key)
        if ent is None:
            ent = {
                "canon_path": canon_key,
                "uuids": {},  # norm_uid -> {"id": norm_uid, "short": "xxxx-xxxx", "has_csv": bool, "has_html": bool}
            }
            by_canon_key[canon_key] = ent
        return ent

    for zp in zip_paths:
        zname = os.path.basename(zp)
        try:
            with zipfile.ZipFile(zp, "r") as zf:
                names = zf.namelist()
        except Exception as e:
            print(f"⚠️ ZIP 読み込みスキップ ({zp}): {e}", file=sys.stderr)
            continue

        for raw_name in names:
            norm_name = _nfc(raw_name).replace("\\", "/")
            if not norm_name or norm_name.endswith("/"):
                continue
            parent_dir, fname = posixpath.split(norm_name)
            canon_parent, last_suffix = _canon_path(parent_dir)

            # 1) データベースCSV / ページHTML のノード定義収集
            m_csv = _FILE_UUID_CSV_RE.match(fname)
            if m_csv:
                base_title = m_csv.group(1).strip()
                if base_title:
                    uid = normalize_id(m_csv.group(2))
                    ckey = f"{canon_parent}/{base_title}" if canon_parent else base_title
                    ent = _ensure_key(ckey)
                    u_rec = ent["uuids"].setdefault(
                        uid,
                        {"id": uid, "short": f"{uid[:4]}-{uid[-4:]}", "has_csv": False, "has_html": False},
                    )
                    u_rec["has_csv"] = True
                    db_csv_zips.setdefault(uid, set()).add(zname)
                continue

            m_html = _FILE_UUID_HTML_RE.match(fname)
            if m_html:
                base_title = m_html.group(1).strip()
                if base_title:
                    uid = normalize_id(m_html.group(2))
                    ckey = f"{canon_parent}/{base_title}" if canon_parent else base_title
                    ent = _ensure_key(ckey)
                    u_rec = ent["uuids"].setdefault(
                        uid,
                        {"id": uid, "short": f"{uid[:4]}-{uid[-4:]}", "has_csv": False, "has_html": False},
                    )
                    u_rec["has_html"] = True
                    html_zips.setdefault(uid, set()).add(zname)

                # 2) この HTML が置かれているフォルダが無印か suffix 付きかを集計
                if canon_parent:
                    if last_suffix:
                        sk = (canon_parent, last_suffix)
                        d_s = suffixed_html_by_zip.setdefault(sk, {})
                        d_s[zname] = d_s.get(zname, 0) + 1
                    else:
                        d_u = unsuffixed_html_by_zip.setdefault(canon_parent, {})
                        d_u[zname] = d_u.get(zname, 0) + 1

    findings: List[Dict[str, Any]] = []
    for ckey, ent in sorted(by_canon_key.items()):
        uids_map = ent["uuids"]
        if len(uids_map) < 2:
            continue
        has_any_db = any(u["has_csv"] for u in uids_map.values())
        if not include_pages and not has_any_db:
            continue
        unsuf_counts = unsuffixed_html_by_zip.get(ckey) or {}
        if not unsuf_counts:
            continue
        if root_prefixes is not None and not _matches_any_prefix(ckey, root_prefixes):
            continue
        if only_private_shared and not _is_under_private_shared(ckey):
            continue

        members: List[Dict[str, Any]] = []
        without_suffixed_dir = 0
        for uid in sorted(uids_map.keys()):
            u = uids_map[uid]
            short = u["short"]
            suf_map = (
                suffixed_html_by_zip.get((ckey, short))
                or suffixed_html_by_zip.get((ckey, normalize_notion_id(uid) or uid))
                or suffixed_html_by_zip.get((ckey, uid))
                or {}
            )
            if not suf_map:
                without_suffixed_dir += 1
            members.append({
                "id": uid,
                "short": short,
                "has_csv": u["has_csv"],
                "has_html": u["has_html"],
                "triage_mode": triage_map.get(normalize_notion_id(uid) or uid) or "",
                "csv_zips": sorted(db_csv_zips.get(uid) or ()),
                "html_zips": sorted(html_zips.get(uid) or ()),
                "suffixed_dir_html_counts": dict(sorted(suf_map.items())),
            })

        total_unsuf_html = sum(unsuf_counts.values())
        is_multi_zip = len(zip_paths) > 1
        # 単一ZIPで suffix付きフォルダが無い競合相手が 1 件以下なら、原則もう片方へ誤結合されないため LOW 判定
        risk = "HIGH" if (is_multi_zip or without_suffixed_dir >= 2) else "LOW"
        findings.append({
            "canon_path": ckey,
            "risk": risk,
            "is_multi_zip": is_multi_zip,
            "siblings_without_suffixed_dir": without_suffixed_dir,
            "has_db_csv": has_any_db,
            "db_csv_count": sum(1 for u in uids_map.values() if u["has_csv"]),
            "sibling_count": len(members),
            "unsuffixed_html_total": total_unsuf_html,
            "unsuffixed_dir_html_counts": dict(sorted(unsuf_counts.items())),
            "siblings": members,
        })

    # HIGH を優先し、次に無印フォルダ内 .html が多い順に並べる
    findings.sort(key=lambda x: (0 if x["risk"] == "HIGH" else 1, -int(x["unsuffixed_html_total"]), x["canon_path"]))
    return findings


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="分割エクスポートZIP内で無印フォルダを共有する同名兄弟DB（誤結合バグ影響対象）を高速検出する",
    )
    parser.add_argument("project_id", help="プロジェクト ID")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ（既定: projects）")
    parser.add_argument("--groups", default="", help="対象グループ ID（カンマ区切り、省略時は全グループ）")
    parser.add_argument("--phase", choices=["pre", "final"], default="pre", help="対象フェーズ（既定: pre）")
    parser.add_argument("--include-pages", action="store_true", help="DB CSVを含まない同名兄弟ページ同士も検出対象に含める")
    parser.add_argument("--only-multi-zip", action="store_true", help="複数ZIP分割グループのみをスキャンする（単独ZIPを除外）")
    parser.add_argument("--only-private-shared", action="store_true", help="「プライベート、シェア」配下のみを対象にする（subtree_ids 指定より優先）")
    parser.add_argument("--all-roots", action="store_true", help="groups.csv の subtree_ids や「プライベート、シェア」による自動絞り込みを無効化する")
    parser.add_argument("--min-risk", choices=["LOW", "HIGH"], default="LOW", help="表示する最小リスク（既定: LOW）")
    parser.add_argument("--out-json", default="", help="検出結果を JSON ファイルに保存（任意）")
    args = parser.parse_args(argv)

    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
    all_groups = load_groups(proj_dir)
    include_set = {g.strip() for g in args.groups.split(",") if g.strip()}
    target_groups = [
        g for g in all_groups
        if (not include_set or str(g.get("group_id") or "").strip() in include_set)
    ]
    if not target_groups:
        print("❌ 対象グループがありません。", file=sys.stderr)
        return 2

    all_results: List[Dict[str, Any]] = []
    total_conflicts = 0
    total_high = 0
    total_unsuf_html = 0

    for g in target_groups:
        gid = str(g.get("group_id") or "").strip()
        if not gid:
            continue
        zip_paths = _list_group_zips(proj_dir, g, phase=args.phase)
        if not zip_paths:
            print(f"[{gid}] ⏭️ ZIP なし（phase={args.phase}）")
            continue
        if args.only_multi_zip and len(zip_paths) <= 1:
            print(f"[{gid}] ⏭️ 単独ZIPのためスキップ (--only-multi-zip)")
            continue

        scope_label = "all"
        root_prefixes: Optional[List[str]] = None
        only_ps = False
        if args.all_roots:
            scope_label = "all (--all-roots)"
        elif args.only_private_shared:
            only_ps = True
            scope_label = "プライベート、シェア"
        else:
            sub_ids = [s.strip() for s in str(g.get("subtree_ids") or "").split(",") if s.strip()]
            if sub_ids:
                resolved_prefixes = _resolve_subtree_root_prefixes(zip_paths, sub_ids)
                if resolved_prefixes:
                    root_prefixes = resolved_prefixes
                    scope_label = f"subtree_ids({len(resolved_prefixes)}件)"
                else:
                    # subtree_ids が解決できない場合は安全側でプライベート、シェアか全件にフォールバック
                    only_ps = True
                    scope_label = "プライベート、シェア (subtree_ids未一致)"
            else:
                only_ps = True
                scope_label = "プライベート、シェア"

        triage_rel = str(g.get("db_triage_csv") or f"triage/{gid}_db_triage.csv").strip()
        triage_abs = triage_rel if os.path.isabs(triage_rel) else os.path.join(proj_dir, triage_rel)
        triage_modes: Dict[str, str] = {}
        if os.path.isfile(triage_abs):
            try:
                triage_modes = load_db_triage_overrides(triage_abs)
            except Exception as e:
                print(f"[{gid}] ⚠️ db_triage 読み込み警告: {e}", file=sys.stderr)

        findings = scan_zips_for_shared_folder_siblings(
            zip_paths=zip_paths,
            triage_modes=triage_modes,
            include_pages=bool(args.include_pages),
            root_prefixes=root_prefixes,
            only_private_shared=only_ps,
        )
        # 既定の自動「プライベート、シェア」で0件かつ ZIP に該当フォルダが無い可能性に備えて注記だけ行う
        if args.min_risk == "HIGH":
            findings = [f for f in findings if f["risk"] == "HIGH"]

        g_unsuf = sum(int(f["unsuffixed_html_total"]) for f in findings)
        g_high = sum(1 for f in findings if f["risk"] == "HIGH")
        total_conflicts += len(findings)
        total_high += g_high
        total_unsuf_html += g_unsuf

        all_results.append({
            "group_id": gid,
            "zip_count": len(zip_paths),
            "is_multi_zip": len(zip_paths) > 1,
            "scope": scope_label,
            "conflict_count": len(findings),
            "high_risk_count": g_high,
            "unsuffixed_html_total": g_unsuf,
            "findings": findings,
        })

        if not findings:
            print(f"[{gid}] ✅ 影響なし (ZIP={len(zip_paths)}件, scope={scope_label})")
            continue

        zip_kind = "複数ZIP" if len(zip_paths) > 1 else "単独ZIP"
        print(
            f"\n[{gid}] ⚠️ 検出: {len(findings)} 箇所 (HIGH={g_high}件) "
            f"[{zip_kind}={len(zip_paths)}件, scope={scope_label}, 無印フォルダ直下HTML計={g_unsuf}件]"
        )
        for idx, f in enumerate(findings, start=1):
            kind = "DB競合" if f["db_csv_count"] >= 2 else ("DB+ページ競合" if f["has_db_csv"] else "ページ競合")
            print(
                f"  {idx}. [{f['risk']}] [{kind}] {f['canon_path']} "
                f"(競合={f['sibling_count']}件, 無印フォルダ直下HTML={f['unsuffixed_html_total']}件)"
            )
            for zn, cnt in f["unsuffixed_dir_html_counts"].items():
                print(f"       無印フォルダ: {zn} ({cnt} HTML)")
            for sib in f["siblings"]:
                flags = []
                if sib["has_csv"]:
                    flags.append("CSV")
                if sib["has_html"]:
                    flags.append("HTML")
                mode_s = sib["triage_mode"] or "(未指定/auto)"
                suf_s = (
                    ", ".join(f"{z}:{c}" for z, c in sib["suffixed_dir_html_counts"].items())
                    if sib["suffixed_dir_html_counts"]
                    else "なし"
                )
                print(
                    f"       - {sib['short']} ({sib['id']}) "
                    f"[{'+'.join(flags)}] mode={mode_s} | suffix付きフォルダ={suf_s}"
                )

    print(
        f"\n📊 全体サマリー: 対象グループ={len(all_results)}件 | "
        f"検出箇所計={total_conflicts}件 (HIGH={total_high}件) | 無印フォルダ直下HTML計={total_unsuf_html}件"
    )
    if args.out_json:
        os.makedirs(os.path.dirname(os.path.abspath(args.out_json)) or ".", exist_ok=True)
        with open(args.out_json, "w", encoding="utf-8") as jf:
            json.dump(
                {
                    "project_id": args.project_id,
                    "phase": args.phase,
                    "include_pages": bool(args.include_pages),
                    "only_multi_zip": bool(args.only_multi_zip),
                    "min_risk": args.min_risk,
                    "total_conflicts": total_conflicts,
                    "total_high_risk": total_high,
                    "total_unsuffixed_html": total_unsuf_html,
                    "groups": all_results,
                },
                jf,
                ensure_ascii=False,
                indent=2,
            )
        print(f"💾 JSON 出力: {args.out_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
