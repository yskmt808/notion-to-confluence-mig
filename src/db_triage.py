"""DB移行方式トリアージ（サイジング分析・CSVエクスポート・個別方式上書き読込）モジュール。"""

import csv
import logging
import os
import re
import tempfile
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

from src.atomic_io import replace_file_with_retry
from src.extractor import (
    analyze_database_child_page_stats,
    database_row_has_substantive_body,
    is_empty_database_row,
    is_individual_child_pages_database,
    normalize_db_title,
    normalize_notion_id,
)

VALID_DB_MODES = ("aggregated", "individual", "skip", "consolidate", "csv_only", "static_table")

LARGE_DB_ROW_THRESHOLD = 300
LARGE_DB_BODY_BLOCKS_THRESHOLD = 1000
SMALL_DB_BODY_ROW_THRESHOLD = 30
DEFAULT_STATIC_TABLE_MAX_ROWS = 100
DEFAULT_STATIC_TABLE_MAX_COLS = 15
DEFAULT_STATIC_TABLE_MAX_EMBEDDED_VIEWS = 1


def _count_db_columns(db_node: Any) -> int:
    """DBが持つプロパティ列数（タイトル列含む）を概算する。"""
    props = getattr(db_node, "properties", None) or {}
    schema = props.get("schema") if isinstance(props, dict) else None
    if isinstance(schema, dict) and schema:
        return len(schema)
    cols: Set[str] = set()
    has_title = False
    for child in (getattr(db_node, "children", None) or []):
        if getattr(child, "node_type", "") != "database_row":
            continue
        has_title = True
        cprops = getattr(child, "properties", None) or {}
        if isinstance(cprops, dict):
            for k in cprops.keys():
                if k != "schema":
                    cols.add(str(k))
    return max(len(cols), 1 if has_title else 0)


def views_config_has_rich_views(views_cfg: Any) -> bool:
    """views_config リストに board / gallery / timeline / calendar や filter / group_by 等の高度なビュー設定が含まれるか判定する。"""
    if not isinstance(views_cfg, list):
        return False
    for vc in views_cfg:
        if not isinstance(vc, dict):
            continue
        vtype = str(vc.get("type") or "table").strip().lower()
        if vtype in ("board", "gallery", "timeline", "calendar"):
            return True
        if vc.get("filter") or vc.get("quick_filters"):
            return True
        cfg = vc.get("configuration") or {}
        if isinstance(cfg, dict) and cfg.get("group_by"):
            return True
    return False


def _database_has_rich_views(db_node: Any) -> bool:
    """DBが board / gallery / timeline / calendar や filter / group_by 等の高度なビュー設定を持つか判定する。"""
    props = getattr(db_node, "properties", None) or {}
    views_cfg = (props.get("views_config") or []) if isinstance(props, dict) else []
    return views_config_has_rich_views(views_cfg)


def count_db_refs_in_blocks(blocks: List[Dict[str, Any]], target_db_ids: Set[str]) -> Dict[str, int]:
    """
    ブロック一覧（children_blocks 再帰含む）を走査し、target_db_ids（正規化ID集合）に対する
    linked_database / link_to_page 参照回数をカウントして返す。
    """
    norm_targets = {normalize_notion_id(x) or str(x) for x in (target_db_ids or set()) if x}
    counts: Dict[str, int] = {nid: 0 for nid in norm_targets}
    if not norm_targets or not blocks:
        return counts

    def _hit(candidate_ids: List[Any]) -> Optional[str]:
        for cid in candidate_ids:
            if cid:
                nid = normalize_notion_id(str(cid))
                if nid in counts:
                    return nid
        return None

    def _scan(blks: List[Dict[str, Any]]) -> None:
        for b in (blks or []):
            if not isinstance(b, dict):
                continue
            b_type = b.get("type", "")
            if b_type == "child_database" and b.get("is_linked_database"):
                c_ids: List[Any] = [b.get("database_id"), b.get("id")]
                for ds in (b.get("data_sources") or []):
                    if isinstance(ds, dict) and ds.get("id"):
                        c_ids.append(ds["id"])
                matched = _hit(c_ids)
                if matched:
                    counts[matched] += 1
            elif b_type == "link_to_page":
                lp = b.get("link_to_page") or {}
                matched = _hit([lp.get("database_id"), lp.get("page_id")])
                if matched:
                    counts[matched] += 1
            if b.get("children_blocks"):
                _scan(b["children_blocks"])

    _scan(blocks)
    return counts


