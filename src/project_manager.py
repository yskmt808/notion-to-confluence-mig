"""
移行プロジェクト管理モジュール。
projects/<project_id>/ 配下の設定(project.json)・パラメータシート(groups.csv)・
DBトリアージCSV・ZIPソース・テスト/本番レジストリ・実行履歴を統合管理し、
migrate.py へのCLIオプション自動展開とテスト実績フィードバックを行う。
"""

from __future__ import annotations

import csv
import datetime
import json
import logging
import os
import re
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from src.extractor import normalize_notion_id

logger = logging.getLogger(__name__)

PROJECT_SCHEMA_VERSION = 1

GROUPS_CSV_FIELDNAMES = [
    "group_id",
    "group_name",
    "planned_date",
    "pre_exported_at",
    "phase_status",
    "source_type",
    "pre_source_path",
    "final_source_path",
    "subtree_ids",
    "exclude_child_subtrees",
    "confluence_space_key",
    "confluence_parent_id",
    "test_confluence_space_key",
    "test_confluence_parent_id",
    "db_triage_csv",
    "enrich_via_api",
    "page_workers",
    "max_db_create_cells",
    "last_test_at",
    "last_test_elapsed_sec",
    "last_test_nodes",
    "last_test_errors",
    "last_test_warnings",
    "last_test_413_dbs",
    "estimated_mark_targets",
    "estimated_mark_sec",
    "notes",
]

_413_WARN_RE = re.compile(
    r"Database \[([^\]]+)\] exceeded 1MB \(HTTP 413 on /views\);.*recreated with (\d+)/(\d+) rows",
    re.IGNORECASE,
)


def _atomic_write_json(path: str, data: Any) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".proj_", suffix=".tmp", dir=parent or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise


def _parse_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    s = str(val or "").strip().lower()
    if s in ("true", "1", "yes", "y", "on"):
        return True
    if s in ("false", "0", "no", "n", "off"):
        return False
    return default


def resolve_project_dir(project_id: str, base_dir: str = "projects") -> str:
    """project_id または既存パスからプロジェクトディレクトリの絶対パスを返す。"""
    if os.path.isdir(project_id) and os.path.exists(os.path.join(project_id, "project.json")):
        return os.path.abspath(project_id)
    return os.path.abspath(os.path.join(base_dir, project_id))


def default_project_config(
    project_id: str,
    test_space_key: str = "",
    prod_space_key: str = "",
    test_parent_id: str = "",
    prod_parent_id: str = "",
) -> Dict[str, Any]:
    return {
        "version": PROJECT_SCHEMA_VERSION,
        "project_id": project_id,
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "environments": {
            "test": {
                "confluence_space_key": test_space_key,
                "confluence_parent_id": test_parent_id,
                "title_prefix": "[TEST] ",
            },
            "prod": {
                "confluence_space_key": prod_space_key,
                "confluence_parent_id": prod_parent_id,
                "title_prefix": "",
            },
        },
        "defaults": {
            "page_workers": 6,
            "max_db_create_cells": 7500,
            "aggregate_row_subpages": True,
            "row_subpage_max_blocks": 50,
            "enrich_via_api": True,
        },
        "notion_mark": {
            "enabled_on_final": True,
            "callout_template": "このページは Confluence へ移行済みです: {confluence_url}",
            "rate_limit_delay": 0.35,
        },
    }


