#!/usr/bin/env python3
"""
レジストリ JSON（registry.json / migration_result.json）を調査し、
`Resolved title conflict in Confluence (duplicate page title)` が発生した
原因（残留エントリ・大文字小文字違い・同スペース重複・(2)等のサフィックス衝突）を
特定するための読み取り専用診断スクリプト。

例:
  python scripts/diagnose_title_conflict.py --registry path/to/registry.json --title "対象ページ名"
  python scripts/diagnose_title_conflict.py --project my_proj --env prod --title "対象ページ名" --verify-live
  python scripts/diagnose_title_conflict.py --registry path/to/registry.json --title "対象" --contains
  python scripts/diagnose_title_conflict.py --registry path/to/registry.json --list-duplicates --space-key SPACE
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.project_manager import resolve_project_dir
from src.registry import normalize_notion_id

_RE_CONFLICT_SUFFIX = re.compile(r"\s+\((\d+|[0-9a-fA-F]{8}(?:-\d+)?)\)$")


def _strip_conflict_suffix(title: str) -> str:
    return _RE_CONFLICT_SUFFIX.sub("", (title or "").strip()).strip()


def _norm_cf(title: str) -> str:
    return unicodedata.normalize("NFC", (title or "").strip()).casefold()


def _load_raw_registry_entries(path: str, default_space_key: str = "") -> Tuple[str, List[Dict[str, Any]]]:
    """レジストリ JSON から生のノード辞書一覧を読み込む（追加メタデータも保持する）。"""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        return default_space_key, []
    top_space = str(data.get("space_key") or default_space_key or "").strip()
    raw_nodes = data.get("nodes")
    if not isinstance(raw_nodes, dict):
        raw_nodes = data.get("mapping") if isinstance(data.get("mapping"), dict) else data
    entries: List[Dict[str, Any]] = []
    if isinstance(raw_nodes, dict):
        for key, info in raw_nodes.items():
            if not isinstance(info, dict):
                continue
            if info.get("confluence_id") is None and not info.get("url"):
                continue
            rec = dict(info)
            rec.setdefault("notion_id", str(key))
            rec["_registry_key"] = str(key)
            rec["_registry_path"] = path
            rec["space_key"] = str(rec.get("space_key") or top_space or "").strip()
            entries.append(rec)
    return top_space, entries


def _classify_match(
    entry: Dict[str, Any],
    query_title: str,
    *,
    contains: bool = False,
) -> Optional[str]:
    """エントリが query_title にどの条件で一致するかを返す。"""
    q_raw = (query_title or "").strip()
    if not q_raw:
        return None
    q_nfc = unicodedata.normalize("NFC", q_raw)
    q_cf = q_nfc.casefold()
    q_base_cf = _norm_cf(_strip_conflict_suffix(q_raw))

    t = str(entry.get("title") or "")
    rt = str(entry.get("raw_title") or "")
    t_strip = t.strip()
    t_nfc = unicodedata.normalize("NFC", t_strip)
    t_cf = t_nfc.casefold()
    t_base_cf = _norm_cf(_strip_conflict_suffix(t_strip))

    if t == q_raw:
        return "exact"
    if t_strip == q_raw:
        return "exact_trimmed"
    if t_nfc == q_nfc:
        return "exact_nfc"
    if t_cf == q_cf:
        return "casefold"
    if q_base_cf and t_cf == q_base_cf:
        return "base_match"
    if q_base_cf and t_base_cf == q_base_cf:
        return "same_base"
    if rt:
        rt_cf = _norm_cf(rt)
        rt_base_cf = _norm_cf(_strip_conflict_suffix(rt))
        if rt_cf == q_cf or (q_base_cf and (rt_cf == q_base_cf or rt_base_cf == q_base_cf)):
            return "raw_title"
    if contains:
        if q_cf in t_cf or (rt and q_cf in _norm_cf(rt)):
            return "contains"
    return None


def _build_confluence_client_from_env():
    from dotenv import load_dotenv
    from src.importer import ConfluenceClient

    load_dotenv(".env")
    url = os.environ.get("CONFLUENCE_API_URL") or os.environ.get("CONFLUENCE_URL") or ""
    web_url = os.environ.get("CONFLUENCE_URL") or url
    username = os.environ.get("CONFLUENCE_USERNAME") or os.environ.get("CONFLUENCE_SCOPED_USERNAME") or ""
    token = os.environ.get("CONFLUENCE_API_TOKEN") or os.environ.get("CONFLUENCE_SCOPED_API_TOKEN") or ""
    if not (url and username and token):
        raise RuntimeError(
            "Confluence 認証情報が .env に見つかりません "
            "(CONFLUENCE_URL / CONFLUENCE_USERNAME / CONFLUENCE_API_TOKEN)。"
        )
    return ConfluenceClient(base_url=url, username=username, token=token, web_url=web_url)


def _check_live_status(client: Any, entry: Dict[str, Any]) -> str:
    cid = str(entry.get("confluence_id") or "").strip()
    if not cid:
        return "NO_CID"
    ntype = str(entry.get("node_type") or "page").strip().lower()
    expected_title = str(entry.get("title") or "").strip()
    try:
        obj = client.get_database_by_id(cid) if ntype == "database" else client.get_page_by_id(cid)
        if not obj:
            return "NOT_FOUND (404/deleted?)"
        status = str(obj.get("status") or "current").strip().lower()
        live_title = str(obj.get("title") or "").strip()
        if status == "trashed":
            return f"TRASHED (live_title={live_title!r})"
        if live_title != expected_title:
            return f"RENAMED (status={status}, live_title={live_title!r})"
        return f"OK (status={status}, live_title={live_title!r})"
    except Exception as e:
        return f"ERROR ({type(e).__name__}: {e})"


def _is_aggregated_entry(entry: Dict[str, Any]) -> bool:
    if entry.get("aggregated_page_title") or entry.get("aggregated_anchor"):
        return True
    return str(entry.get("node_type") or "") == "database_row" and "#" in str(entry.get("url") or "")


def _print_entry(
    entry: Dict[str, Any],
    *,
    match_kind: Optional[str] = None,
    target_space: str = "",
    client: Any = None,
    query_title: str = "",
) -> None:
    title = str(entry.get("title") or "")
    raw_title = entry.get("raw_title")
    sk = str(entry.get("space_key") or "")
    nid = str(entry.get("notion_id") or "")
    cid = str(entry.get("confluence_id") or "")
    ntype = str(entry.get("node_type") or "")
    url = str(entry.get("url") or "")
    updated_at = entry.get("updated_at") or entry.get("migrated_at") or ""

    space_note = ""
    if target_space:
        space_note = " [SAME_SPACE]" if (not sk or sk == target_space) else f" [OTHER_SPACE:{sk}]"
    agg_note = " [AGG_ROW]" if _is_aggregated_entry(entry) else ""

    header = f"- [{match_kind or 'entry'}]{space_note}{agg_note} title={title!r}"
    if raw_title and str(raw_title) != title:
        header += f" raw_title={raw_title!r}"
    print(header)
    print(f"    notion_id={nid}  confluence_id={cid}  type={ntype}  space_key={sk!r}")
    if _is_aggregated_entry(entry):
        print(
            f"    aggregated_page_title={entry.get('aggregated_page_title')!r}  "
            f"aggregated_anchor={entry.get('aggregated_anchor')!r} "
            f"(独立ページではないため通常はタイトル衝突対象外)"
        )
    if updated_at:
        print(f"    updated_at={updated_at}")
    if url:
        print(f"    url={url}")
    for extra_k in ("group_id", "source_group", "wrapper_page_id", "aggregated_detail_page_id"):
        if entry.get(extra_k):
            print(f"    {extra_k}={entry[extra_k]}")
    if query_title and match_kind in ("exact_trimmed", "exact_nfc", "casefold"):
        print(
            f"    ※表記差あり: query={query_title!r} vs registry={title!r} "
            f"(NFC一致={unicodedata.normalize('NFC', query_title) == unicodedata.normalize('NFC', title)})"
        )
    if client is not None:
        print(f"    live={_check_live_status(client, entry)}")


def diagnose_registries(
    registry_paths: List[str],
    *,
    titles: List[str],
    notion_ids: List[str],
    space_key: str = "",
    contains: bool = False,
    list_duplicates: bool = False,
    verify_live: bool = False,
    client: Any = None,
) -> int:
    all_entries: List[Dict[str, Any]] = []
    for p in registry_paths:
        if not os.path.exists(p):
            print(f"[ERROR] レジストリが見つかりません: {p}", file=sys.stderr)
            return 2
        top_sk, entries = _load_raw_registry_entries(p, default_space_key=space_key)
        print(f"[INFO] 読み込み: {p} ({len(entries)} 件, space_key={top_sk or '(なし)'})")
        all_entries.extend(entries)

    if verify_live and client is None:
        client = _build_confluence_client_from_env()

    norm_nids = {normalize_notion_id(nid) for nid in notion_ids if nid}
    any_found = False

    if norm_nids:
        hits = [
            e for e in all_entries
            if normalize_notion_id(e.get("notion_id") or e.get("_registry_key")) in norm_nids
        ]
        print(f"\n=== Notion ID 検索: {len(hits)} 件 ===")
        for e in hits:
            any_found = True
            _print_entry(e, match_kind="notion_id", target_space=space_key, client=client)

    for q_title in titles:
        matched: List[Tuple[str, Dict[str, Any]]] = []
        for e in all_entries:
            mk = _classify_match(e, q_title, contains=contains)
            if mk:
                matched.append((mk, e))
        # 完全一致・casefold を上に表示
        order = {
            "exact": 0,
            "exact_trimmed": 1,
            "exact_nfc": 2,
            "casefold": 3,
            "base_match": 4,
            "same_base": 5,
            "raw_title": 6,
            "contains": 7,
        }
        matched.sort(key=lambda item: (order.get(item[0], 99), str(item[1].get("title") or "")))

        print(f"\n=== タイトル検索: {q_title!r} -> {len(matched)} 件 ===")
        ext_claim_candidates = [
            (mk, e)
            for mk, e in matched
            if mk in ("exact", "exact_trimmed", "exact_nfc", "casefold", "base_match")
            and not _is_aggregated_entry(e)
            and (not space_key or not e.get("space_key") or e.get("space_key") == space_key)
        ]
        agg_claim_candidates = [
            (mk, e)
            for mk, e in matched
            if mk in ("exact", "exact_trimmed", "exact_nfc", "casefold", "base_match")
            and _is_aggregated_entry(e)
            and (not space_key or not e.get("space_key") or e.get("space_key") == space_key)
        ]
        if ext_claim_candidates:
            print(
                f"  [!] _is_title_claimed_externally() で衝突判定(ext_claimed=True)され得る"
                f"同一スペース候補が {len(ext_claim_candidates)} 件あります。"
            )
        if agg_claim_candidates:
            print(
                f"  [i] 集約詳細ページ内の DB 行/子ページ候補が {len(agg_claim_candidates)} 件あります"
                f"（旧バージョンでは誤って ext_claimed=True になっていた箇所）。"
            )
        for mk, e in matched:
            any_found = True
            _print_entry(e, match_kind=mk, target_space=space_key, client=client, query_title=q_title)

    if list_duplicates:
        by_key: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
        for e in all_entries:
            sk = str(e.get("space_key") or "")
            if space_key and sk and sk != space_key:
                continue
            t_cf = _norm_cf(str(e.get("title") or ""))
            if t_cf:
                by_key[(sk, t_cf)].append(e)
        dups = {k: v for k, v in by_key.items() if len(v) > 1}
        print(f"\n=== 同一スペース・casefold 重複タイトル: {len(dups)} グループ ===")
        for (sk, _tcf), items in sorted(dups.items()):
            any_found = True
            print(f"\n[DUP] space={sk!r} count={len(items)} title={items[0].get('title')!r}")
            for e in items:
                _print_entry(e, match_kind="dup", target_space=space_key, client=client)

    if not any_found and (titles or norm_nids or list_duplicates):
        print("\n該当エントリはレジストリ内に見つかりませんでした。")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="レジストリ内のタイトル競合・残留エントリを読み取り専用で診断します。"
    )
    parser.add_argument("project_id", nargs="?", default="", help="プロジェクト ID またはディレクトリパス（--registry のみ指定時は省略可）")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ（既定: projects）")
    parser.add_argument("--registry", action="append", default=[], help="registry.json / migration_result.json のパス（複数指定可）")
    parser.add_argument("--env", choices=("test", "prod"), default="prod", help="対象環境（既定: prod）")
    parser.add_argument("--title", action="append", default=[], help="検索するタイトル（複数指定可）")
    parser.add_argument("--notion-id", action="append", default=[], help="検索する Notion ID（複数指定可）")
    parser.add_argument("--space-key", default="", help="比較・絞り込み対象の Confluence Space Key")
    parser.add_argument("--contains", action="store_true", help="タイトル部分一致も含めて検索する")
    parser.add_argument("--list-duplicates", action="store_true", help="レジストリ内の同一スペース・大文字小文字無視の重複一覧を表示する")
    parser.add_argument("--verify-live", action="store_true", help=".env の認証情報で各 confluence_id の実在・タイトルを Confluence API で確認する")
    args = parser.parse_args(argv)

    reg_paths: List[str] = list(args.registry)
    if args.project_id:
        proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir)
        p = os.path.join(proj_dir, args.env, "registry.json")
        if p not in reg_paths:
            reg_paths.append(p)
    if not reg_paths:
        parser.error("project_id または --registry を指定してください。")
    if not (args.title or args.notion_id or args.list_duplicates):
        parser.error("--title, --notion-id, --list-duplicates のいずれかを指定してください。")

    return diagnose_registries(
        reg_paths,
        titles=args.title,
        notion_ids=args.notion_id,
        space_key=args.space_key,
        contains=args.contains,
        list_duplicates=args.list_duplicates,
        verify_live=args.verify_live,
    )


if __name__ == "__main__":
    raise SystemExit(main())