def _collect_row_linked_db_ids(root_node: Any) -> Set[str]:
    """
    ツリー内の他ページ/他行から link_to_page・mention.page・rich_text href UUID・url プロパティ等で
    行（database_row）へ直接リンクされている親データベースの正規化 ID 集合を返す。
    """
    if not root_node:
        return set()
    uuid_re = re.compile(
        r"(?<![0-9a-fA-F])([0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12})(?![0-9a-fA-F])"
    )
    row_to_db: Dict[str, str] = {}

    def _index_rows(node: Any, cur_db_id: str = "") -> None:
        if node is None:
            return
        ntype = getattr(node, "node_type", "")
        nid = normalize_notion_id(getattr(node, "id", "") or "") or (getattr(node, "id", "") or "")
        next_db = cur_db_id
        if ntype == "database" and nid:
            next_db = nid
        elif ntype == "database_row" and nid and cur_db_id and not is_empty_database_row(node):
            row_to_db[nid] = cur_db_id
        for ch in (getattr(node, "children", None) or []):
            _index_rows(ch, next_db)

    _index_rows(root_node)
    if not row_to_db:
        return set()

    linked_db_ids: Set[str] = set()

    def _record_ref(raw_id_or_url: Any, self_norm_id: str) -> None:
        if not raw_id_or_url or not isinstance(raw_id_or_url, str):
            return
        for m in uuid_re.findall(raw_id_or_url):
            rn = normalize_notion_id(m)
            if rn and rn != self_norm_id and rn in row_to_db:
                linked_db_ids.add(row_to_db[rn])

    def _scan_rich_text(rt_list: Any, self_norm_id: str) -> None:
        if not isinstance(rt_list, list):
            return
        for item in rt_list:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "mention":
                m_obj = item.get("mention") or {}
                if isinstance(m_obj, dict) and m_obj.get("type") == "page":
                    pid = (m_obj.get("page") or {}).get("id")
                    _record_ref(str(pid or ""), self_norm_id)
            href = item.get("href") or ((item.get("text") or {}).get("link") or {}).get("url")
            if href:
                _record_ref(str(href), self_norm_id)

    def _scan_blocks(blocks: Any, self_norm_id: str) -> None:
        if not isinstance(blocks, list):
            return
        for b in blocks:
            if not isinstance(b, dict):
                continue
            bt = b.get("type") or ""
            if bt == "link_to_page":
                lp = b.get("link_to_page") or {}
                _record_ref(str(lp.get("page_id") or ""), self_norm_id)
            elif bt == "child_page":
                _record_ref(str(b.get("id") or ""), self_norm_id)
            body_obj = b.get(bt)
            if isinstance(body_obj, dict) and body_obj.get("rich_text"):
                _scan_rich_text(body_obj.get("rich_text"), self_norm_id)
            if b.get("children_blocks"):
                _scan_blocks(b["children_blocks"], self_norm_id)

    def _walk_refs(node: Any) -> None:
        if node is None:
            return
        self_norm = normalize_notion_id(getattr(node, "id", "") or "") or ""
        blks = getattr(node, "blocks", None)
        if blks:
            _scan_blocks(blks, self_norm)
        props = getattr(node, "properties", None)
        if isinstance(props, dict):
            for p_name, p_val in props.items():
                if p_name == "schema" or not isinstance(p_val, dict):
                    continue
                pt = p_val.get("type")
                if pt == "url":
                    _record_ref(str(p_val.get("value") or p_val.get("url") or ""), self_norm)
                elif pt in ("rich_text", "title") and p_val.get("rich_text"):
                    _scan_rich_text(p_val.get("rich_text"), self_norm)
        for ch in (getattr(node, "children", None) or []):
            _walk_refs(ch)

    _walk_refs(root_node)
    return linked_db_ids


def is_static_table_candidate(
    total_rows: int,
    col_count: int,
    embedded_view_count: int = 0,
    has_column_ref: bool = False,
    has_rich_views: bool = False,
    has_row_link_ref: bool = False,
    max_rows: int = DEFAULT_STATIC_TABLE_MAX_ROWS,
    max_cols: int = DEFAULT_STATIC_TABLE_MAX_COLS,
    max_embedded_views: int = DEFAULT_STATIC_TABLE_MAX_EMBEDDED_VIEWS,
) -> bool:
    """小規模・単純テーブル構成で埋め込みビューが閾値以下（既定: 1件以下、link_to_page除く）の DB か判定する。
    has_row_link_ref=True（本文なし行への直接リンクあり）の場合はネイティブ DB（?entryId= リンク）を優先するため除外する。"""
    if embedded_view_count > max(0, int(max_embedded_views)) or has_column_ref or has_rich_views or has_row_link_ref:
        return False
    if max_rows > 0 and total_rows > max_rows:
        return False
    if max_cols > 0 and col_count > max_cols:
        return False
    return True


def collect_static_table_candidate_ids(
    root_node: Any,
    *,
    max_rows: int = DEFAULT_STATIC_TABLE_MAX_ROWS,
    max_cols: int = DEFAULT_STATIC_TABLE_MAX_COLS,
    max_embedded_views: int = DEFAULT_STATIC_TABLE_MAX_EMBEDDED_VIEWS,
) -> Set[str]:
    """ツリー全体を走査し、小規模・単純テーブル構成の static_table 候補 DB の正規化 ID 集合を返す。"""
    if not root_node:
        return set()
    # link_to_page（単なるページリンク）は除外し、実際の child_database 埋め込みビュー数のみで判定する
    actual_embedded_counts = _count_embedded_db_views(root_node, include_page_links=False)
    referenced_db_ids = _collect_column_referenced_db_ids(root_node)
    row_linked_db_ids = _collect_row_linked_db_ids(root_node)
    candidates: Set[str] = set()

    def _walk(node: Any) -> None:
        if getattr(node, "node_type", "") == "database":
            nid = normalize_notion_id(getattr(node, "id", "") or "") or (getattr(node, "id", "") or "")
            if nid:
                stats = analyze_database_child_page_stats(node)
                col_count = _count_db_columns(node)
                has_bodyless_row_link = (nid in row_linked_db_ids) and (stats["body_rows"] == 0)
                if is_static_table_candidate(
                    total_rows=stats["total_rows"],
                    col_count=col_count,
                    embedded_view_count=actual_embedded_counts.get(nid, 0),
                    has_column_ref=(nid in referenced_db_ids),
                    has_rich_views=_database_has_rich_views(node),
                    has_row_link_ref=has_bodyless_row_link,
                    max_rows=max_rows,
                    max_cols=max_cols,
                    max_embedded_views=max_embedded_views,
                ):
                    candidates.add(nid)
        for ch in (getattr(node, "children", None) or []):
            _walk(ch)

    _walk(root_node)
    return candidates


