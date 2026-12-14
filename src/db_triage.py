"""DB移行方式トリアージ（サイジング分析・CSVエクスポート・個別方式上書き読込）モジュール。"""

import csv
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from src.extractor import (
    analyze_database_child_page_stats,
    database_row_has_substantive_body,
    is_empty_database_row,
    is_individual_child_pages_database,
    normalize_db_title,
    normalize_notion_id,
)

VALID_DB_MODES = ("aggregated", "individual", "skip", "consolidate", "csv_only")

LARGE_DB_ROW_THRESHOLD = 300
LARGE_DB_BODY_BLOCKS_THRESHOLD = 1000
SMALL_DB_BODY_ROW_THRESHOLD = 30


def resolve_db_migration_mode(
    db_node: Any,
    individual_db_child_threshold: int = 0,
    mode_overrides: Optional[Dict[str, str]] = None,
) -> str:
    """DBノードに適用される移行方式 ('aggregated' / 'individual' / 'skip') を解決する。"""
    if mode_overrides:
        norm_id = normalize_notion_id(getattr(db_node, "id", "") or "")
        if norm_id in mode_overrides:
            return mode_overrides[norm_id]
        raw_id = getattr(db_node, "id", "") or ""
        if raw_id in mode_overrides:
            return mode_overrides[raw_id]
    if is_individual_child_pages_database(
        db_node,
        individual_db_child_threshold=individual_db_child_threshold,
    ):
        return "individual"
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


def _count_embedded_db_views(root_node: Any) -> Dict[str, int]:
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
            elif b_type == "link_to_page":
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
) -> List[Dict[str, Any]]:
    """ツリー内の全データベースを走査し、トリアージ分析行リストを返す。"""
    rows: List[Dict[str, Any]] = []
    if not root_node:
        return rows

    embedded_counts = _count_embedded_db_views(root_node)
    referenced_db_ids = _collect_column_referenced_db_ids(root_node)

    def _walk(node: Any):
        ntype = getattr(node, "node_type", "")
        title = getattr(node, "title", "") or "(無題)"
        if ntype == "database":
            stats = analyze_database_child_page_stats(node)
            children = getattr(node, "children", None) or []
            total_body_blocks = sum(
                len(getattr(c, "blocks", None) or [])
                for c in children
                if not is_empty_database_row(c) and database_row_has_substantive_body(c)
            )
            mode = resolve_db_migration_mode(
                node,
                individual_db_child_threshold=individual_db_child_threshold,
                mode_overrides=mode_overrides,
            )
            norm_id = normalize_notion_id(getattr(node, "id", "") or "") or (getattr(node, "id", "") or "")
            rows.append({
                "db_id": norm_id,
                "db_title": title,
                "total_rows": stats["total_rows"],
                "body_rows": stats["body_rows"],
                "body_ratio_pct": round(stats["body_ratio_pct"], 1),
                "total_body_blocks": total_body_blocks,
                "embedded_view_count": embedded_counts.get(norm_id, 0),
                "migration_mode": mode,
                "consolidate_target": "",
                "max_db_create_cells": "",
                "recommendation": _recommend_db_triage(
                    stats["total_rows"],
                    stats["body_rows"],
                    total_body_blocks,
                    has_column_ref=(norm_id in referenced_db_ids),
                ),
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


def export_db_triage_csv(rows: List[Dict[str, Any]], output_path: str) -> str:
    """トリアージ分析結果を UTF-8-BOM 付き CSV ファイルへ書き出す。"""
    parent_dir = os.path.dirname(os.path.abspath(output_path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    fieldnames = [
        "db_id",
        "db_title",
        "total_rows",
        "body_rows",
        "body_ratio_pct",
        "total_body_blocks",
        "embedded_view_count",
        "migration_mode",
        "consolidate_target",
        "max_db_create_cells",
        "recommendation",
    ]
    with open(output_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in fieldnames})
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
