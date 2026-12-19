"""
最終移行完了時に Notion 側ページの先頭へ「Confluence 移行済み」コールアウトを付与し、
ロールバック時に追記したコールアウトブロックのみを安全に削除するためのモジュール。

ルール:
- タイトルは変更しない（先頭コールアウト追記のみ）。
- 通常ページ（DBレコード配下でないもの）および DB本体は常にマーク対象。
- DBレコードページ（database_row）およびその子ページ・孫ページ（全子孫）は、
  DBレコード（同一DB配下）以外のページまたは他DBから参照されている場合のみマーク対象。
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import tempfile
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

from src.extractor import is_empty_database_row, normalize_notion_id
from src.network_retry import execute_with_dns_recovery

logger = logging.getLogger(__name__)

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}"
)
DEFAULT_CALLOUT_TEMPLATE = "このページは Confluence へ移行済みです: {confluence_url}"


def _format_hyphenated_uuid(nid: str) -> str:
    clean = normalize_notion_id(nid)
    if len(clean) == 32:
        return f"{clean[:8]}-{clean[8:12]}-{clean[12:16]}-{clean[16:20]}-{clean[20:]}"
    return nid


def collect_external_referenced_row_and_descendant_ids(root_node: Any) -> Set[str]:
    """
    DBレコード（database_row）およびその子孫ページのうち、
    「DBレコード（およびその子孫）以外の通常ページ、または別のDB」から参照されている
    ノードの正規化ID集合を返す。
    """
    row_or_desc_to_owner_db: Dict[str, str] = {}

    def _index(node: Any, current_db_id: Optional[str] = None, inside_row_db_id: Optional[str] = None) -> None:
        if node is None:
            return
        if getattr(node, "_is_virtual_container", False):
            for c in (getattr(node, "children", None) or []):
                _index(c, None, None)
            return

        ntype = getattr(node, "node_type", "page")
        nid = normalize_notion_id(getattr(node, "id", "") or "")
        if ntype == "database_row" and is_empty_database_row(node):
            return

        if ntype == "database":
            next_db = nid or current_db_id
            for c in (getattr(node, "children", None) or []):
                _index(c, current_db_id=next_db, inside_row_db_id=inside_row_db_id)
            return

        if ntype == "database_row":
            owner = inside_row_db_id or current_db_id
            if nid and owner:
                row_or_desc_to_owner_db[nid] = owner
            for c in (getattr(node, "children", None) or []):
                _index(c, current_db_id=current_db_id, inside_row_db_id=owner)
            return

        # 通常ページ: DBレコード配下であれば同じ owner DB に紐づく子孫として登録
        if inside_row_db_id and nid:
            row_or_desc_to_owner_db[nid] = inside_row_db_id
        for c in (getattr(node, "children", None) or []):
            _index(c, current_db_id=current_db_id, inside_row_db_id=inside_row_db_id)

    _index(root_node)
    if not row_or_desc_to_owner_db:
        return set()

    referenced: Set[str] = set()

    def _scan_refs(val: Any, source_is_normal_page: bool, source_db_id: Optional[str]) -> None:
        if val is None:
            return
        if isinstance(val, str):
            for m in _UUID_RE.findall(val):
                norm_u = normalize_notion_id(m)
                owner_db = row_or_desc_to_owner_db.get(norm_u)
                if not owner_db:
                    continue
                # DBレコード以外の通常ページからの参照、または別DBからの参照であれば対象
                if source_is_normal_page or (source_db_id and owner_db != source_db_id):
                    referenced.add(norm_u)
        elif isinstance(val, dict):
            for v in val.values():
                _scan_refs(v, source_is_normal_page, source_db_id)
        elif isinstance(val, (list, tuple, set)):
            for item in val:
                _scan_refs(item, source_is_normal_page, source_db_id)

    def _walk_sources(node: Any, current_db_id: Optional[str] = None, inside_row: bool = False) -> None:
        if node is None:
            return
        if getattr(node, "_is_virtual_container", False):
            for c in (getattr(node, "children", None) or []):
                _walk_sources(c, None, False)
            return

        ntype = getattr(node, "node_type", "page")
        nid = normalize_notion_id(getattr(node, "id", "") or "")
        if ntype == "database_row" and is_empty_database_row(node):
            return

        if ntype == "database":
            next_db = nid or current_db_id
            _scan_refs(getattr(node, "blocks", None), source_is_normal_page=False, source_db_id=next_db)
            for c in (getattr(node, "children", None) or []):
                _walk_sources(c, current_db_id=next_db, inside_row=inside_row)
            return

        if ntype == "database_row":
            # DBレコードからの参照は「別DBへの参照」のみカウント（同一DBレコード同士は除外）
            _scan_refs(getattr(node, "properties", None), source_is_normal_page=False, source_db_id=current_db_id)
            _scan_refs(getattr(node, "blocks", None), source_is_normal_page=False, source_db_id=current_db_id)
            for c in (getattr(node, "children", None) or []):
                _walk_sources(c, current_db_id=current_db_id, inside_row=True)
            return

        # 通常ページ: DBレコード配下の子孫ページでない場合のみ「DBレコード以外の参照元」として扱う
        is_normal = not inside_row
        _scan_refs(getattr(node, "properties", None), source_is_normal_page=is_normal, source_db_id=current_db_id if inside_row else None)
        _scan_refs(getattr(node, "blocks", None), source_is_normal_page=is_normal, source_db_id=current_db_id if inside_row else None)
        for c in (getattr(node, "children", None) or []):
            _walk_sources(c, current_db_id=current_db_id, inside_row=inside_row)

    _walk_sources(root_node)
    return referenced


def select_nodes_for_notion_mark(
    root_node: Any,
    migration_map: Dict[str, Dict[str, Any]],
) -> List[Dict[str, str]]:
    """
    Notion 移行済みコールアウト付与対象のノード一覧を返す。
    - 通常ページ（DBレコード配下でないもの）と DB本体: 常に含める
    - DBレコードページおよびその子孫ページ: DBレコード以外（または別DB）からの参照がある場合のみ含める
    """
    norm_mmap: Dict[str, Dict[str, Any]] = {}
    for k, v in (migration_map or {}).items():
        nk = normalize_notion_id(k) or str(k)
        norm_mmap[nk] = v

    ext_ref_row_ids = collect_external_referenced_row_and_descendant_ids(root_node)
    selected: List[Dict[str, str]] = []
    seen: Set[str] = set()

    def _walk(node: Any, inside_row: bool = False) -> None:
        if node is None:
            return
        if getattr(node, "_is_virtual_container", False):
            for c in (getattr(node, "children", None) or []):
                _walk(c, inside_row=False)
            return

        ntype = getattr(node, "node_type", "page")
        if ntype == "database_row" and is_empty_database_row(node):
            return

        raw_id = getattr(node, "id", "") or ""
        nid = normalize_notion_id(raw_id) or str(raw_id)
        minfo = norm_mmap.get(nid) or (migration_map or {}).get(raw_id)
        if ntype == "database":
            w_info = norm_mmap.get(f"{nid}__wrapper") or (migration_map or {}).get(f"{raw_id}__wrapper") or {}
            conf_url = str(
                w_info.get("url")
                or (minfo or {}).get("wrapper_url")
                or (minfo or {}).get("url")
                or ""
            )
        else:
            conf_url = str((minfo or {}).get("url") or "")

        is_row_or_desc = (ntype == "database_row") or inside_row
        should_mark = (not is_row_or_desc) or (nid in ext_ref_row_ids)

        if should_mark and nid and nid not in seen and conf_url:
            seen.add(nid)
            selected.append({
                "notion_id": nid,
                "page_id": _format_hyphenated_uuid(nid),
                "title": getattr(node, "title", "") or "",
                "node_type": ntype,
                "confluence_url": conf_url,
            })

        next_inside_row = inside_row or (ntype == "database_row")
        for c in (getattr(node, "children", None) or []):
            _walk(c, inside_row=next_inside_row)

    _walk(root_node)
    return selected


def estimate_notion_mark_targets(
    root_node: Any,
    migration_map: Dict[str, Dict[str, Any]],
    rate_limit_delay: float = 0.35,
    api_latency_sec: float = 0.5,
) -> Dict[str, Any]:
    """
    pre/test 完了時点で、final 時に Notion 側へ移行済みマークを付与する予定件数と推定所要時間を算出する。
    Notion API への通信は一切行わない。
    """
    targets = select_nodes_for_notion_mark(root_node, migration_map)
    pages = sum(1 for t in targets if t.get("node_type") == "page")
    databases = sum(1 for t in targets if t.get("node_type") == "database")
    rows = sum(1 for t in targets if t.get("node_type") == "database_row")
    per_item_sec = max(0.0, float(rate_limit_delay)) + max(0.0, float(api_latency_sec))
    # DB は GET + PATCH の2リクエストを想定
    est_sec = (pages + rows) * per_item_sec + databases * (per_item_sec * 1.5)
    return {
        "total": len(targets),
        "pages": pages,
        "databases": databases,
        "external_ref_rows": rows,
        "estimated_seconds": round(est_sec, 1),
    }


class NotionMigrationMarker:
    """Notion ページ先頭へ移行済みコールアウトを追記・ロールバック削除するクライアント。"""

    def __init__(
        self,
        notion_token: str,
        ledger_path: str,
        callout_template: str = DEFAULT_CALLOUT_TEMPLATE,
        rate_limit_delay: float = 0.35,
        notion_version: str = "2022-06-28",
    ):
        self.notion_token = notion_token
        self.ledger_path = ledger_path
        self.callout_template = callout_template or DEFAULT_CALLOUT_TEMPLATE
        self.rate_limit_delay = max(0.0, float(rate_limit_delay))
        self.notion_version = notion_version
        self._headers = {
            "Authorization": f"Bearer {notion_token}",
            "Notion-Version": notion_version,
            "Content-Type": "application/json",
        }
        self._ledger: Dict[str, Dict[str, Any]] = self._load_ledger()

    def _load_ledger(self) -> Dict[str, Dict[str, Any]]:
        if not self.ledger_path or not os.path.exists(self.ledger_path):
            return {}
        try:
            with open(self.ledger_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception as e:
            logger.warning(f"Failed to load Notion mark ledger {self.ledger_path}: {e}")
            return {}

    def _save_ledger(self) -> None:
        if not self.ledger_path:
            return
        parent = os.path.dirname(os.path.abspath(self.ledger_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".notion_marked_", suffix=".tmp", dir=parent or ".")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._ledger, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self.ledger_path)
            try:
                os.chmod(self.ledger_path, 0o600)
            except Exception:
                pass
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            raise

    def _build_mark_rich_text(self, confluence_url: str, trailing_newline: bool = False) -> List[Dict[str, Any]]:
        prefix_text = self.callout_template.split("{confluence_url}")[0] if "{confluence_url}" in self.callout_template else f"{self.callout_template} "
        rich_text: List[Dict[str, Any]] = []
        if prefix_text:
            rich_text.append({"type": "text", "text": {"content": prefix_text}})
        rich_text.append({
            "type": "text",
            "text": {
                "content": confluence_url,
                "link": {"url": confluence_url},
            },
        })
        if trailing_newline:
            rich_text.append({"type": "text", "text": {"content": "\n\n"}})
        return rich_text

    def _build_callout_block(self, confluence_url: str) -> Dict[str, Any]:
        rich_text = self._build_mark_rich_text(confluence_url, trailing_newline=False)
        return {
            "object": "block",
            "type": "callout",
            "callout": {
                "icon": {"type": "emoji", "emoji": "✅"},
                "color": "green_background",
                "rich_text": rich_text,
            },
        }

    def mark_page(
        self,
        notion_id: str,
        confluence_url: str,
        group_id: str = "",
        title: str = "",
        dry_run: bool = False,
    ) -> Tuple[bool, Optional[str]]:
        """1ページに先頭コールアウトを追記し、(成功フラグ, callout_block_id) を返す。"""
        nid = normalize_notion_id(notion_id) or str(notion_id)
        if nid in self._ledger and self._ledger[nid].get("callout_block_id"):
            return True, str(self._ledger[nid]["callout_block_id"])
        if dry_run:
            return True, None

        page_uuid = _format_hyphenated_uuid(nid)
        url = f"https://api.notion.com/v1/blocks/{page_uuid}/children"
        callout_block = self._build_callout_block(confluence_url)

        # 先頭追記（position: {"type": "start"}）を試み、非対応時は標準追記にフォールバック
        payload_start = {"children": [callout_block], "position": {"type": "start"}}
        res = execute_with_dns_recovery(
            lambda: requests.patch(url, headers=self._headers, json=payload_start, timeout=30),
            action_desc=f"Notion mark_page({page_uuid})",
            sleep_fn=time.sleep,
            monotonic_fn=time.monotonic,
            logger_obj=logger,
        )
        if res.status_code == 400 and "position" in (res.text or "").lower():
            res = execute_with_dns_recovery(
                lambda: requests.patch(url, headers=self._headers, json={"children": [callout_block]}, timeout=30),
                action_desc=f"Notion mark_page_fallback({page_uuid})",
                sleep_fn=time.sleep,
                monotonic_fn=time.monotonic,
                logger_obj=logger,
            )
        if not res.ok:
            logger.warning(f"Failed to append migrated callout to Notion page {page_uuid} ({title}): HTTP {res.status_code} - {res.text[:200]}")
            return False, None

        results = (res.json() or {}).get("results") or []
        block_id = str(results[0]["id"]) if results and isinstance(results[0], dict) and results[0].get("id") else ""
        self._ledger[nid] = {
            "notion_id": nid,
            "page_id": page_uuid,
            "mark_type": "page_callout",
            "title": title,
            "group_id": group_id,
            "confluence_url": confluence_url,
            "callout_block_id": block_id,
            "marked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        self._save_ledger()
        if self.rate_limit_delay > 0:
            time.sleep(self.rate_limit_delay)
        return True, block_id

    def mark_database(
        self,
        notion_id: str,
        confluence_url: str,
        group_id: str = "",
        title: str = "",
        dry_run: bool = False,
    ) -> Tuple[bool, Optional[str]]:
        """DB本体の説明欄(description)の先頭に移行済み説明を追記する（既存説明文は維持し、ロールバック用に元のdescriptionを保存）。"""
        nid = normalize_notion_id(notion_id) or str(notion_id)
        if nid in self._ledger and self._ledger[nid].get("mark_type") == "db_description":
            return True, "db_description"
        if dry_run:
            return True, None

        db_uuid = _format_hyphenated_uuid(nid)
        url = f"https://api.notion.com/v1/databases/{db_uuid}"
        r_get = execute_with_dns_recovery(
            lambda: requests.get(url, headers=self._headers, timeout=30),
            action_desc=f"Notion mark_database_get({db_uuid})",
            sleep_fn=time.sleep,
            monotonic_fn=time.monotonic,
            logger_obj=logger,
        )
        if not r_get.ok:
            logger.warning(f"Failed to fetch Notion database {db_uuid} ({title}) for description mark: HTTP {r_get.status_code}")
            return False, None

        cur_desc = (r_get.json() or {}).get("description") or []
        if not isinstance(cur_desc, list):
            cur_desc = []
        prefix_rt = self._build_mark_rich_text(confluence_url, trailing_newline=bool(cur_desc))
        # PATCH 送信用に最小限の rich_text 要素へ正規化しつつ元の description も保持
        new_desc = [*prefix_rt, *cur_desc]
        r_patch = execute_with_dns_recovery(
            lambda: requests.patch(url, headers=self._headers, json={"description": new_desc}, timeout=30),
            action_desc=f"Notion mark_database_patch({db_uuid})",
            sleep_fn=time.sleep,
            monotonic_fn=time.monotonic,
            logger_obj=logger,
        )
        if not r_patch.ok:
            logger.warning(f"Failed to update Notion database description {db_uuid} ({title}): HTTP {r_patch.status_code} - {r_patch.text[:200]}")
            return False, None

        self._ledger[nid] = {
            "notion_id": nid,
            "page_id": db_uuid,
            "mark_type": "db_description",
            "title": title,
            "group_id": group_id,
            "confluence_url": confluence_url,
            "prev_description": cur_desc,
            "marked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        self._save_ledger()
        if self.rate_limit_delay > 0:
            time.sleep(self.rate_limit_delay)
        return True, "db_description"

    def mark_nodes(
        self,
        targets: List[Dict[str, str]],
        group_id: str = "",
        dry_run: bool = False,
        progress_interval: int = 10,
    ) -> Dict[str, int]:
        """対象ノード群へ冪等に移行済みマーク（通常ページ=先頭コールアウト、DB=説明欄先頭追記）を付与する。"""
        total = len(targets)
        stats = {"total": total, "marked": 0, "skipped": 0, "failed": 0}
        for idx, item in enumerate(targets, start=1):
            nid = normalize_notion_id(item["notion_id"]) or item["notion_id"]
            title = item.get("title", "")
            existing = self._ledger.get(nid) or {}
            if existing.get("callout_block_id") or existing.get("mark_type") == "db_description":
                stats["skipped"] += 1
                continue
            if item.get("node_type") == "database":
                ok, _ = self.mark_database(
                    notion_id=nid,
                    confluence_url=item["confluence_url"],
                    group_id=group_id,
                    title=title,
                    dry_run=dry_run,
                )
            else:
                ok, _ = self.mark_page(
                    notion_id=nid,
                    confluence_url=item["confluence_url"],
                    group_id=group_id,
                    title=title,
                    dry_run=dry_run,
                )
            if ok:
                stats["marked"] += 1
            else:
                stats["failed"] += 1
                logger.error(f"[NotionMark {idx}/{total}] Failed: [{title}] ({nid})")
            if progress_interval > 0 and (idx % progress_interval == 0 or idx == total):
                logger.info(
                    f"[NotionMark {idx}/{total}] progress: marked={stats['marked']}, "
                    f"skipped={stats['skipped']}, failed={stats['failed']}"
                )
        return stats

    def unmark_group(self, group_id: str, dry_run: bool = True) -> Dict[str, Any]:
        """指定グループで付与したコールアウトブロック／DB説明欄追記のみを取り消し、台帳から除去する。"""
        targets = [
            (nid, info)
            for nid, info in list(self._ledger.items())
            if info.get("group_id") == group_id
            and (info.get("callout_block_id") or info.get("mark_type") == "db_description")
        ]
        summary: Dict[str, Any] = {
            "planned": len(targets),
            "deleted": 0,
            "failed": 0,
            "items": [
                {
                    "notion_id": nid,
                    "title": info.get("title", ""),
                    "mark_type": info.get("mark_type") or "page_callout",
                    "callout_block_id": info.get("callout_block_id", ""),
                }
                for nid, info in targets
            ],
        }
        if dry_run or not targets:
            return summary

        for nid, info in targets:
            if info.get("mark_type") == "db_description":
                db_uuid = str(info.get("page_id") or _format_hyphenated_uuid(nid))
                prev_desc = info.get("prev_description") if isinstance(info.get("prev_description"), list) else []
                res = execute_with_dns_recovery(
                    lambda: requests.patch(
                        f"https://api.notion.com/v1/databases/{db_uuid}",
                        headers=self._headers,
                        json={"description": prev_desc},
                        timeout=30,
                    ),
                    action_desc=f"Notion unmark_database({db_uuid})",
                    sleep_fn=time.sleep,
                    monotonic_fn=time.monotonic,
                    logger_obj=logger,
                )
                if res.ok or res.status_code == 404:
                    self._ledger.pop(nid, None)
                    summary["deleted"] += 1
                else:
                    logger.warning(f"Failed to restore Notion database description {db_uuid} ({nid}): HTTP {res.status_code}")
                    summary["failed"] += 1
            else:
                bid = str(info["callout_block_id"])
                res = execute_with_dns_recovery(
                    lambda: requests.delete(f"https://api.notion.com/v1/blocks/{bid}", headers=self._headers, timeout=30),
                    action_desc=f"Notion unmark_block({bid})",
                    sleep_fn=time.sleep,
                    monotonic_fn=time.monotonic,
                    logger_obj=logger,
                )
                if res.ok or res.status_code == 404:
                    self._ledger.pop(nid, None)
                    summary["deleted"] += 1
                else:
                    logger.warning(f"Failed to delete Notion callout block {bid} (page {nid}): HTTP {res.status_code}")
                    summary["failed"] += 1
            if self.rate_limit_delay > 0:
                time.sleep(self.rate_limit_delay)
        self._save_ledger()
        return summary