def resolve_db_migration_mode(
    db_node: Any,
    individual_db_child_threshold: int = 0,
    mode_overrides: Optional[Dict[str, str]] = None,
    *,
    auto_static_table: bool = False,
    static_table_max_rows: int = DEFAULT_STATIC_TABLE_MAX_ROWS,
    static_table_max_cols: int = DEFAULT_STATIC_TABLE_MAX_COLS,
    static_table_candidate_ids: Optional[Set[str]] = None,
) -> str:
    """DBノードに適用される移行方式 ('aggregated' / 'individual' / 'skip' / 'csv_only' / 'static_table' 等) を解決する。"""
    norm_id = normalize_notion_id(getattr(db_node, "id", "") or "")
    raw_id = getattr(db_node, "id", "") or ""
    if mode_overrides:
        if norm_id in mode_overrides:
            return mode_overrides[norm_id]
        if raw_id in mode_overrides:
            return mode_overrides[raw_id]
    if is_individual_child_pages_database(
        db_node,
        individual_db_child_threshold=individual_db_child_threshold,
    ):
        return "individual"
    if auto_static_table:
        if static_table_candidate_ids is not None:
            if (norm_id and norm_id in static_table_candidate_ids) or (raw_id and raw_id in static_table_candidate_ids):
                return "static_table"
        else:
            stats = analyze_database_child_page_stats(db_node)
            col_count = _count_db_columns(db_node)
            if is_static_table_candidate(
                total_rows=stats["total_rows"],
                col_count=col_count,
                embedded_view_count=0,
                has_column_ref=False,
                has_rich_views=_database_has_rich_views(db_node),
                max_rows=static_table_max_rows,
                max_cols=static_table_max_cols,
            ):
                return "static_table"
    return "aggregated"


_UUID_CANDIDATE_RE = re.compile(
    r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}"
)


def _collect_column_referenced_db_ids(root_node: Any) -> Set[str]:
    """他DBの行カラム値(relation/mention/リンク等)から参照されているレコード子ページが属するDBの正規化ID集合を返す（同一DB内の自己参照は除外）。"""
    row_to_db: Dict[str, str] = {}

    def _index_rows(node: Any, current_db_nid: Optional[str] = None) -> None:
        ntype = getattr(node, "node_type", "")
        nid = normalize_notion_id(getattr(node, "id", "") or "")
        next_db_nid = nid if ntype == "database" and nid else current_db_nid
        if ntype == "database_row" and nid and current_db_nid and not is_empty_database_row(node):
            row_to_db[nid] = current_db_nid
        for c in (getattr(node, "children", None) or []):
            _index_rows(c, next_db_nid if ntype == "database" else current_db_nid)

    _index_rows(root_node)
    if not row_to_db:
        return set()

    referenced_db_ids: Set[str] = set()

    def _scan_value(val: Any, source_db_nid: Optional[str]) -> None:
        if val is None:
            return
        if isinstance(val, str):
            for m in _UUID_CANDIDATE_RE.findall(val):
                norm_u = normalize_notion_id(m)
                target_db_nid = row_to_db.get(norm_u)
                if target_db_nid and target_db_nid != source_db_nid:
                    referenced_db_ids.add(target_db_nid)
        elif isinstance(val, dict):
            for v in val.values():
                _scan_value(v, source_db_nid)
        elif isinstance(val, (list, tuple, set)):
            for item in val:
                _scan_value(item, source_db_nid)

    def _walk_props(node: Any, current_db_nid: Optional[str] = None) -> None:
        ntype = getattr(node, "node_type", "")
        nid = normalize_notion_id(getattr(node, "id", "") or "")
        next_db_nid = nid if ntype == "database" and nid else current_db_nid
        if ntype == "database_row":
            props = getattr(node, "properties", None) or {}
            if isinstance(props, dict):
                _scan_value(props, current_db_nid)
        for c in (getattr(node, "children", None) or []):
            _walk_props(c, next_db_nid if ntype == "database" else current_db_nid)

    _walk_props(root_node)
    return referenced_db_ids


def _recommend_db_triage(
    total_rows: int,
    body_rows: int,
    total_body_blocks: int,
    has_column_ref: bool = False,
) -> str:
    if body_rows == 0:
        return "詳細なし (textキーのみ)"
    is_large = total_rows >= LARGE_DB_ROW_THRESHOLD or total_body_blocks >= LARGE_DB_BODY_BLOCKS_THRESHOLD
    if has_column_ref:
        if is_large:
            return "⚠️ 大規模DB・カラム値参照あり (individual推奨)"
        return "💡 カラム値参照あり (individual推奨)"
    if is_large:
        return "⚠️ 大規模DB注意 (aggregated / skip検討)"
    if 1 <= body_rows <= SMALL_DB_BODY_ROW_THRESHOLD:
        return "💡 小規模DB (individual候補)"
    return "✅ 標準 (aggregated推奨)"


def _count_embedded_db_views(root_node: Any, *, include_page_links: bool = True) -> Dict[str, int]:
    """ツリー全体のブロックを走査し、各DB(正規化ID)が他ページからビュー埋め込み/リンク参照されている回数を集計する。"""
    db_by_norm_id: Dict[str, str] = {}
    db_by_title: Dict[str, str] = {}

    def _collect_dbs(n: Any):
        if getattr(n, "node_type", "") == "database":
            nid = normalize_notion_id(getattr(n, "id", "") or "")
            if nid:
                db_by_norm_id[nid] = nid
            title = getattr(n, "title", "")
            if title:
                s_title = str(title).strip()
                db_by_title[s_title] = nid
                norm_t = normalize_db_title(s_title)
                if norm_t and norm_t not in db_by_title:
                    db_by_title[norm_t] = nid
        for c in (getattr(n, "children", None) or []):
            _collect_dbs(c)

    _collect_dbs(root_node)
    counts: Dict[str, int] = {nid: 0 for nid in db_by_norm_id}
    if not db_by_norm_id:
        return counts

    def _resolve_target(candidate_ids: List[str], candidate_title: str = "") -> Optional[str]:
        for cid in candidate_ids:
            if cid:
                nid = normalize_notion_id(cid)
                if nid in db_by_norm_id:
                    return nid
        if candidate_title:
            s = str(candidate_title).strip()
            if s in db_by_title:
                return db_by_title[s]
            nt = normalize_db_title(s)
            if nt in db_by_title:
                return db_by_title[nt]
        return None

    def _scan_blocks(blocks: List[Dict[str, Any]]):
        for b in (blocks or []):
            if not isinstance(b, dict):
                continue
            b_type = b.get("type", "")
            if b_type == "child_database" and b.get("is_linked_database"):
                c_ids = [b.get("database_id"), b.get("id")]
                src_name = ""
                for ds in (b.get("data_sources") or []):
                    if isinstance(ds, dict):
                        if ds.get("id"):
                            c_ids.append(ds["id"])
                        if not src_name and ds.get("name"):
                            src_name = ds["name"]
                target_db = _resolve_target([c for c in c_ids if c], src_name)
                if target_db:
                    counts[target_db] = counts.get(target_db, 0) + 1
            elif include_page_links and b_type == "link_to_page":
                lp = b.get("link_to_page") or {}
                target_id = lp.get("page_id") or lp.get("database_id")
                target_db = _resolve_target([target_id] if target_id else [])
                if target_db:
                    counts[target_db] = counts.get(target_db, 0) + 1
            if b.get("children_blocks"):
                _scan_blocks(b["children_blocks"])

    def _walk_pages(n: Any):
        _scan_blocks(getattr(n, "blocks", None) or [])
        for c in (getattr(n, "children", None) or []):
            _walk_pages(c)

    _walk_pages(root_node)
    return counts


