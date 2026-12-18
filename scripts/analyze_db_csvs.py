#!/usr/bin/env python3
"""Notion Export ZIP / CSV ファイルの規模（行数・列数・総セル数・バイト数・列別サイズ）を分析し、
Confluence Databases 投入上限の閾値調整を支援するスクリプト。
"""

import argparse
import csv
import io
import os
import re
import sys
import zipfile
from typing import Any, Dict, Iterable, List, Optional, Tuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from src.html_extractor import expand_bundle_zips


def _increase_csv_field_limit() -> None:
    limit = sys.maxsize
    while True:
        try:
            csv.field_size_limit(limit)
            break
        except OverflowError:
            limit //= 10


def _format_bytes(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def analyze_csv_bytes(name: str, raw_bytes: bytes, source: str = "") -> Dict[str, Any]:
    """単一CSVのバイト列から行数・列数・総セル数・バイト数・最重カラムを集計する。"""
    byte_size = len(raw_bytes)
    text = raw_bytes.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    reader = csv.reader(io.StringIO(text, newline=""))
    rows_iter = iter(reader)
    header = next(rows_iter, None)
    if not header:
        return {
            "name": name,
            "source": source,
            "bytes": byte_size,
            "rows": 0,
            "cols": 0,
            "cells": 0,
            "non_empty_cells": 0,
            "max_cell_bytes": 0,
            "avg_row_bytes": 0.0,
            "top_cols": "",
        }

    cols = len(header)
    col_byte_totals = [0] * cols
    row_count = 0
    non_empty_cells = 0
    max_cell_bytes = 0

    for row in rows_iter:
        if not row or all(not (c or "").strip() for c in row):
            continue
        row_count += 1
        for idx in range(min(cols, len(row))):
            val = row[idx] or ""
            if val.strip():
                non_empty_cells += 1
            c_bytes = len(val.encode("utf-8"))
            col_byte_totals[idx] += c_bytes
            if c_bytes > max_cell_bytes:
                max_cell_bytes = c_bytes

    cells = row_count * cols
    avg_row_bytes = (byte_size / row_count) if row_count else 0.0

    col_ranked = sorted(
        ((header[i] or f"col_{i}", col_byte_totals[i]) for i in range(cols)),
        key=lambda x: x[1],
        reverse=True,
    )
    top_cols = ", ".join(f"{c_name}({_format_bytes(c_sz)})" for c_name, c_sz in col_ranked[:3] if c_sz > 0)

    return {
        "name": name,
        "source": source,
        "bytes": byte_size,
        "rows": row_count,
        "cols": cols,
        "cells": cells,
        "non_empty_cells": non_empty_cells,
        "max_cell_bytes": max_cell_bytes,
        "avg_row_bytes": avg_row_bytes,
        "top_cols": top_cols,
    }


def _is_db_csv(basename: str, full_path: str, html_bases: set[str]) -> bool:
    """Notion DB定義のCSVか、ページ添付のCSVかを判定する。"""
    if re.search(r"\s+[0-9a-fA-F]{32}(?:_all)?\.csv$", basename, re.IGNORECASE):
        return True
    clean_base = re.sub(r"(?:_all)?\.csv$", "", full_path.replace("\\", "/"), flags=re.IGNORECASE)
    return clean_base in html_bases


def _collect_from_zip(
    zip_path: str,
    include_all_csv: bool = False,
    include_attachments: bool = False,
) -> Tuple[List[Dict[str, Any]], int]:
    results: List[Dict[str, Any]] = []
    skipped_attachments = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        html_bases = {
            re.sub(r"\.html$", "", n.replace("\\", "/"), flags=re.IGNORECASE)
            for n in names
            if n.lower().endswith(".html") and not n.endswith("/")
        }
        csv_names = [n for n in names if n.lower().endswith(".csv") and not n.endswith("/")]
        normal_bases = {
            re.sub(r"\.csv$", "", n, flags=re.IGNORECASE)
            for n in csv_names
            if not n.lower().endswith("_all.csv")
        }
        for name in sorted(csv_names):
            if not include_all_csv and name.lower().endswith("_all.csv"):
                base_without_all = re.sub(r"_all\.csv$", "", name, flags=re.IGNORECASE)
                if base_without_all in normal_bases:
                    continue
            bname = os.path.basename(name)
            if not include_attachments and not _is_db_csv(bname, name, html_bases):
                skipped_attachments += 1
                continue
            raw = zf.read(name)
            results.append(analyze_csv_bytes(bname, raw, source=f"{os.path.basename(zip_path)}:{name}"))
    return results, skipped_attachments


def _collect_from_paths(
    paths: Iterable[str],
    include_all_csv: bool = False,
    include_attachments: bool = False,
) -> Tuple[List[Dict[str, Any]], int]:
    results: List[Dict[str, Any]] = []
    skipped_attachments = 0
    for p in paths:
        if os.path.isdir(p):
            for root, _, files in os.walk(p):
                html_bases = {
                    re.sub(r"\.html$", "", os.path.join(root, fn).replace("\\", "/"), flags=re.IGNORECASE)
                    for fn in files
                    if fn.lower().endswith(".html")
                }
                for fn in sorted(files):
                    full = os.path.join(root, fn)
                    if fn.lower().endswith(".zip"):
                        for sub_zp in expand_bundle_zips([full]):
                            z_res, z_skip = _collect_from_zip(
                                sub_zp,
                                include_all_csv=include_all_csv,
                                include_attachments=include_attachments,
                            )
                            results.extend(z_res)
                            skipped_attachments += z_skip
                    elif fn.lower().endswith(".csv"):
                        if not include_all_csv and fn.lower().endswith("_all.csv"):
                            normal_cand = os.path.join(root, re.sub(r"_all\.csv$", ".csv", fn, flags=re.IGNORECASE))
                            if os.path.exists(normal_cand):
                                continue
                        if not include_attachments and not _is_db_csv(fn, full, html_bases):
                            skipped_attachments += 1
                            continue
                        with open(full, "rb") as f:
                            results.append(analyze_csv_bytes(fn, f.read(), source=full))
        elif os.path.isfile(p):
            if p.lower().endswith(".zip"):
                for sub_zp in expand_bundle_zips([p]):
                    z_res, z_skip = _collect_from_zip(
                        sub_zp,
                        include_all_csv=include_all_csv,
                        include_attachments=include_attachments,
                    )
                    results.extend(z_res)
                    skipped_attachments += z_skip
            elif p.lower().endswith(".csv"):
                with open(p, "rb") as f:
                    results.append(analyze_csv_bytes(os.path.basename(p), f.read(), source=p))
    return results, skipped_attachments


def print_report(
    records: List[Dict[str, Any]],
    sort_by: str = "cells",
    top_n: int = 30,
    skipped_attachments: int = 0,
) -> None:
    if not records:
        print(f"対象の DB CSV ファイルが見つかりませんでした。(添付CSV除外: {skipped_attachments} 件)")
        return

    sort_key_map = {
        "cells": lambda r: (r["cells"], r["bytes"], r["rows"]),
        "bytes": lambda r: (r["bytes"], r["cells"], r["rows"]),
        "rows": lambda r: (r["rows"], r["cells"], r["bytes"]),
        "cols": lambda r: (r["cols"], r["cells"], r["bytes"]),
    }
    ordered = sorted(records, key=sort_key_map[sort_by], reverse=True)

    print(f"\n📊 DB CSV 分析サマリー (対象: {len(ordered)} ファイル / 添付CSV除外: {skipped_attachments} 件 / ソート: {sort_by})")
    print("=" * 110)
    print(f"{'No':>3} | {'rows':>6} | {'cols':>4} | {'cells':>8} | {'non_empty':>9} | {'size':>10} | {'max_cell':>8} | {'DB / CSV名'}")
    print("-" * 110)
    for i, r in enumerate(ordered[:top_n], 1):
        print(
            f"{i:>3} | {r['rows']:>6} | {r['cols']:>4} | {r['cells']:>8} | "
            f"{r['non_empty_cells']:>9} | {_format_bytes(r['bytes']):>10} | "
            f"{_format_bytes(r['max_cell_bytes']):>8} | {r['name']}"
        )
        if r["top_cols"]:
            print(f"    └ 上位カラム: {r['top_cols']}")

    print("\n📐 閾値シミュレーション（該当 DB 件数）")
    print("-" * 60)
    thresholds: List[Tuple[str, int]] = [
        ("行数 > 500 (現行上限)", sum(1 for r in ordered if r["rows"] > 500)),
        ("行数 > 300", sum(1 for r in ordered if r["rows"] > 300)),
        ("総セル数 (rows*cols) > 3,000", sum(1 for r in ordered if r["cells"] > 3000)),
        ("総セル数 (rows*cols) > 5,000", sum(1 for r in ordered if r["cells"] > 5000)),
        ("総セル数 (rows*cols) > 8,000", sum(1 for r in ordered if r["cells"] > 8000)),
        ("総セル数 (rows*cols) > 10,000", sum(1 for r in ordered if r["cells"] > 10000)),
        ("CSVサイズ > 100 KB", sum(1 for r in ordered if r["bytes"] > 100 * 1024)),
        ("CSVサイズ > 250 KB", sum(1 for r in ordered if r["bytes"] > 250 * 1024)),
        ("CSVサイズ > 500 KB", sum(1 for r in ordered if r["bytes"] > 500 * 1024)),
        ("CSVサイズ > 900 KB", sum(1 for r in ordered if r["bytes"] > 900 * 1024)),
    ]
    for label, cnt in thresholds:
        print(f"  - {label:<34}: {cnt:>4} 件")


def export_summary_csv(records: List[Dict[str, Any]], output_csv: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(output_csv)), exist_ok=True)
    fieldnames = [
        "name",
        "rows",
        "cols",
        "cells",
        "non_empty_cells",
        "bytes",
        "avg_row_bytes",
        "max_cell_bytes",
        "top_cols",
        "source",
    ]
    with open(output_csv, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in records:
            writer.writerow({k: r.get(k, "") for k in fieldnames})
    print(f"\n💾 分析結果をCSV出力しました: {output_csv}")


def main() -> int:
    _increase_csv_field_limit()
    parser = argparse.ArgumentParser(
        description="Notion Export ZIP / CSV の行数・列数・総セル数・サイズを分析するスクリプト"
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        help="分析対象の .zip ファイル、.csv ファイル、またはそれらを含むディレクトリ（複数指定可）",
    )
    parser.add_argument(
        "--sort-by",
        choices=["cells", "bytes", "rows", "cols"],
        default="cells",
        help="表示順のソートキー (デフォルト: cells)",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=30,
        help="コンソールに表示する上位件数 (デフォルト: 30)",
    )
    parser.add_argument(
        "--include-all-csv",
        action="store_true",
        help="*_all.csv も重複除外せず含める",
    )
    parser.add_argument(
        "--include-attachments",
        action="store_true",
        help="ページに添付されたCSVファイル（UUID無し・対応HTML無し）も除外せず含める",
    )
    parser.add_argument(
        "--output-csv",
        type=str,
        default="",
        help="全件の分析結果を出力する CSV ファイルパス",
    )
    args = parser.parse_args()

    records, skipped_attachments = _collect_from_paths(
        args.inputs,
        include_all_csv=args.include_all_csv,
        include_attachments=args.include_attachments,
    )
    print_report(records, sort_by=args.sort_by, top_n=args.top, skipped_attachments=skipped_attachments)
    if args.output_csv and records:
        export_summary_csv(records, args.output_csv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
