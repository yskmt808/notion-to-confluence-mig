#!/usr/bin/env python3
"""
registry.json に登録されている子ページ集約ページ (`__subpages`) および
集約DB詳細ページ (`__details` / `__details__N`) の現在本文を読み取り専用で検査し、
InPageLinkRepairer 等の不具合で特定の子ページ/レコード単体本文に上書きされた
ページを全スペース横断で検出するスクリプト。

使用例:
  # プロジェクト全スペースを検査
  .venv/bin/python scripts/list_overwritten_agg_pages.py my_proj --env prod --csv reports/overwritten_agg.csv

  # 出力済み CSV の異常ページだけを対象に最新正常バージョンを確認 (DRY-RUN)
  .venv/bin/python scripts/list_overwritten_agg_pages.py my_proj --env prod --from-csv reports/overwritten_agg.csv --restore-latest-agg

  # 実際に最新正常バージョンへ復元 (v2 API PUT)
  .venv/bin/python scripts/list_overwritten_agg_pages.py my_proj --env prod --from-csv reports/overwritten_agg.csv --restore-latest-agg --apply
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import os
import re
import sys
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

import requests

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.list_undefined_links import _http_request_with_retry, _normalize_space_keys
from src.project_manager import get_project_space_keys, resolve_project_dir
from src.registry import load_registry_file


def _classify_agg_key(key: str) -> Optional[str]:
    """レジストリキーから集約コンテナ種別 ('subpages' / 'details' / None) を返す。"""
    s = str(key or "")
    if s.endswith("__subpages"):
        return "subpages"
    if s.endswith("__details") or "__details__" in s:
        return "details"
    return None


def _base_notion_id(key: str) -> str:
    """合成キー (`<id>__subpages`, `<id>__details`, `<id>__details__2`) から元の Notion ID を返す。"""
    s = str(key or "")
    for sep in ("__subpages", "__details__", "__details"):
        if sep in s:
            return s.split(sep, 1)[0]
    return s


def _has_agg_marker(kind: str, storage_html: str) -> bool:
    """集約ページ生成時に必ず出力されるマーカーが storage HTML に含まれるか判定する。"""
    body = str(storage_html or "")
    if kind == "subpages":
        return "row-subpages-top" in body
    if kind == "details":
        return ("親データベース" in body) or ("目次（集約レコード一覧）" in body)
    return True


def collect_agg_targets_from_registry(
    reg_paths: List[str],
    space_keys: List[str],
    kind_filter: str = "all",
) -> Tuple[List[Dict[str, Any]], Dict[str, List[Dict[str, str]]]]:
    """registry.json から検査対象の集約ページ一覧と、各 confluence_id に紐付く集約メンバー一覧を収集する。"""
    sk_set = {s.strip() for s in space_keys if s and s.strip()}
    targets_by_cid: Dict[str, Dict[str, Any]] = {}
    members_by_cid: Dict[str, List[Dict[str, str]]] = defaultdict(list)

    default_sk = next(iter(sk_set), "")
    for rp in reg_paths:
        if not rp or not os.path.exists(rp):
            continue
        reg = load_registry_file(rp, default_space_key=default_sk)
        nodes = reg.get("nodes") or {}
        for k, info in nodes.items():
            if not isinstance(info, dict):
                continue
            cid = str(info.get("confluence_id") or "").strip()
            if not cid:
                continue
            sk = str(info.get("space_key") or "").strip()
            if info.get("aggregated_page_title") or info.get("aggregated_anchor"):
                members_by_cid[cid].append({
                    "notion_id": str(info.get("notion_id") or k),
                    "title": str(info.get("title") or ""),
                    "node_type": str(info.get("node_type") or ""),
                })
                continue
            agg_kind = _classify_agg_key(k)
            if not agg_kind:
                continue
            if kind_filter != "all" and agg_kind != kind_filter:
                continue
            if sk_set and sk and sk not in sk_set:
                continue
            if cid not in targets_by_cid:
                targets_by_cid[cid] = {
                    "registry_key": str(k),
                    "base_notion_id": _base_notion_id(k),
                    "kind": agg_kind,
                    "confluence_id": cid,
                    "space_key": sk,
                    "registry_title": str(info.get("title") or ""),
                    "url": str(info.get("url") or ""),
                }

    targets = sorted(
        targets_by_cid.values(),
        key=lambda t: (t["space_key"], t["kind"], t["registry_title"], t["confluence_id"]),
    )
    return targets, members_by_cid


_WEBUI_SPACE_RE = re.compile(r"/spaces/([^/?#]+)", re.IGNORECASE)


def _extract_space_key_from_webui(webui: str) -> str:
    m = _WEBUI_SPACE_RE.search(str(webui or ""))
    return m.group(1) if m else ""


def _fetch_page_body(
    session: requests.Session,
    base_url: str,
    auth: Tuple[str, str],
    page_id: str,
    version: Optional[int] = None,
) -> Tuple[int, Optional[Dict[str, Any]], str]:
    params: Dict[str, Any] = {"body-format": "storage"}
    if version is not None:
        params["version"] = int(version)
    url = f"{base_url}/api/v2/pages/{page_id}"
    try:
        resp = _http_request_with_retry(
            session,
            "GET",
            url,
            auth=auth,
            params=params,
            timeout=30,
        )
    except Exception as e:
        return 0, None, str(e)
    if resp.status_code != 200:
        return resp.status_code, None, (resp.text or "")[:200]
    try:
        return 200, resp.json(), ""
    except Exception as e:
        return 200, None, f"json decode error: {e}"


def _update_page_body_v2(
    session: requests.Session,
    base_url: str,
    auth: Tuple[str, str],
    page_id: str,
    title: str,
    body: str,
    current_version: int,
    message: str = "",
) -> Tuple[int, str]:
    url = f"{base_url}/api/v2/pages/{page_id}"
    version_obj: Dict[str, Any] = {"number": int(current_version) + 1}
    if message:
        version_obj["message"] = message
    payload: Dict[str, Any] = {
        "id": str(page_id),
        "status": "current",
        "title": title,
        "body": {
            "representation": "storage",
            "value": body,
        },
        "version": version_obj,
    }
    put_timeout = max(120, min(300, 90 + (len(body or "") // 8192)))
    try:
        resp = _http_request_with_retry(
            session,
            "PUT",
            url,
            auth=auth,
            json_body=payload,
            timeout=put_timeout,
        )
    except Exception as e:
        return 0, str(e)
    if resp.status_code != 200:
        return resp.status_code, (resp.text or "")[:300]
    return 200, ""


def _find_latest_valid_agg_version(
    session: requests.Session,
    base_url: str,
    auth: Tuple[str, str],
    page_id: str,
    kind: str,
    cur_ver: int,
    max_lookback: int = 20,
) -> Tuple[Optional[int], str, str, str]:
    """cur_ver - 1 から過去方向へ遡り、集約マーカーを含む最新の正常バージョンを返す。
    戻り値: (version_number or None, title, storage_body, error_note)
    """
    if cur_ver < 2:
        return None, "", "", "cur_ver=1 (no prior version)"
    low_ver = max(1, cur_ver - max(1, int(max_lookback)))
    errors: List[str] = []
    for v in range(cur_ver - 1, low_ver - 1, -1):
        code, data, err = _fetch_page_body(session, base_url, auth, page_id, version=v)
        if code != 200 or not isinstance(data, dict):
            errors.append(f"v{v}:HTTP {code}" if code else f"v{v}:{err}")
            continue
        v_body = (((data.get("body") or {}).get("storage") or {}).get("value")) or ""
        if _has_agg_marker(kind, v_body):
            return v, str(data.get("title") or ""), v_body, ""
    if errors:
        return None, "", "", f"no agg marker in v{cur_ver - 1}..v{low_ver} ({', '.join(errors[:3])})"
    return None, "", "", f"no agg marker in v{cur_ver - 1}..v{low_ver}"


def load_issue_cids_from_csv(csv_path: str) -> List[str]:
    """前回出力 CSV から OVERWRITTEN_* の confluence_id 一覧を読み込む。"""
    cids: List[str] = []
    seen = set()
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            st = str(row.get("status") or "").strip()
            cid = str(row.get("confluence_id") or "").strip()
            if st in ("OVERWRITTEN_SUBPAGES", "OVERWRITTEN_DETAILS") and cid and cid not in seen:
                seen.add(cid)
                cids.append(cid)
    return cids


def inspect_agg_targets(
    session: requests.Session,
    base_url: str,
    web_base_url: str,
    auth: Tuple[str, str],
    targets: List[Dict[str, Any]],
    members_by_cid: Dict[str, List[Dict[str, str]]],
    workers: int = 6,
    restore_latest_agg: bool = False,
    apply_restore: bool = False,
    max_lookback: int = 20,
) -> List[Dict[str, Any]]:
    """対象集約ページ群を並列取得し、本文マーカー欠落（上書き被害）判定および必要時の過去正常バージョン復元を行う。"""
    def _check_one(t: Dict[str, Any]) -> Dict[str, Any]:
        cid = t["confluence_id"]
        kind = t["kind"]
        members = members_by_cid.get(cid) or []
        row: Dict[str, Any] = {
            "status": "OK",
            "kind": kind,
            "space_key": t["space_key"],
            "confluence_id": cid,
            "registry_key": t["registry_key"],
            "base_notion_id": t["base_notion_id"],
            "registry_title": t["registry_title"],
            "current_title": "",
            "current_version": "",
            "parent_id": "",
            "parent_title": "",
            "latest_agg_version": "",
            "latest_agg_title": "",
            "latest_agg_body_len": "",
            "restore_status": "",
            "member_count": len(members),
            "members_preview": " | ".join(
                f"{m['title']}({m['notion_id'][:8]})" for m in members[:5]
            ),
            "url": t["url"] or f"{web_base_url}/spaces/{t['space_key']}/pages/{cid}",
            "note": "",
        }
        code, data, err = _fetch_page_body(session, base_url, auth, cid)
        if code != 200 or not isinstance(data, dict):
            row["status"] = "NOT_FOUND_OR_ERROR"
            row["note"] = f"HTTP {code}: {err}" if code else err
            return row

        page_status = str(data.get("status") or "")
        cur_title = str(data.get("title") or "")
        cur_ver = int((data.get("version") or {}).get("number") or 0)
        webui = str(((data.get("_links") or {}).get("webui")) or "")
        cur_sk = (
            str((data.get("space") or {}).get("key") or "")
            or _extract_space_key_from_webui(webui)
            or t["space_key"]
            or ""
        )
        cur_body = (((data.get("body") or {}).get("storage") or {}).get("value")) or ""
        ancestors = data.get("ancestors") or []
        parent = ancestors[-1] if (isinstance(ancestors, list) and ancestors and isinstance(ancestors[-1], dict)) else {}

        row["space_key"] = cur_sk
        row["current_title"] = cur_title
        row["current_version"] = cur_ver
        row["parent_id"] = str(parent.get("id") or data.get("parentId") or "")
        row["parent_title"] = str(parent.get("title") or "")
        if cur_sk:
            row["url"] = t["url"] or (f"{web_base_url}{webui}" if webui else f"{web_base_url}/spaces/{cur_sk}/pages/{cid}")

        if page_status == "trashed":
            row["status"] = "TRASHED"
            return row

        if _has_agg_marker(kind, cur_body):
            row["status"] = "OK"
            return row

        row["status"] = "OVERWRITTEN_SUBPAGES" if kind == "subpages" else "OVERWRITTEN_DETAILS"
        found_ver, found_title, found_body, hist_note = _find_latest_valid_agg_version(
            session,
            base_url,
            auth,
            cid,
            kind=kind,
            cur_ver=cur_ver,
            max_lookback=max_lookback,
        )
        if hist_note:
            row["note"] = hist_note
        if found_ver is None:
            row["restore_status"] = "NO_VALID_HISTORY"
            return row

        row["latest_agg_version"] = found_ver
        row["latest_agg_title"] = found_title
        row["latest_agg_body_len"] = len(found_body)
        if restore_latest_agg:
            if not apply_restore:
                row["restore_status"] = "DRY_RUN_READY"
            else:
                upd_code, upd_err = _update_page_body_v2(
                    session,
                    base_url,
                    auth,
                    page_id=cid,
                    title=cur_title,
                    body=found_body,
                    current_version=cur_ver,
                    message=f"Restore aggregated page from v{found_ver}",
                )
                if upd_code == 200:
                    row["restore_status"] = "RESTORED"
                else:
                    row["restore_status"] = "RESTORE_FAILED"
                    row["note"] = f"PUT HTTP {upd_code}: {upd_err}" if upd_code else f"PUT error: {upd_err}"
        else:
            row["restore_status"] = "CANDIDATE_FOUND"
        return row

    results: List[Dict[str, Any]] = []
    max_w = max(1, min(int(workers or 6), len(targets) or 1))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as ex:
        futs = [ex.submit(_check_one, t) for t in targets]
        done = 0
        total = len(futs)
        for fut in concurrent.futures.as_completed(futs):
            results.append(fut.result())
            done += 1
            if done % 50 == 0 or done == total:
                print(f"[PROGRESS] {done}/{total} ページ確認完了", file=sys.stderr)

    results.sort(key=lambda r: (r["status"] == "OK", r["space_key"], r["kind"], r["current_title"], r["confluence_id"]))
    return results


def main(argv: Optional[List[str]] = None) -> int:
    from dotenv import load_dotenv

    load_dotenv(".env")
    parser = argparse.ArgumentParser(
        description="registry.json の __subpages / __details ページを読み取り専用で検査し、上書き被害を検出します。"
    )
    parser.add_argument("project_id", nargs="?", default="", help="プロジェクト ID またはディレクトリパス（--registry のみ指定時は省略可）")
    parser.add_argument("--base-dir", default="projects", help="プロジェクト親ディレクトリ（既定: projects）")
    parser.add_argument("--env", choices=("test", "prod"), default="prod", help="対象環境（既定: prod）")
    parser.add_argument("--space-key", action="append", default=[], help="対象スペースキー（省略時はプロジェクト全スペース）")
    parser.add_argument("--registry", action="append", default=[], help="registry.json パス（複数指定可）")
    parser.add_argument("--kind", choices=("all", "subpages", "details"), default="all", help="検査対象種別（既定: all）")
    parser.add_argument("--workers", type=int, default=6, help="並列 GET ワーカー数（既定: 6）")
    parser.add_argument("--from-csv", default="", help="前回出力 CSV から OVERWRITTEN_* の confluence_id のみ再検査・復元する")
    parser.add_argument("--max-lookback", type=int, default=20, help="過去バージョンを遡る最大バージョン数（既定: 20）")
    parser.add_argument("--restore-latest-agg", action="store_true", help="集約マーカーを持つ最新過去バージョンへ復元（既定 DRY-RUN）")
    parser.add_argument("--apply", action="store_true", help="--restore-latest-agg 時に実際に Confluence を更新する")
    parser.add_argument("--limit", type=int, default=100, help="異常明細の表示上限（0=全件、既定: 100）")
    parser.add_argument("--csv", default="", help="結果 CSV 出力パス")
    args = parser.parse_args(argv)
    if args.apply and not args.restore_latest_agg:
        parser.error("--apply は --restore-latest-agg と併用してください。")

    proj_dir = resolve_project_dir(args.project_id, base_dir=args.base_dir) if args.project_id else ""
    reg_paths: List[str] = list(args.registry)
    if proj_dir:
        p = os.path.join(proj_dir, args.env, "registry.json")
        if p not in reg_paths:
            reg_paths.append(p)
    if not reg_paths:
        parser.error("project_id または --registry が必要です。")

    space_keys = _normalize_space_keys(args.space_key)
    if not space_keys and proj_dir:
        space_keys = get_project_space_keys(proj_dir, env=args.env)
    if not space_keys:
        space_keys = _normalize_space_keys([], os.environ.get("CONFLUENCE_SPACE_KEY", ""))

    base_url = (os.environ.get("CONFLUENCE_API_URL") or os.environ.get("CONFLUENCE_URL") or "").strip().rstrip("/")
    web_base_url = (os.environ.get("CONFLUENCE_URL") or base_url).strip().rstrip("/")
    if base_url and not base_url.endswith("/wiki"):
        base_url = f"{base_url}/wiki"
    if web_base_url and not web_base_url.endswith("/wiki"):
        web_base_url = f"{web_base_url}/wiki"
    username = (os.environ.get("CONFLUENCE_USERNAME") or os.environ.get("CONFLUENCE_SCOPED_USERNAME") or "").strip()
    token = (os.environ.get("CONFLUENCE_API_TOKEN") or os.environ.get("CONFLUENCE_SCOPED_API_TOKEN") or "").strip()
    if not (base_url and username and token):
        raise RuntimeError("Confluence 認証情報が .env に見つかりません。")

    targets, members_by_cid = collect_agg_targets_from_registry(
        reg_paths=reg_paths,
        space_keys=space_keys,
        kind_filter=args.kind,
    )
    if args.from_csv:
        only_cids = set(load_issue_cids_from_csv(args.from_csv))
        targets = [t for t in targets if t["confluence_id"] in only_cids]
    print(
        f"[INFO] 検査対象: {len(targets)} ページ (kind={args.kind}, spaces={', '.join(space_keys) or 'ALL'})",
        file=sys.stderr,
    )
    if not targets:
        print("検査対象の集約ページ (__subpages / __details) が見つかりませんでした。")
        return 0

    session = requests.Session()
    results = inspect_agg_targets(
        session=session,
        base_url=base_url,
        web_base_url=web_base_url,
        auth=(username, token),
        targets=targets,
        members_by_cid=members_by_cid,
        workers=args.workers,
        restore_latest_agg=args.restore_latest_agg,
        apply_restore=args.apply,
        max_lookback=args.max_lookback,
    )

    by_status: Dict[str, int] = defaultdict(int)
    by_restore: Dict[str, int] = defaultdict(int)
    for r in results:
        by_status[r["status"]] += 1
        if r.get("restore_status"):
            by_restore[r["restore_status"]] += 1

    print(f"\n=== 集約ページ上書き検査サマリー ({len(results)} ページ) ===")
    for st in ("OVERWRITTEN_SUBPAGES", "OVERWRITTEN_DETAILS", "NOT_FOUND_OR_ERROR", "TRASHED", "OK"):
        print(f"  - {st:22s}: {by_status.get(st, 0)} 件")
    if by_restore:
        print("\n=== 復元ステータス集計 ===")
        for rst, cnt in sorted(by_restore.items()):
            print(f"  - {rst:22s}: {cnt} 件")

    issues = [r for r in results if r["status"] != "OK"]
    shown = 0
    for r in issues:
        shown += 1
        if args.limit and shown > args.limit:
            print(f"... (limit={args.limit} 件で打ち切り。全件は --csv で出力してください)")
            break
        print(
            f"[{r['status']}/{r['restore_status'] or '-'}] {r['space_key']} [{r['current_title'] or r['registry_title']}] "
            f"(ID:{r['confluence_id']}, cur=v{r['current_version'] or '?'}, restore=v{r['latest_agg_version'] or '-'}, "
            f"len={r['latest_agg_body_len'] or '-'}) "
            f"base_nid={r['base_notion_id']} parent={r['parent_title']!r}({r['parent_id']}) "
            f"members={r['member_count']}"
        )
        if r["members_preview"]:
            print(f"    members: {r['members_preview']}")
        if r["note"]:
            print(f"    note: {r['note']}")

    if args.csv:
        out_dir = os.path.dirname(os.path.abspath(args.csv))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(args.csv, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=[
                    "status",
                    "restore_status",
                    "kind",
                    "space_key",
                    "confluence_id",
                    "registry_key",
                    "base_notion_id",
                    "registry_title",
                    "current_title",
                    "current_version",
                    "latest_agg_version",
                    "latest_agg_title",
                    "latest_agg_body_len",
                    "parent_id",
                    "parent_title",
                    "member_count",
                    "members_preview",
                    "url",
                    "note",
                ],
                extrasaction="ignore",
            )
            writer.writeheader()
            writer.writerows(results)
        print(f"CSV を出力しました: {args.csv}")

    return 1 if by_restore.get("RESTORE_FAILED", 0) > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