def collect_db_triage_rows(
    root_node: Any,
    individual_db_child_threshold: int = 0,
    mode_overrides: Optional[Dict[str, str]] = None,
    *,
    auto_static_table: bool = False,
    static_table_max_rows: int = DEFAULT_STATIC_TABLE_MAX_ROWS,
    static_table_max_cols: int = DEFAULT_STATIC_TABLE_MAX_COLS,
) -> List[Dict[str, Any]]:
    """ツリー内の全データベースを走査し、トリアージ分析行リストを返す。"""
    rows: List[Dict[str, Any]] = []
    if not root_node:
        return rows

    embedded_counts = _count_embedded_db_views(root_node, include_page_links=True)
    actual_embedded_counts = _count_embedded_db_views(root_node, include_page_links=False)
    referenced_db_ids = _collect_column_referenced_db_ids(root_node)
    row_linked_db_ids = _collect_row_linked_db_ids(root_node)

    seen_db_ids: Set[str] = set()

    def _walk(node: Any):
        ntype = getattr(node, "node_type", "")
        title = getattr(node, "title", "") or "(無題)"
        if ntype == "database":
            norm_id = normalize_notion_id(getattr(node, "id", "") or "") or (getattr(node, "id", "") or "")
            if norm_id and norm_id in seen_db_ids:
                return
            if norm_id:
                seen_db_ids.add(norm_id)
            stats = analyze_database_child_page_stats(node)
            children = getattr(node, "children", None) or []
            total_body_blocks = sum(
                len(getattr(c, "blocks", None) or [])
                for c in children
                if not is_empty_database_row(c) and database_row_has_substantive_body(c)
            )
            emb_cnt = embedded_counts.get(norm_id, 0)
            actual_emb_cnt = actual_embedded_counts.get(norm_id, 0)
            has_col_ref = norm_id in referenced_db_ids
            has_bodyless_row_link = (norm_id in row_linked_db_ids) and (stats["body_rows"] == 0)
            col_cnt = _count_db_columns(node)
            has_rich = _database_has_rich_views(node)
            is_static_cand = is_static_table_candidate(
                total_rows=stats["total_rows"],
                col_count=col_cnt,
                embedded_view_count=actual_emb_cnt,
                has_column_ref=has_col_ref,
                has_rich_views=has_rich,
                has_row_link_ref=has_bodyless_row_link,
                max_rows=static_table_max_rows,
                max_cols=static_table_max_cols,
            )
            mode = resolve_db_migration_mode(
                node,
                individual_db_child_threshold=individual_db_child_threshold,
                mode_overrides=mode_overrides,
                auto_static_table=auto_static_table,
                static_table_max_rows=static_table_max_rows,
                static_table_max_cols=static_table_max_cols,
                static_table_candidate_ids=({norm_id} if is_static_cand else set()),
            )
            rec = _recommend_db_triage(
                stats["total_rows"],
                stats["body_rows"],
                total_body_blocks,
                has_column_ref=has_col_ref,
            )
            if has_bodyless_row_link and mode == "aggregated":
                rec = "🔗 行への直接リンクあり (ネイティブDB推奨・詳細ページ不要)"
            elif auto_static_table and mode == "static_table":
                if actual_emb_cnt == 0:
                    rec = "⚡ 小規模独立DB (static_table自動選択)"
                else:
                    rec = f"⚡ 小規模シンプルDB (埋込{actual_emb_cnt}件/static_table自動選択)"
            rows.append({
                "db_id": norm_id,
                "db_title": title,
                "total_rows": stats["total_rows"],
                "col_count": col_cnt,
                "body_rows": stats["body_rows"],
                "body_ratio_pct": round(stats["body_ratio_pct"], 1),
                "total_body_blocks": total_body_blocks,
                "embedded_view_count": emb_cnt,
                "migration_mode": mode,
                "consolidate_target": "",
                "max_db_create_cells": "",
                "recommendation": rec,
            })
        for child in (getattr(node, "children", None) or []):
            _walk(child)

    _walk(root_node)
    # 同名DBが複数存在する場合は consolidate 候補として注記を付与
    title_groups: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        nt = normalize_db_title(r["db_title"]) or r["db_title"].strip().lower()
        if nt:
            title_groups.setdefault(nt, []).append(r)
    for grp in title_groups.values():
        if len(grp) > 1:
            for r in grp:
                r["recommendation"] = f"{r['recommendation']} / 同名DB({len(grp)}件)あり: consolidate候補"
    return rows