def init_project(
    project_id: str,
    base_dir: str = "projects",
    test_space_key: str = "",
    prod_space_key: str = "",
    test_parent_id: str = "",
    prod_parent_id: str = "",
) -> str:
    """移行プロジェクトディレクトリと雛形ファイル一式を生成する。"""
    proj_dir = resolve_project_dir(project_id, base_dir=base_dir)
    for rel in (
        "sources/pre",
        "sources/final",
        "triage",
        "test/checkpoints",
        "test/runs",
        "prod/checkpoints",
        "prod/snapshots",
        "prod/runs",
    ):
        os.makedirs(os.path.join(proj_dir, rel), exist_ok=True)

    cfg_path = os.path.join(proj_dir, "project.json")
    if not os.path.exists(cfg_path):
        _atomic_write_json(
            cfg_path,
            default_project_config(
                project_id=project_id,
                test_space_key=test_space_key,
                prod_space_key=prod_space_key,
                test_parent_id=test_parent_id,
                prod_parent_id=prod_parent_id,
            ),
        )

    groups_path = os.path.join(proj_dir, "groups.csv")
    if not os.path.exists(groups_path):
        save_groups(proj_dir, [])

    return proj_dir


def load_project_config(project_dir: str) -> Dict[str, Any]:
    cfg_path = os.path.join(project_dir, "project.json")
    if not os.path.exists(cfg_path):
        raise FileNotFoundError(f"プロジェクト設定が見つかりません: {cfg_path}")
    with open(cfg_path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_project_config(project_dir: str, config: Dict[str, Any]) -> None:
    _atomic_write_json(os.path.join(project_dir, "project.json"), config)


def load_groups(project_dir: str) -> List[Dict[str, str]]:
    groups_path = os.path.join(project_dir, "groups.csv")
    if not os.path.exists(groups_path):
        return []
    rows: List[Dict[str, str]] = []
    with open(groups_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            gid = (row.get("group_id") or "").strip()
            if not gid:
                continue
            normalized = {k: (row.get(k) or "").strip() for k in GROUPS_CSV_FIELDNAMES}
            rows.append(normalized)
    return rows


def save_groups(project_dir: str, rows: List[Dict[str, Any]]) -> str:
    groups_path = os.path.join(project_dir, "groups.csv")
    os.makedirs(project_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".groups_", suffix=".tmp", dir=project_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=GROUPS_CSV_FIELDNAMES)
            writer.writeheader()
            for r in rows:
                writer.writerow({k: r.get(k, "") for k in GROUPS_CSV_FIELDNAMES})
        os.replace(tmp_path, groups_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise
    return groups_path


def get_group(project_dir: str, group_id: str) -> Dict[str, str]:
    for r in load_groups(project_dir):
        if r["group_id"] == group_id:
            return r
    raise KeyError(f"グループ '{group_id}' が groups.csv に見つかりません ({project_dir})")


def add_group(
    project_dir: str,
    group_id: str,
    group_name: str = "",
    planned_date: str = "",
    pre_exported_at: str = "",
    source_type: str = "zip_dir",
    pre_source_path: str = "",
    final_source_path: str = "",
    subtree_ids: str = "",
    exclude_child_subtrees: bool = False,
    confluence_space_key: str = "",
    confluence_parent_id: str = "",
    test_confluence_space_key: str = "",
    test_confluence_parent_id: str = "",
    enrich_via_api: Optional[bool] = None,
    page_workers: Optional[int] = None,
    max_db_create_cells: Optional[int] = None,
    notes: str = "",
) -> Dict[str, str]:
    """groups.csv に新しいエクスポートグループを追加し、sources/pre|final/<group_id> フォルダを作成する。"""
    rows = load_groups(project_dir)
    if any(r["group_id"] == group_id for r in rows):
        raise ValueError(f"グループ '{group_id}' は既に登録されています。")

    pre_rel = pre_source_path or f"sources/pre/{group_id}"
    final_rel = final_source_path or f"sources/final/{group_id}"
    triage_rel = f"triage/{group_id}_db_triage.csv"

    if source_type == "zip_dir":
        os.makedirs(os.path.join(project_dir, pre_rel), exist_ok=True)
        os.makedirs(os.path.join(project_dir, final_rel), exist_ok=True)

    new_row: Dict[str, str] = {k: "" for k in GROUPS_CSV_FIELDNAMES}
    new_row.update({
        "group_id": group_id,
        "group_name": group_name or group_id,
        "planned_date": planned_date,
        "pre_exported_at": pre_exported_at,
        "phase_status": "planned",
        "source_type": source_type,
        "pre_source_path": pre_rel,
        "final_source_path": final_rel,
        "subtree_ids": subtree_ids,
        "exclude_child_subtrees": "true" if exclude_child_subtrees else "false",
        "confluence_space_key": confluence_space_key,
        "confluence_parent_id": confluence_parent_id,
        "test_confluence_space_key": test_confluence_space_key,
        "test_confluence_parent_id": test_confluence_parent_id,
        "db_triage_csv": triage_rel,
        "enrich_via_api": "" if enrich_via_api is None else ("true" if enrich_via_api else "false"),
        "page_workers": "" if page_workers is None else str(page_workers),
        "max_db_create_cells": "" if max_db_create_cells is None else str(max_db_create_cells),
        "notes": notes,
    })
    rows.append(new_row)
    save_groups(project_dir, rows)
    return new_row


def update_group_fields(project_dir: str, group_id: str, updates: Dict[str, Any]) -> Dict[str, str]:
    rows = load_groups(project_dir)
    target: Optional[Dict[str, str]] = None
    for r in rows:
        if r["group_id"] == group_id:
            for k, v in updates.items():
                if k in GROUPS_CSV_FIELDNAMES:
                    r[k] = "" if v is None else str(v)
            target = r
            break
    if target is None:
        raise KeyError(f"グループ '{group_id}' が見つかりません。")
    save_groups(project_dir, rows)
    return target


def resolve_group_source(
    project_dir: str,
    group_row: Dict[str, str],
    phase: str = "pre",
) -> Tuple[str, str]:
    """グループのソースパスを解決し、('--zip' または '--zip-dir', 絶対パス) を返す。"""
    raw_path = (
        group_row.get("final_source_path")
        if phase == "final"
        else group_row.get("pre_source_path")
    ) or (f"sources/{'final' if phase == 'final' else 'pre'}/{group_row['group_id']}")
    abs_path = raw_path if os.path.isabs(raw_path) else os.path.abspath(os.path.join(project_dir, raw_path))
    stype = (group_row.get("source_type") or "").strip().lower()
    if stype == "zip" or (not stype and abs_path.lower().endswith(".zip")):
        return "--zip", abs_path
    return "--zip-dir", abs_path


def get_env_paths(project_dir: str, env: str, group_id: str) -> Dict[str, str]:
    """指定環境(test/prod)・グループのレジストリ・チェックポイント・スナップショット・台帳パスを返す。"""
    if env not in ("test", "prod"):
        raise ValueError(f"env は 'test' または 'prod' を指定してください: {env}")
    env_dir = os.path.join(project_dir, env)
    return {
        "env_dir": env_dir,
        "registry": os.path.join(env_dir, "registry.json"),
        "checkpoint": os.path.join(env_dir, "checkpoints", f"{group_id}_checkpoint.json"),
        "snapshot": os.path.join(env_dir, "snapshots", f"{group_id}_pre_snapshot.json"),
        "notion_marked": os.path.join(env_dir, "notion_marked.json"),
        "runs_dir": os.path.join(env_dir, "runs"),
    }


def build_migrate_cli_args(
    project_dir: str,
    group_id: str,
    env: str = "test",
    phase: str = "pre",
    dry_run: bool = False,
    triage_only: bool = False,
    extra_args: Optional[List[str]] = None,
    override_subtree_ids: Optional[List[str]] = None,
    override_exclude_child_subtrees: Optional[bool] = None,
    override_parent_id: Optional[str] = None,
    override_checkpoint_path: Optional[str] = None,
) -> List[str]:
    """
    project.json + groups.csv + グループ別 db_triage.csv から migrate.py 用のCLI引数リストを自動構築する。
    ユーザーはプロジェクトIDとグループIDのみ指定すればよく、長いオプション指定を省略できる。
    """
    cfg = load_project_config(project_dir)
    group = get_group(project_dir, group_id)
    env_cfg = (cfg.get("environments") or {}).get(env) or {}
    defaults = cfg.get("defaults") or {}
    paths = get_env_paths(project_dir, env, group_id)

    src_flag, src_path = resolve_group_source(project_dir, group, phase=phase)
    args: List[str] = [src_flag, src_path]

    if env == "test":
        space_key = (group.get("test_confluence_space_key") or env_cfg.get("confluence_space_key") or "").strip()
        parent_id = (group.get("test_confluence_parent_id") or env_cfg.get("confluence_parent_id") or "").strip()
    else:
        space_key = (group.get("confluence_space_key") or env_cfg.get("confluence_space_key") or "").strip()
        parent_id = (group.get("confluence_parent_id") or env_cfg.get("confluence_parent_id") or "").strip()

    if space_key:
        args.extend(["--confluence-space", space_key])

    if override_parent_id is not None:
        parent_id = str(override_parent_id).strip()
    if parent_id:
        args.extend(["--confluence-parent-id", parent_id])

    title_prefix = str(env_cfg.get("title_prefix") or "")
    if title_prefix:
        args.extend(["--title-prefix", title_prefix])

    args.extend(["--registry", paths["registry"]])
    cp_path = str(override_checkpoint_path).strip() if override_checkpoint_path else paths["checkpoint"]
    args.extend(["--checkpoint", cp_path])

    if override_subtree_ids is not None:
        for sid in override_subtree_ids:
            if str(sid).strip():
                args.extend(["--subtree-id", str(sid).strip()])
    else:
        subtree_raw = (group.get("subtree_ids") or "").strip()
        if subtree_raw:
            for sid in [s.strip() for s in subtree_raw.split(",") if s.strip()]:
                args.extend(["--subtree-id", sid])

    use_exclude_child = (
        bool(override_exclude_child_subtrees)
        if override_exclude_child_subtrees is not None
        else _parse_bool(group.get("exclude_child_subtrees"), False)
    )
    if use_exclude_child:
        args.append("--exclude-child-subtrees")

    triage_rel = (group.get("db_triage_csv") or f"triage/{group_id}_db_triage.csv").strip()
    triage_abs = triage_rel if os.path.isabs(triage_rel) else os.path.abspath(os.path.join(project_dir, triage_rel))
    if triage_only:
        args.extend(["--dry-run", "--db-triage", triage_abs])
    else:
        if os.path.exists(triage_abs):
            args.extend(["--import-db-triage", triage_abs])
        if dry_run:
            args.append("--dry-run")

    enrich_val = group.get("enrich_via_api")
    use_enrich = _parse_bool(enrich_val, _parse_bool(defaults.get("enrich_via_api"), True))
    if use_enrich:
        args.append("--enrich-via-api")

    workers_str = (group.get("page_workers") or "").strip()
    workers = int(workers_str) if workers_str.isdigit() else int(defaults.get("page_workers") or 6)
    args.extend(["--page-workers", str(workers)])

    cells_str = (group.get("max_db_create_cells") or "").strip()
    cells = int(cells_str) if cells_str.isdigit() else int(defaults.get("max_db_create_cells") or 7500)
    args.extend(["--max-db-create-cells", str(cells)])

    if _parse_bool(defaults.get("aggregate_row_subpages"), True):
        args.append("--aggregate-row-subpages")
        max_blk = int(defaults.get("row_subpage_max_blocks") or 50)
        args.extend(["--row-subpage-max-blocks", str(max_blk)])

    if not triage_only and _parse_bool(defaults.get("repair_inpage_links"), True):
        args.append("--repair-inpage-links")

    if extra_args:
        args.extend(extra_args)

    return args


def save_run_manifest(
    project_dir: str,
    env: str,
    group_id: str,
    phase: str,
    created_nodes: List[Dict[str, Any]],
    elapsed_sec: float = 0.0,
    errors_count: int = 0,
    warnings_count: int = 0,
    warnings_list: Optional[List[str]] = None,
    delta_summary: Optional[Dict[str, Any]] = None,
) -> str:
    """実行履歴およびロールバック用マニフェストを runs/<ts>_<group_id>/run_manifest.json へ保存する。"""
    paths = get_env_paths(project_dir, env, group_id)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = os.path.join(paths["runs_dir"], f"{ts}_{group_id}_{phase}")
    os.makedirs(run_dir, exist_ok=True)
    manifest_path = os.path.join(run_dir, "run_manifest.json")
    manifest = {
        "group_id": group_id,
        "env": env,
        "phase": phase,
        "executed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "elapsed_sec": round(float(elapsed_sec), 2),
        "nodes_count": len(created_nodes),
        "errors_count": int(errors_count),
        "warnings_count": int(warnings_count),
        "warnings": list(warnings_list or []),
        "delta_summary": delta_summary,
        "created_nodes": created_nodes,
    }
    _atomic_write_json(manifest_path, manifest)
    return manifest_path


def list_group_manifests(
    project_dir: str,
    env: str,
    group_id: str,
    phase: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """指定環境・グループの実行マニフェストを時系列順で返す。"""
    paths = get_env_paths(project_dir, env, group_id)
    runs_dir = paths["runs_dir"]
    if not os.path.isdir(runs_dir):
        return []
    manifests: List[Dict[str, Any]] = []
    for name in sorted(os.listdir(runs_dir)):
        mpath = os.path.join(runs_dir, name, "run_manifest.json")
        if not os.path.isfile(mpath):
            continue
        try:
            with open(mpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("group_id") != group_id:
                continue
            if phase and phase != "all" and data.get("phase") != phase:
                continue
            data["_manifest_path"] = mpath
            manifests.append(data)
        except Exception:
            continue
    return manifests


def record_test_run_feedback(
    project_dir: str,
    group_id: str,
    elapsed_sec: float,
    nodes_count: int,
    errors_count: int,
    warnings_list: List[str],
    apply_triage_suggestions: bool = False,
) -> Dict[str, Any]:
    """
    テスト移行の実行結果（所要時間・ノード数・エラー/警告件数・HTTP 413縮小DB情報）を
    groups.csv に自動反映し、必要に応じて db_triage.csv へ max_db_create_cells 推奨値を書き戻す。
    """
    detected_413: List[Tuple[str, int, int]] = []
    for w in (warnings_list or []):
        m = _413_WARN_RE.search(str(w))
        if m:
            detected_413.append((m.group(1), int(m.group(2)), int(m.group(3))))

    desc_413 = "; ".join(f"{name}({created}/{total}rows)" for name, created, total in detected_413)
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    new_status = "ready" if errors_count == 0 else "testing"
    updated_group = update_group_fields(
        project_dir,
        group_id,
        {
            "phase_status": new_status,
            "last_test_at": now_str,
            "last_test_elapsed_sec": f"{elapsed_sec:.1f}",
            "last_test_nodes": str(nodes_count),
            "last_test_errors": str(errors_count),
            "last_test_warnings": str(len(warnings_list or [])),
            "last_test_413_dbs": desc_413,
        },
    )

    triage_updated = 0
    if apply_triage_suggestions and detected_413:
        triage_rel = updated_group.get("db_triage_csv") or f"triage/{group_id}_db_triage.csv"
        triage_abs = triage_rel if os.path.isabs(triage_rel) else os.path.join(project_dir, triage_rel)
        if os.path.exists(triage_abs):
            triage_updated = _apply_413_suggestions_to_triage_csv(triage_abs, detected_413)

    return {
        "group": updated_group,
        "detected_413": detected_413,
        "triage_updated": triage_updated,
    }


def _apply_413_suggestions_to_triage_csv(
    triage_csv_path: str,
    detected_413: List[Tuple[str, int, int]],
) -> int:
    """413縮小検知したDBの推奨注記・セル上限目安を db_triage.csv に反映する。"""
    with open(triage_csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)
    if not fieldnames:
        return 0
    if "max_db_create_cells" not in fieldnames:
        fieldnames.append("max_db_create_cells")

    by_title = {re.sub(r" \(DB\)$", "", name).strip(): (created, total) for name, created, total in detected_413}
    updated = 0
    for r in rows:
        t = (r.get("db_title") or "").strip()
        if t in by_title:
            created_rows, total_rows = by_title[t]
            rec = (r.get("recommendation") or "").strip()
            note = f"413縮小実績({created_rows}/{total_rows}行): csv_onlyまたはmax_db_create_cells調整推奨"
            if note not in rec:
                r["recommendation"] = f"{rec} / {note}" if rec else note
            updated += 1

    if updated:
        parent = os.path.dirname(os.path.abspath(triage_csv_path))
        fd, tmp_path = tempfile.mkstemp(prefix=".triage_", suffix=".tmp", dir=parent or ".")
        try:
            with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                for r in rows:
                    writer.writerow({k: r.get(k, "") for k in fieldnames})
            os.replace(tmp_path, triage_csv_path)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            raise
    return updated


def format_project_status_table(project_dir: str) -> str:
    """プロジェクト全グループのステータス・予定日・テスト結果一覧を整形文字列で返す。"""
    cfg = load_project_config(project_dir)
    rows = load_groups(project_dir)
    lines = [
        f"📁 移行プロジェクト: {cfg.get('project_id')} ({project_dir})",
        f"   テスト先スペース: {(cfg.get('environments', {}).get('test', {}) or {}).get('confluence_space_key') or '(未設定)'} | "
        f"本番先スペース: {(cfg.get('environments', {}).get('prod', {}) or {}).get('confluence_space_key') or '(未設定)'}",
        "",
        "| group_id | グループ名 | 予定日 | 本番先 (Space/Parent) | テスト先 (Space/Parent) | 状態 | マーク予定 | 最終テスト | 所要時間(s) | ノード | エラー | 警告 | 413縮小DB |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | :--- |",
    ]
    if not rows:
        lines.append("| (未登録) | - | - | - | - | - | - | - | - | - | - | - | - |")
    else:
        test_env = (cfg.get("environments") or {}).get("test") or {}
        prod_env = (cfg.get("environments") or {}).get("prod") or {}
        for r in rows:
            prod_sp = r.get("confluence_space_key") or prod_env.get("confluence_space_key") or "-"
            prod_pid = r.get("confluence_parent_id") or prod_env.get("confluence_parent_id") or "-"
            test_sp = r.get("test_confluence_space_key") or test_env.get("confluence_space_key") or "-"
            test_pid = r.get("test_confluence_parent_id") or test_env.get("confluence_parent_id") or "-"
            est_cnt = r.get("estimated_mark_targets") or ""
            est_sec = r.get("estimated_mark_sec") or ""
            est_disp = f"{est_cnt}件(約{est_sec}s)" if est_cnt else "-"
            lines.append(
                f"| {r['group_id']} | {r['group_name']} | {r['planned_date'] or '-'} | "
                f"{prod_sp}/{prod_pid} | {test_sp}/{test_pid} | {r['phase_status'] or '-'} | {est_disp} | "
                f"{r['last_test_at'] or '-'} | {r['last_test_elapsed_sec'] or '-'} | {r['last_test_nodes'] or '-'} | "
                f"{r['last_test_errors'] or '-'} | {r['last_test_warnings'] or '-'} | {r['last_test_413_dbs'] or '-'} |"
            )
    return "\n".join(lines)