def export_db_triage_csv(rows: List[Dict[str, Any]], output_path: str, preserve_existing: bool = True) -> str:
    """トリアージ分析結果を UTF-8-BOM 付き CSV ファイルへ書き出す。
    preserve_existing=True（既定）かつ既存 CSV がある場合、手動設定済みの max_db_create_cells と
    consolidate_target を db_id 単位で引き継いで上書き消失を防止する。"""
    parent_dir = os.path.dirname(os.path.abspath(output_path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    preserved_cells: Dict[str, str] = {}
    preserved_consolidations: Dict[str, str] = {}
    if preserve_existing and os.path.exists(output_path):
        try:
            with open(output_path, "r", encoding="utf-8-sig", newline="") as ef:
                for er in csv.DictReader(ef):
                    raw_id = (er.get("db_id") or "").strip()
                    nid = normalize_notion_id(raw_id) or raw_id
                    if not nid:
                        continue
                    cell_val = (er.get("max_db_create_cells") or "").strip()
                    if cell_val:
                        preserved_cells[nid] = cell_val
                    cons_val = (er.get("consolidate_target") or "").strip()
                    if cons_val:
                        preserved_consolidations[nid] = cons_val
        except Exception as exc:
            logger.warning(f"既存 db_triage.csv の手動設定引き継ぎに失敗しました ({output_path}): {exc}")

    fieldnames = [
        "db_id",
        "db_title",
        "total_rows",
        "col_count",
        "body_rows",
        "body_ratio_pct",
        "total_body_blocks",
        "embedded_view_count",
        "migration_mode",
        "consolidate_target",
        "max_db_create_cells",
        "recommendation",
    ]
    preserved_cell_count = 0
    preserved_cons_count = 0
    with open(output_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            out_row = {k: r.get(k, "") for k in fieldnames}
            raw_id = str(out_row.get("db_id") or "").strip()
            nid = normalize_notion_id(raw_id) or raw_id
            if not str(out_row.get("max_db_create_cells") or "").strip() and nid in preserved_cells:
                out_row["max_db_create_cells"] = preserved_cells[nid]
                preserved_cell_count += 1
            if not str(out_row.get("consolidate_target") or "").strip() and nid in preserved_consolidations:
                out_row["consolidate_target"] = preserved_consolidations[nid]
                preserved_cons_count += 1
            writer.writerow(out_row)
    if preserved_cell_count or preserved_cons_count:
        logger.info(
            f"[db_triage] 既存 CSV から手動設定を引き継ぎました: "
            f"max_db_create_cells={preserved_cell_count}件, consolidate_target={preserved_cons_count}件"
        )
    return output_path


def _parse_triage_csv_rows(csv_path: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    """編集済みトリアージ CSV から (mode_overrides, consolidations) を読み込む。"""
    if not os.path.exists(csv_path):
        raise FileNotFoundError(f"DBトリアージCSVが見つかりません: {csv_path}")
    overrides: Dict[str, str] = {}
    consolidations: Dict[str, str] = {}
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or "db_id" not in reader.fieldnames or "migration_mode" not in reader.fieldnames:
            raise ValueError(
                f"DBトリアージCSVに必須列 (db_id, migration_mode) がありません: {csv_path}"
            )
        for line_no, row in enumerate(reader, start=2):
            raw_id = (row.get("db_id") or "").strip()
            raw_mode = (row.get("migration_mode") or "").strip()
            mode = raw_mode.lower()
            raw_target = (row.get("consolidate_target") or "").strip()
            if not raw_id or not mode:
                continue
            if mode == "csv":
                mode = "csv_only"
            if mode.startswith("consolidate:"):
                raw_target = raw_mode.split(":", 1)[1].strip()
                mode = "consolidate"
            if mode not in VALID_DB_MODES:
                raise ValueError(
                    f"DBトリアージCSV {line_no}行目の migration_mode '{mode}' は不正です "
                    f"(指定可能: {', '.join(VALID_DB_MODES)})"
                )
            norm_id = normalize_notion_id(raw_id) or raw_id
            if mode == "consolidate":
                if not raw_target:
                    raise ValueError(
                        f"DBトリアージCSV {line_no}行目で migration_mode='consolidate' が指定されていますが "
                        f"consolidate_target が空です。"
                    )
                norm_target = normalize_notion_id(raw_target) or raw_target
                if norm_target == norm_id:
                    # 統合先自身に consolidate が指定された場合は通常移行（aggregated）として扱う
                    overrides[norm_id] = "aggregated"
                else:
                    overrides[norm_id] = "consolidate"
                    consolidations[norm_id] = norm_target
            else:
                overrides[norm_id] = mode
    return overrides, consolidations


def load_db_triage_config(csv_path: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    """編集済みトリアージ CSV から (mode_overrides, consolidations) を読み込む。"""
    return _parse_triage_csv_rows(csv_path)


def load_db_triage_overrides(csv_path: str) -> Dict[str, str]:
    """編集済みトリアージ CSV から DB ID -> migration_mode の上書きマップを読み込む。"""
    overrides, _ = _parse_triage_csv_rows(csv_path)
    return overrides


def load_db_triage_consolidations(csv_path: str) -> Dict[str, str]:
    """編集済みトリアージ CSV から 統合元DB ID -> 統合先DB ID のマップを読み込む。"""
    _, consolidations = _parse_triage_csv_rows(csv_path)
    return consolidations


def load_db_triage_cell_limits(csv_path: str) -> Dict[str, int]:
    """編集済みトリアージ CSV から DB ID -> max_db_create_cells 上書き値のマップを読み込む。"""
    if not os.path.exists(csv_path):
        raise FileNotFoundError(f"DBトリアージCSVが見つかりません: {csv_path}")
    cell_limits: Dict[str, int] = {}
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or "max_db_create_cells" not in reader.fieldnames:
            return cell_limits
        for line_no, row in enumerate(reader, start=2):
            raw_id = (row.get("db_id") or "").strip()
            raw_cells = (row.get("max_db_create_cells") or "").strip()
            if not raw_id or not raw_cells:
                continue
            try:
                val = int(raw_cells)
            except ValueError:
                raise ValueError(
                    f"DBトリアージCSV {line_no}行目の max_db_create_cells '{raw_cells}' は整数で指定してください。"
                )
            if val < 0:
                raise ValueError(
                    f"DBトリアージCSV {line_no}行目の max_db_create_cells '{raw_cells}' は0以上で指定してください。"
                )
            norm_id = normalize_notion_id(raw_id) or raw_id
            cell_limits[norm_id] = val
    return cell_limits


def _parse_iso_timestamp(ts: Optional[str]) -> float:
    if not ts or not isinstance(ts, str):
        return 0.0
    s = ts.strip()
    if not s:
        return 0.0
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def apply_db_consolidations(
    root_node: Any,
    consolidations: Optional[Dict[str, str]],
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """
    consolidations (source_db_id -> target_db_id) に従い、統合元DBのレコードを統合先DBへマージする。
    同一タイトルレコードは last_edited_time が最新のもの（子ページ含む）を採用し、
    片方にしか存在しないレコード（コピー後に別側で削除されたレコード等）も和集合として保持する。
    戻り値: (解決済み source_norm_id -> target_norm_id, 敗者 row_id -> 勝者 row_id)
    """
    if not root_node or not consolidations:
        return {}, {}

    db_by_norm: Dict[str, Any] = {}

    def _index_dbs(node: Any) -> None:
        if getattr(node, "node_type", "") == "database":
            nid = normalize_notion_id(getattr(node, "id", "") or "") or (getattr(node, "id", "") or "")
            if nid:
                db_by_norm[nid] = node
        for c in (getattr(node, "children", None) or []):
            _index_dbs(c)

    _index_dbs(root_node)

    # 正規化 & 連鎖解決 (A -> B -> C の場合は A -> C)
    raw_map: Dict[str, str] = {}
    for src, tgt in consolidations.items():
        ns = normalize_notion_id(src) or src
        nt = normalize_notion_id(tgt) or tgt
        if ns and nt and ns != nt:
            raw_map[ns] = nt

    resolved_map: Dict[str, str] = {}
    for src in raw_map:
        cur = raw_map[src]
        seen = {src}
        while cur in raw_map and cur not in seen:
            seen.add(cur)
            cur = raw_map[cur]
        if cur != src and cur in db_by_norm and src in db_by_norm:
            resolved_map[src] = cur

    if not resolved_map:
        return {}, {}

    # 統合先DBごとにグループ化
    groups: Dict[str, List[str]] = {}
    for src, tgt in resolved_map.items():
        groups.setdefault(tgt, []).append(src)

    row_alias_map: Dict[str, str] = {}

    for tgt_nid, src_nids in groups.items():
        target_db = db_by_norm[tgt_nid]
        if getattr(target_db, "_consolidated_applied", False):
            continue
        target_db._consolidated_applied = True

        target_props = getattr(target_db, "properties", None)
        if not isinstance(target_props, dict):
            target_props = {}
            target_db.properties = target_props
        target_schema = target_props.setdefault("schema", {})

        # 統合先・統合元の全DBからレコードを収集（ターゲットDBを先に走査）
        ordered_dbs = [target_db] + [db_by_norm[s] for s in src_nids]
        winning_rows: Dict[str, Tuple[Any, bool]] = {}  # key -> (row_node, is_from_target)
        key_order: List[str] = []
        non_row_children: List[Any] = [
            c for c in (getattr(target_db, "children", None) or [])
            if getattr(c, "node_type", "") != "database_row"
        ]

        for db_idx, db_obj in enumerate(ordered_dbs):
            is_target = (db_idx == 0)
            src_props = getattr(db_obj, "properties", None) or {}
            src_schema = src_props.get("schema") if isinstance(src_props, dict) else None
            if isinstance(src_schema, dict) and isinstance(target_schema, dict):
                for col_name, col_info in src_schema.items():
                    if col_name not in target_schema:
                        target_schema[col_name] = col_info

            for row in (getattr(db_obj, "children", None) or []):
                if getattr(row, "node_type", "") != "database_row":
                    continue
                if is_empty_database_row(row):
                    continue
                row_title = (getattr(row, "title", "") or "").strip()
                row_key = row_title if row_title else f"__id__:{normalize_notion_id(getattr(row, 'id', '') or '') or getattr(row, 'id', '')}"

                if row_key not in winning_rows:
                    winning_rows[row_key] = (row, is_target)
                    key_order.append(row_key)
                else:
                    cur_row, cur_is_target = winning_rows[row_key]
                    cur_ts = _parse_iso_timestamp(getattr(cur_row, "last_edited_time", None))
                    new_ts = _parse_iso_timestamp(getattr(row, "last_edited_time", None))
                    replace = False
                    if new_ts > cur_ts:
                        replace = True
                    elif new_ts == cur_ts:
                        new_has_body = database_row_has_substantive_body(row)
                        cur_has_body = database_row_has_substantive_body(cur_row)
                        if new_has_body and not cur_has_body:
                            replace = True
                    if replace:
                        row_alias_map[cur_row.id] = row.id
                        winning_rows[row_key] = (row, is_target)
                    else:
                        row_alias_map[row.id] = cur_row.id

            if not is_target:
                db_obj._consolidated_into = target_db.id

        merged_rows = [winning_rows[k][0] for k in key_order]
        target_db.children = merged_rows + non_row_children
        target_db._consolidated_source_titles = list(
            dict.fromkeys(
                (getattr(db_by_norm[s], "title", "") or "").strip()
                for s in src_nids
                if (getattr(db_by_norm[s], "title", "") or "").strip()
            )
        )

    return resolved_map, row_alias_map


def format_db_triage_table(rows: List[Dict[str, Any]]) -> str:
    """標準出力用の DB トリアージ一覧テーブル文字列を整形する。"""
    if not rows:
        return "📊 [DB Triage] 対象ツリー内にデータベースは検出されませんでした。"
    lines = [
        f"📊 [DB Triage] データベース移行方式トリアージ一覧 ({len(rows)} 件):",
        "  --------------------------------------------------------------------------------",
        "  DB名 | 総行 / 本文行 (率) | 本文ブロック | ビュー埋め込み | 予定方式 | 判定メモ",
        "  --------------------------------------------------------------------------------",
    ]
    for r in rows:
        lines.append(
            f"  - {r['db_title']} ({r['db_id'][:8]}...) | "
            f"{r['total_rows']}行 / {r['body_rows']}行 ({r['body_ratio_pct']}%) | "
            f"{r['total_body_blocks']} blocks | "
            f"埋め込み: {r.get('embedded_view_count', 0)}件 | "
            f"[{r['migration_mode']}] | {r['recommendation']}"
        )
    lines.append("  --------------------------------------------------------------------------------")
    return "\n".join(lines)


def collect_db_location_index(root_node: Any) -> Dict[str, Dict[str, Any]]:
    """
    ツリー内の全データベースについて、祖先階層パス・祖先ID・親DB・レコード配下有無・
    行数/列数・他ページ/他DBからの参照情報を収集し、正規化 DB ID -> メタ情報の辞書を返す。
    """
    index: Dict[str, Dict[str, Any]] = {}
    if not root_node:
        return index

    embedded_counts = _count_embedded_db_views(root_node)
    referenced_db_ids = _collect_column_referenced_db_ids(root_node)

    def _walk(node: Any, ancestors: List[Tuple[str, str, str]]) -> None:
        if node is None:
            return
        if getattr(node, "_is_virtual_container", False):
            for c in (getattr(node, "children", None) or []):
                _walk(c, ancestors)
            return

        nid = normalize_notion_id(getattr(node, "id", "") or "") or (getattr(node, "id", "") or "")
        title = str(getattr(node, "title", "") or "(無題)")
        ntype = str(getattr(node, "node_type", "") or "page")

        if ntype == "database" and nid:
            ancestor_titles = [t for _, t, _ in ancestors if t]
            ancestor_ids = {aid for aid, _, _ in ancestors if aid}
            ancestor_db_pairs = [(aid, at) for aid, at, ant in ancestors if ant == "database" and aid]
            row_under_db_ids: Set[str] = set()
            for idx_a, (aid, _, ant) in enumerate(ancestors):
                if ant == "database" and aid:
                    if any(a_sub_type == "database_row" for _, _, a_sub_type in ancestors[idx_a + 1:]):
                        row_under_db_ids.add(aid)

            stats = analyze_database_child_page_stats(node)
            col_cnt = _count_db_columns(node)
            index[nid] = {
                "db_id": nid,
                "db_title": title,
                "ancestor_path": " / ".join(ancestor_titles),
                "ancestor_titles": ancestor_titles,
                "ancestor_ids": ancestor_ids,
                "ancestor_db_ids": [p[0] for p in ancestor_db_pairs],
                "ancestor_db_titles": [p[1] for p in ancestor_db_pairs],
                "parent_db_id": ancestor_db_pairs[-1][0] if ancestor_db_pairs else "",
                "parent_db_title": ancestor_db_pairs[-1][1] if ancestor_db_pairs else "",
                "parent_node_type": ancestors[-1][2] if ancestors else "",
                "under_db_row": any(ant == "database_row" for _, _, ant in ancestors),
                "row_under_db_ids": row_under_db_ids,
                "depth": len(ancestors),
                "total_rows": stats["total_rows"],
                "body_rows": stats["body_rows"],
                "col_count": col_cnt,
                "embedded_view_count": embedded_counts.get(nid, 0),
                "has_column_ref": (nid in referenced_db_ids),
                "has_rich_views": _database_has_rich_views(node),
            }

        next_ancestors = ancestors + [(nid, title, ntype)]
        for c in (getattr(node, "children", None) or []):
            _walk(c, next_ancestors)

    _walk(root_node, [])
    return index


def filter_db_location_entries(
    location_index: Dict[str, Dict[str, Any]],
    *,
    subtree_queries: Optional[List[str]] = None,
    path_contains: Optional[List[str]] = None,
    parent_db_queries: Optional[List[str]] = None,
    under_db_row: bool = False,
    title_exact: Optional[str] = None,
    title_contains: Optional[List[str]] = None,
    title_regex: Optional[str] = None,
    max_rows: Optional[int] = None,
    max_cols: Optional[int] = None,
    exclude_referenced: bool = False,
) -> List[Dict[str, Any]]:
    """
    collect_db_location_index の結果に対し、サブツリー・パス・親DB・レコード配下・
    タイトルパターン・サイズ・参照有無でフィルタしたエントリ一覧を返す。
    """
    sub_qs = [str(q).strip() for q in (subtree_queries or []) if str(q).strip()]
    path_subs = [str(p).strip().lower() for p in (path_contains or []) if str(p).strip()]
    pdb_qs = [str(q).strip() for q in (parent_db_queries or []) if str(q).strip()]
    t_subs = [str(s).strip().lower() for s in (title_contains or []) if str(s).strip()]
    t_re = re.compile(title_regex) if title_regex else None

    def _matches_query_in_pairs(query: str, ids_pool: Set[str], titles_pool: List[str]) -> bool:
        norm_q = normalize_notion_id(query)
        if norm_q and len(norm_q) == 32 and norm_q in ids_pool:
            return True
        q_low = query.lower()
        return any(str(t or "").strip().lower() == q_low for t in titles_pool)

    matched: List[Dict[str, Any]] = []
    for entry in location_index.values():
        db_title = str(entry.get("db_title") or "")

        if sub_qs:
            pool_ids = set(entry.get("ancestor_ids") or set()) | {entry["db_id"]}
            pool_titles = list(entry.get("ancestor_titles") or []) + [db_title]
            if not any(_matches_query_in_pairs(q, pool_ids, pool_titles) for q in sub_qs):
                continue

        if path_subs:
            full_path_low = f"{entry.get('ancestor_path', '')} / {db_title}".lower()
            if not all(sub in full_path_low for sub in path_subs):
                continue

        matched_parent_db_ids: Set[str] = set()
        if pdb_qs:
            anc_db_ids = list(entry.get("ancestor_db_ids") or [])
            anc_db_titles = list(entry.get("ancestor_db_titles") or [])
            for q in pdb_qs:
                norm_q = normalize_notion_id(q)
                q_low = q.lower()
                for aid, at in zip(anc_db_ids, anc_db_titles):
                    if (norm_q and len(norm_q) == 32 and aid == norm_q) or at.strip().lower() == q_low:
                        matched_parent_db_ids.add(aid)
            if not matched_parent_db_ids:
                continue

        if under_db_row:
            if pdb_qs:
                row_db_ids = set(entry.get("row_under_db_ids") or set())
                if not (matched_parent_db_ids & row_db_ids):
                    continue
            elif not entry.get("under_db_row"):
                continue

        if title_exact is not None and db_title.strip() != str(title_exact).strip():
            continue
        if t_subs and not all(sub in db_title.lower() for sub in t_subs):
            continue
        if t_re and not t_re.search(db_title):
            continue

        if max_rows is not None and int(entry.get("total_rows", 0)) > int(max_rows):
            continue
        if max_cols is not None and int(entry.get("col_count", 0)) > int(max_cols):
            continue
        if exclude_referenced and (int(entry.get("embedded_view_count", 0)) > 0 or bool(entry.get("has_column_ref"))):
            continue

        matched.append(entry)

    matched.sort(key=lambda e: (e.get("ancestor_path", ""), e.get("db_title", ""), e.get("db_id", "")))
    return matched


def bulk_update_db_triage_csv(
    csv_path: str,
    matched_entries: List[Dict[str, Any]],
    target_mode: str = "static_table",
    *,
    only_current_modes: Optional[Set[str]] = None,
    consolidate_target: str = "",
    max_db_create_cells: Optional[int] = None,
    apply: bool = False,
) -> Dict[str, Any]:
    """
    filter_db_location_entries で特定した DB 群について、db_triage.csv の migration_mode を一括更新する。
    apply=False の場合は CSV を書き換えず変更予定レポートのみ返す (DRY-RUN)。
    """
    eff_mode = str(target_mode or "").strip().lower()
    if eff_mode == "csv":
        eff_mode = "csv_only"
    if eff_mode not in VALID_DB_MODES:
        raise ValueError(f"不正な migration_mode です: '{target_mode}' (指定可能: {', '.join(VALID_DB_MODES)})")
    if eff_mode == "consolidate" and not str(consolidate_target or "").strip():
        raise ValueError("migration_mode='consolidate' を指定する場合は consolidate_target が必須です。")

    if not os.path.exists(csv_path):
        raise FileNotFoundError(f"DBトリアージCSVが見つかりません: {csv_path}")

    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    if not fieldnames or "db_id" not in fieldnames or "migration_mode" not in fieldnames:
        raise ValueError(f"DBトリアージCSVに必須列 (db_id, migration_mode) がありません: {csv_path}")

    if eff_mode == "consolidate" and "consolidate_target" not in fieldnames:
        fieldnames.append("consolidate_target")
    if max_db_create_cells is not None and "max_db_create_cells" not in fieldnames:
        fieldnames.append("max_db_create_cells")

    entry_by_id = {
        (normalize_notion_id(e.get("db_id") or "") or str(e.get("db_id") or "")): e
        for e in matched_entries
        if e.get("db_id")
    }
    norm_only_modes = {m.strip().lower() for m in (only_current_modes or set()) if str(m).strip()}

    changes: List[Dict[str, Any]] = []
    seen_csv_ids: Set[str] = set()
    skipped_current_mode = 0
    unchanged_count = 0

    for row in rows:
        nid = normalize_notion_id(row.get("db_id") or "") or (row.get("db_id") or "").strip()
        if not nid or nid not in entry_by_id:
            continue
        seen_csv_ids.add(nid)
        entry = entry_by_id[nid]
        old_mode = str(row.get("migration_mode") or "").strip().lower()
        if norm_only_modes and old_mode not in norm_only_modes:
            skipped_current_mode += 1
            continue

        same_mode = (old_mode == eff_mode)
        same_target = (eff_mode != "consolidate") or (
            (row.get("consolidate_target") or "").strip() == str(consolidate_target).strip()
        )
        same_cells = (max_db_create_cells is None) or (
            str(row.get("max_db_create_cells") or "").strip() == str(int(max_db_create_cells))
        )
        if same_mode and same_target and same_cells:
            unchanged_count += 1
            continue

        changes.append({
            "db_id": nid,
            "db_title": entry.get("db_title") or row.get("db_title") or "",
            "old_mode": old_mode or "(empty)",
            "new_mode": eff_mode,
            "ancestor_path": entry.get("ancestor_path") or "",
            "total_rows": entry.get("total_rows", 0),
            "col_count": entry.get("col_count", 0),
            "embedded_view_count": entry.get("embedded_view_count", 0),
            "has_column_ref": bool(entry.get("has_column_ref")),
        })

        if apply:
            row["migration_mode"] = eff_mode
            if eff_mode == "consolidate":
                row["consolidate_target"] = str(consolidate_target).strip()
            if max_db_create_cells is not None:
                row["max_db_create_cells"] = str(int(max_db_create_cells))

    missing_in_csv = [nid for nid in entry_by_id if nid not in seen_csv_ids]

    if apply and changes:
        parent_dir = os.path.dirname(os.path.abspath(csv_path))
        fd, tmp_path = tempfile.mkstemp(prefix=".triage_bulk_", suffix=".tmp", dir=parent_dir or ".")
        try:
            with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                for r in rows:
                    writer.writerow({k: r.get(k, "") for k in fieldnames})
            replace_file_with_retry(tmp_path, csv_path)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            raise

    return {
        "csv_path": csv_path,
        "target_mode": eff_mode,
        "matched_count": len(entry_by_id),
        "updated_count": len(changes),
        "unchanged_count": unchanged_count,
        "skipped_current_mode_count": skipped_current_mode,
        "missing_in_csv_count": len(missing_in_csv),
        "missing_in_csv_ids": missing_in_csv,
        "changes": changes,
        "dry_run": not apply,
    }
