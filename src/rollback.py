"""
サブツリー（またはサブページ）の移行を取り消し、Confluence 上の作成済みページ/DBを削除して
残存ページ上のリンク・DBビューを未展開ブロック（unresolved_references）へ戻すロールバックモジュール。
削除APIには必ず nonscope トークン (CONFLUENCE_USERNAME / CONFLUENCE_API_TOKEN) を使用する。
"""

from __future__ import annotations

import datetime
import hashlib
import html
import json
import logging
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Set, Tuple

from src.converter import NotionToConfluenceConverter
from src.registry import (
    RegistryLock,
    load_registry_file,
    normalize_notion_id,
    save_registry_file,
)

logger = logging.getLogger(__name__)


def _collect_rollback_targets(
    target_node: Any,
    registry_nodes: Dict[str, Dict[str, Any]],
) -> Tuple[Set[str], List[Dict[str, Any]]]:
    """対象サブツリー配下の全 Notion ID と、削除対象 Confluence リソース一覧（末端ノード優先のボトムアップ順）を返す。"""
    ordered_nodes: List[Tuple[Any, int]] = []

    def _postorder(n: Any, depth: int) -> None:
        for ch in (getattr(n, "children", None) or []):
            _postorder(ch, depth + 1)
        ordered_nodes.append((n, depth))

    _postorder(target_node, 0)

    rollback_nids: Set[str] = set()
    for n, _depth in ordered_nodes:
        raw_id = str(getattr(n, "id", "") or "")
        norm_id = normalize_notion_id(raw_id)
        if norm_id:
            rollback_nids.add(norm_id)
        if raw_id:
            rollback_nids.add(raw_id)

    # 合成ノード (__details, __details__k, __subpages) も対象に含める
    for key in list(registry_nodes.keys()):
        base = key.split("__", 1)[0]
        if normalize_notion_id(base) in rollback_nids or base in rollback_nids:
            rollback_nids.add(key)

    seen_conf: Set[Tuple[str, str]] = set()
    delete_targets: List[Dict[str, Any]] = []

    def _maybe_add(key: str, depth: int, sub_rank: int) -> None:
        info = registry_nodes.get(key) or registry_nodes.get(normalize_notion_id(key))
        if not isinstance(info, dict):
            return
        cid = str(info.get("confluence_id") or "").strip()
        if not cid:
            return
        ntype = str(info.get("node_type") or "page")
        url_str = str(info.get("url") or "")
        is_db = ntype == "database" and not ("/pages/" in url_str and "/database/" not in url_str)
        dedup_key = ("database" if is_db else "page", cid)
        if dedup_key in seen_conf:
            return
        seen_conf.add(dedup_key)
        delete_targets.append({
            "notion_id": key,
            "confluence_id": cid,
            "node_type": ntype,
            "is_database": is_db,
            "title": info.get("title") or info.get("raw_title") or key,
            "url": info.get("url") or "",
            "_depth": depth,
            "_sub_rank": sub_rank,
        })

    # 末端優先順: 深い階層から、同一階層内では __subpages(0) -> 本体(1) -> __details(2) -> database(3)
    for n, depth in ordered_nodes:
        nid = str(getattr(n, "id", "") or "")
        norm = normalize_notion_id(nid)
        is_db_node = getattr(n, "node_type", "") == "database"
        for cand in (f"{nid}__subpages", f"{norm}__subpages"):
            _maybe_add(cand, depth, 0)
        for cand in (nid, norm):
            _maybe_add(cand, depth, 3 if is_db_node else 1)
        for key in list(registry_nodes.keys()):
            if key.startswith(f"{nid}__details") or key.startswith(f"{norm}__details"):
                _maybe_add(key, depth, 2)

    delete_targets.sort(key=lambda t: (-t["_depth"], t["_sub_rank"]))
    return rollback_nids, delete_targets


_HTML_ENTITY_RE = re.compile(
    r"&(nbsp|copy|reg|trade|mdash|ndash|hellip|lsquo|rsquo|ldquo|rdquo|times|divide|plusmn|rarr|larr|uarr|darr);"
)
_MACRO_TAG_RE = re.compile(r"<(/?)ac:structured-macro\b([^>]*)>")
_MACRO_NAME_ATTR_RE = re.compile(r'\bac:name="([^"]*)"')
_INLINE_CONTAINER_TAG_RE = re.compile(r"<(/?)(p|h[1-6]|a|span|strong|em|code)\b([^>]*)>")


def _check_storage_xml(body_html: str) -> Optional[str]:
    """Confluence Storage XML の整形式を検査し、不正な場合のみ1行の診断文字列を返す。"""
    if not body_html:
        return None
    safe_body = _HTML_ENTITY_RE.sub(" ", body_html)
    wrapped = f'<xml xmlns:ac="urn:ac" xmlns:ri="urn:ri">{safe_body}</xml>'
    try:
        ET.fromstring(wrapped)
        return None
    except ET.ParseError as exc:
        line, col = exc.position
        lines = wrapped.splitlines()
        snippet = ""
        if 1 <= line <= len(lines):
            ln = lines[line - 1]
            s0 = max(0, col - 80)
            snippet = ln[s0:col + 80]
        return f"{exc} | snippet={snippet!r}"


def _iter_balanced_macro_spans(body_html: str, macro_name: str):
    """ネストや </ac:layout> を絶対に跨がずに、指定 ac:name の <ac:structured-macro> 単体の (start, end) を順に返す。"""
    pos = 0
    while True:
        m = _MACRO_TAG_RE.search(body_html, pos)
        if not m:
            break
        is_close = bool(m.group(1))
        attrs = m.group(2) or ""
        if is_close:
            pos = m.end()
            continue
        nm = _MACRO_NAME_ATTR_RE.search(attrs)
        if not nm or nm.group(1) != macro_name:
            pos = m.end()
            continue
        start = m.start()
        if attrs.rstrip().endswith("/"):
            yield start, m.end()
            pos = m.end()
            continue
        depth = 1
        scan = m.end()
        end = -1
        while depth > 0:
            inner_m = _MACRO_TAG_RE.search(body_html, scan)
            if not inner_m:
                break
            if inner_m.group(1):
                depth -= 1
                if depth == 0:
                    end = inner_m.end()
                    break
            elif not (inner_m.group(2) or "").rstrip().endswith("/"):
                depth += 1
            scan = inner_m.end()
        if end != -1:
            yield start, end
            pos = end
        else:
            # 未閉じマクロは安全のためスキップ
            pos = m.end()


def _is_inside_inline_container(body_html: str, pos: int) -> bool:
    """pos が <p> / <h1>..<h6> / <span> / <a> 等のインライン専用要素の内部にあるかを判定する。"""
    # 直前の </ac:layout-cell> / </ac:rich-text-body> / </td> 以降〜最大8KBだけ走査する
    window_start = max(0, pos - 8192)
    tail = body_html[window_start:pos]
    for boundary in ("</ac:rich-text-body>", "<ac:rich-text-body>", "</ac:layout-cell>", "<ac:layout-cell>", "</td>", "<td>"):
        idx = tail.rfind(boundary)
        if idx != -1:
            tail = tail[idx + len(boundary):]
    depth: Dict[str, int] = {}
    for m in _INLINE_CONTAINER_TAG_RE.finditer(tail):
        is_close = bool(m.group(1))
        tag = m.group(2)
        attrs = m.group(3) or ""
        if not is_close and attrs.rstrip().endswith("/"):
            continue
        if is_close:
            depth[tag] = max(0, depth.get(tag, 0) - 1)
        else:
            depth[tag] = depth.get(tag, 0) + 1
    return any(v > 0 for v in depth.values())


def _render_unresolved_placeholder(ref: Dict[str, Any], inline: bool = False) -> str:
    """復元用の未展開ブロック／インラインプレースホルダー（アンカー境界マーカー付き）を生成する。"""
    marker_id = str(ref.get("marker_id") or ref.get("id") or "").strip()
    if not marker_id:
        seed = f"{ref.get('source_confluence_id', '')}|{ref.get('ref_type', '')}|{ref.get('target_notion_id', '')}"
        marker_id = "u-" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
        ref["id"] = marker_id
        ref["marker_id"] = marker_id

    ref_type = ref.get("ref_type") or "page_link"
    label = ref.get("target_raw_title") or ref.get("link_label") or ref.get("target_notion_id") or "外部参照"
    conv = NotionToConfluenceConverter()

    if not inline and ref_type in ("db_view", "link_to_page_db"):
        inner = conv._render_warning_note_macro(
            f"未展開の外部データベース: {label}",
            "<p>移行対象外（エクスポートZIP未収録）の外部データベースのため展開できませんでした。</p>",
        )
    elif not inline and ref_type == "link_to_page":
        inner = conv._render_warning_note_macro(
            f"移行対象外の外部ページ: {label}",
            "<p>参照先ページがエクスポートZIPに含まれていないためリンクを解決できませんでした。</p>",
        )
    else:
        tid = normalize_notion_id(ref.get("target_notion_id"))
        escaped_lbl = html.escape(str(label))
        if ref_type in ("db_view", "link_to_page_db"):
            if tid and len(tid) == 32:
                inner = f'<a href="https://www.notion.so/{tid}">{escaped_lbl}</a>（⚠️ 未展開の外部データベース）'
            else:
                inner = f'<span>{escaped_lbl}（⚠️ 未展開の外部データベース）</span>'
        elif tid and len(tid) == 32:
            inner = f'<a href="https://www.notion.so/{tid}">{escaped_lbl}</a>（⚠️ 移行対象外ページ）'
        else:
            inner = f'<span>{escaped_lbl}（⚠️ 移行対象外ページ）</span>'

    return (
        f'<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-start:{marker_id}</ac:parameter></ac:structured-macro>'
        f"{inner}"
        f'<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">unresolved-end:{marker_id}</ac:parameter></ac:structured-macro>'
    )


def _replace_resolved_in_storage(
    body_html: str,
    ref: Dict[str, Any],
    deleted_titles: Set[str],
    deleted_urls: Set[str],
) -> Tuple[str, bool]:
    """解決済みの DB ビュー埋め込みや <ac:link> を XML 構造を壊さず未展開プレースホルダーへ戻す。"""
    block_placeholder = _render_unresolved_placeholder(ref, inline=False)
    inline_placeholder = _render_unresolved_placeholder(ref, inline=True)
    ref_type = ref.get("ref_type") or ""
    res_url = str(ref.get("resolved_url") or "").strip()
    ordered_urls: List[str] = []
    seen_u: Set[str] = set()
    for raw_u in [res_url, *sorted(deleted_urls)]:
        u = str(raw_u or "").strip()
        base_u = u.split("?")[0].split("#")[0].rstrip("/")
        if base_u and base_u not in seen_u:
            seen_u.add(base_u)
            ordered_urls.append(base_u)

    ordered_titles: List[str] = []
    seen_t: Set[str] = set()
    for raw_t in [ref.get("target_raw_title"), ref.get("link_label"), *sorted(deleted_titles)]:
        t = str(raw_t or "")
        if t.strip() and t not in seen_t:
            seen_t.add(t)
            ordered_titles.append(t)

    updated = body_html
    changed = False

    if ref_type in ("db_view", "link_to_page_db"):
        for base_u in ordered_urls:
            url_param_pat = re.compile(
                rf'<ac:parameter\b[^>]*>\s*{re.escape(base_u)}/?(?:[?#][^<]*)?\s*</ac:parameter>'
            )
            # 1) native-embed:database マクロ（単一マクロ境界内でのみ一致判定し、</ac:layout> 等を跨がない）
            matched_span: Optional[Tuple[int, int]] = None
            for start, end in _iter_balanced_macro_spans(updated, "native-embed:database"):
                if url_param_pat.search(updated[start:end]):
                    matched_span = (start, end)
                    break
            if matched_span is not None:
                s, e = matched_span
                rep = inline_placeholder if _is_inside_inline_container(updated, s) else block_placeholder
                updated = updated[:s] + rep + updated[e:]
                changed = True
                break

            url_href_pat = rf'{re.escape(base_u)}/?(?:[?#][^"]*)?'
            # 2a) 単独段落 <p><a href="...database/...">...</a></p>（<p> と </p> を必ずペアで置換）
            link_p_pat = re.compile(
                rf'<p(?:\s[^>]*)?>\s*<a\b[^>]*href="{url_href_pat}"[^>]*>(?:(?!<a\b).)*?</a>\s*</p>',
                re.DOTALL,
            )
            m_lp = link_p_pat.search(updated)
            if m_lp:
                rep = inline_placeholder if _is_inside_inline_container(updated, m_lp.start()) else block_placeholder
                updated = updated[:m_lp.start()] + rep + updated[m_lp.end():]
                changed = True
                break

            # 2b) インライン <a href="...database/...">...</a>（前後の <p> / </p> は絶対に削らない）
            link_pat = re.compile(
                rf'<a\b[^>]*href="{url_href_pat}"[^>]*>(?:(?!<a\b).)*?</a>',
                re.DOTALL,
            )
            m_l = link_pat.search(updated)
            if m_l:
                rep = inline_placeholder if _is_inside_inline_container(updated, m_l.start()) else block_placeholder
                updated = updated[:m_l.start()] + rep + updated[m_l.end():]
                changed = True
                break
    else:
        for t in ordered_titles:
            esc_t = re.escape(html.escape(t))
            raw_t = re.escape(t)
            for t_pat in (esc_t, raw_t):
                link_core = (
                    rf'<ac:link\b[^>]*>\s*<ri:page\b[^>]*ri:content-title="{t_pat}"[^>]*/>\s*'
                    rf'(?:<ac:link-body>(?:(?!</ac:link>).)*?</ac:link-body>\s*)?</ac:link>'
                )
                # 1) 単独段落 <p><ac:link>...</ac:link></p>（<p> と </p> を必ずペアで置換）
                ac_p_pat = re.compile(rf'<p(?:\s[^>]*)?>\s*{link_core}\s*</p>', re.DOTALL)
                m_ap = ac_p_pat.search(updated)
                if m_ap:
                    rep = inline_placeholder if _is_inside_inline_container(updated, m_ap.start()) else block_placeholder
                    updated = updated[:m_ap.start()] + rep + updated[m_ap.end():]
                    changed = True
                    break

                # 2) インライン <ac:link>...</ac:link>（前後の <p> / </p> は絶対に削らない）
                ac_pat = re.compile(link_core, re.DOTALL)
                m_a = ac_pat.search(updated)
                if m_a:
                    rep = inline_placeholder if _is_inside_inline_container(updated, m_a.start()) else block_placeholder
                    updated = updated[:m_a.start()] + rep + updated[m_a.end():]
                    changed = True
                    break
            if changed:
                break

    return updated, changed


def revert_resolved_references_in_registry(
    reg_data: Dict[str, Any],
    rollback_nids: Set[str],
    deleted_conf_ids: Set[str],
    confluence_client: Optional[Any] = None,
    default_space_key: str = "",
    deleted_titles: Optional[Set[str]] = None,
    deleted_urls: Optional[Set[str]] = None,
    extra_refs_by_page: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    dry_run: bool = False,
) -> Dict[str, int]:
    """
    残存ページ上の解決済み参照（resolved_references）を未展開ブロックへ差し戻し、
    reg_data の nodes / resolved_references / unresolved_references を更新する共通ヘルパー。
    """
    reg_nodes = reg_data.get("nodes") or {}
    resolved_list = list(reg_data.get("resolved_references") or [])
    unresolved_list = list(reg_data.get("unresolved_references") or [])
    remaining_resolved: List[Dict[str, Any]] = []
    refs_to_revert_by_page: Dict[str, List[Dict[str, Any]]] = {}

    eff_titles: Set[str] = set(deleted_titles or set())
    eff_urls: Set[str] = set(deleted_urls or set())
    for k, v in reg_nodes.items():
        nk = normalize_notion_id(k) or k
        vcid = str((v or {}).get("confluence_id") or "")
        if nk in rollback_nids or k in rollback_nids or (vcid and vcid in deleted_conf_ids):
            if isinstance(v, dict):
                if v.get("title"):
                    eff_titles.add(str(v["title"]))
                if v.get("url"):
                    eff_urls.add(str(v["url"]))

    for ref in resolved_list:
        src_cid = str(ref.get("source_confluence_id") or "")
        if src_cid in deleted_conf_ids:
            continue  # 参照元ページ自体が削除対象なら履歴からも除去
        tgt_nid = normalize_notion_id(ref.get("target_notion_id"))
        res_cid = str(ref.get("resolved_confluence_id") or "")
        if (tgt_nid and tgt_nid in rollback_nids) or (res_cid and res_cid in deleted_conf_ids):
            if src_cid:
                refs_to_revert_by_page.setdefault(src_cid, []).append(ref)
            else:
                unresolved_list.append(ref)
        else:
            remaining_resolved.append(ref)

    for src_cid, extra_refs in (extra_refs_by_page or {}).items():
        if src_cid not in deleted_conf_ids and src_cid not in refs_to_revert_by_page:
            refs_to_revert_by_page[src_cid] = list(extra_refs)

    planned_count = sum(len(v) for v in refs_to_revert_by_page.values())
    reverted_count = 0
    if not dry_run:
        if confluence_client is not None:
            for src_cid, refs in refs_to_revert_by_page.items():
                try:
                    page_obj = confluence_client.get_page_by_id(src_cid, expand="body.storage,version,title,space")
                    if not page_obj:
                        continue
                    body_val = ((page_obj.get("body") or {}).get("storage") or {}).get("value") or ""
                    cur_ver = (page_obj.get("version") or {}).get("number", 1)
                    p_title = page_obj.get("title") or ""
                    p_space = ((page_obj.get("space") or {}).get("key")) or default_space_key

                    orig_xml_err = _check_storage_xml(body_val)
                    if orig_xml_err is not None:
                        logger.warning(
                            f"[Rollback] Source page [{p_title}] (ID: {src_cid}) storage XML is already invalid "
                            f"before revert: {orig_xml_err}"
                        )

                    updated_body = body_val
                    page_changed = False
                    for ref in refs:
                        is_synth = ref.pop("_synthetic_parent_revert", False)
                        new_body, did_replace = _replace_resolved_in_storage(
                            updated_body, ref, deleted_titles=eff_titles, deleted_urls=eff_urls
                        )
                        if did_replace:
                            new_xml_err = _check_storage_xml(new_body) if orig_xml_err is None else None
                            if new_xml_err is not None:
                                logger.warning(
                                    f"[Rollback] Skip unsafe replacement on page [{p_title}] (ID: {src_cid}) "
                                    f"for ref [{ref.get('id') or ''}] ({ref.get('ref_type') or ''}): "
                                    f"XML became invalid: {new_xml_err}"
                                )
                                if not is_synth:
                                    ref.pop("resolved_at", None)
                                    ref.pop("resolved_confluence_id", None)
                                    ref.pop("resolved_url", None)
                                    unresolved_list.append(ref)
                                continue
                            updated_body = new_body
                            page_changed = True
                            ref.pop("resolved_at", None)
                            ref.pop("resolved_confluence_id", None)
                            ref.pop("resolved_url", None)
                            unresolved_list.append(ref)
                            reverted_count += 1
                        elif not is_synth:
                            ref.pop("resolved_at", None)
                            ref.pop("resolved_confluence_id", None)
                            ref.pop("resolved_url", None)
                            unresolved_list.append(ref)

                    if page_changed and updated_body != body_val:
                        final_xml_err = _check_storage_xml(updated_body) if orig_xml_err is None else None
                        if final_xml_err is not None:
                            logger.warning(
                                f"[Rollback] Abort updating page [{p_title}] (ID: {src_cid}): "
                                f"final storage XML is invalid: {final_xml_err}"
                            )
                            continue
                        confluence_client.update_page(
                            page_id=src_cid,
                            space_key=p_space,
                            title=p_title,
                            body=updated_body,
                            current_version=cur_ver,
                        )
                        logger.info(f"[Rollback] Restored unresolved block(s) on remaining page [{p_title}] (ID: {src_cid})")
                except Exception as e:
                    logger.warning(f"[Rollback] Failed to restore unresolved block(s) on page {src_cid}: {e}")

        cleaned_nodes = {
            k: v
            for k, v in reg_nodes.items()
            if normalize_notion_id(k) not in rollback_nids
            and k not in rollback_nids
            and str((v or {}).get("confluence_id") or "") not in deleted_conf_ids
        }
        cleaned_unresolved = [
            r for r in unresolved_list
            if str(r.get("source_confluence_id") or "") not in deleted_conf_ids
        ]
        reg_data["nodes"] = cleaned_nodes
        reg_data["resolved_references"] = remaining_resolved
        reg_data["unresolved_references"] = cleaned_unresolved

    return {
        "reverted_references": reverted_count,
        "planned_reference_reverts": planned_count,
        "revert_pages_count": len(refs_to_revert_by_page),
    }


def rollback_subtree_migration(
    target_node: Any,
    registry_path: str,
    delete_client: Any,
    space_key: str,
    parent_node: Optional[Any] = None,
    dry_run: bool = False,
    checkpoint_path: Optional[str] = None,
    extra_checkpoint_paths: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    指定サブツリーの移行を取り消す:
    1) delete_client (nonscope トークン) で Confluence 上の対象ページ/DBを削除
    2) 残存ページ上の解決済みリンク/DBビューを未展開マーカー付きプレースホルダーへ戻す
    3) registry.json から削除ノードを除き、resolved_references を unresolved_references へ戻す
       （中断等で registry 未反映の Pass 1 完了ノードがある場合は checkpoint_path / extra_checkpoint_paths からも補完・除去する）
    """
    reg_lock = RegistryLock(registry_path) if (not dry_run and registry_path) else None
    if reg_lock is not None:
        reg_lock.acquire()
    try:
        return _rollback_subtree_impl(
            target_node=target_node,
            registry_path=registry_path,
            delete_client=delete_client,
            space_key=space_key,
            parent_node=parent_node,
            dry_run=dry_run,
            checkpoint_path=checkpoint_path,
            extra_checkpoint_paths=extra_checkpoint_paths,
        )
    finally:
        if reg_lock is not None:
            reg_lock.release()


def _collect_unique_checkpoint_paths(
    checkpoint_path: Optional[str],
    extra_checkpoint_paths: Optional[List[str]] = None,
) -> List[str]:
    paths: List[str] = []
    seen_abs: Set[str] = set()
    for raw_p in [checkpoint_path, *(extra_checkpoint_paths or [])]:
        p = str(raw_p or "").strip()
        if not p:
            continue
        ap = os.path.abspath(p)
        if ap in seen_abs:
            continue
        seen_abs.add(ap)
        paths.append(p)
    return paths


def _write_checkpoint_atomic(cp_path: str, cp_data: Dict[str, Any]) -> None:
    cp_dir = os.path.dirname(os.path.abspath(cp_path)) or "."
    fd, tmp_cp = tempfile.mkstemp(prefix=".cp_rb_", suffix=".tmp", dir=cp_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as cf:
            json.dump(cp_data, cf, ensure_ascii=False, indent=2)
        os.replace(tmp_cp, cp_path)
    except Exception:
        if os.path.exists(tmp_cp):
            try:
                os.remove(tmp_cp)
            except Exception:
                pass
        raise


def _rollback_subtree_impl(
    target_node: Any,
    registry_path: str,
    delete_client: Any,
    space_key: str,
    parent_node: Optional[Any] = None,
    dry_run: bool = False,
    checkpoint_path: Optional[str] = None,
    extra_checkpoint_paths: Optional[List[str]] = None,
) -> Dict[str, Any]:
    reg_data = load_registry_file(registry_path, default_space_key=space_key)
    reg_nodes = reg_data.get("nodes", {})
    lookup_nodes = dict(reg_nodes)

    loaded_checkpoints: List[Tuple[str, Dict[str, Any]]] = []
    for cp_path in _collect_unique_checkpoint_paths(checkpoint_path, extra_checkpoint_paths):
        if not os.path.exists(cp_path):
            continue
        try:
            with open(cp_path, "r", encoding="utf-8") as cf:
                loaded_cp = json.load(cf)
            if isinstance(loaded_cp, dict) and isinstance(loaded_cp.get("nodes"), dict):
                loaded_checkpoints.append((cp_path, loaded_cp))
                cp_space = str(loaded_cp.get("space_key") or space_key or "")
                cp_added = 0
                for nid, item in loaded_cp["nodes"].items():
                    if not isinstance(item, dict) or not item.get("confluence_id"):
                        continue
                    if not (item.get("pass1_done") or item.get("shell_created")):
                        continue
                    norm_nid = normalize_notion_id(nid) or nid
                    if norm_nid not in lookup_nodes and nid not in lookup_nodes:
                        lookup_nodes[norm_nid] = {
                            "notion_id": norm_nid,
                            "raw_title": item.get("title", ""),
                            "title": item.get("title", ""),
                            "confluence_id": str(item["confluence_id"]),
                            "space_key": cp_space,
                            "url": item.get("url", ""),
                            "node_type": item.get("node_type", "page"),
                        }
                        cp_added += 1
                if cp_added:
                    logger.info(f"[Rollback] Loaded {cp_added} Pass 1 / shell_created node(s) from checkpoint [{cp_path}]")
        except Exception as e:
            logger.warning(f"[Rollback] Failed to read checkpoint [{cp_path}]: {e}")

    rollback_nids, delete_targets = _collect_rollback_targets(target_node, lookup_nodes)
    deleted_conf_ids = {t["confluence_id"] for t in delete_targets}
    deleted_titles = {t["title"] for t in delete_targets if t.get("title")}
    deleted_urls = {t["url"] for t in delete_targets if t.get("url")}

    for nid in rollback_nids:
        info = lookup_nodes.get(nid) or lookup_nodes.get(normalize_notion_id(nid))
        if isinstance(info, dict):
            if info.get("raw_title"):
                deleted_titles.add(str(info["raw_title"]))
            if info.get("title"):
                deleted_titles.add(str(info["title"]))
            if info.get("url"):
                deleted_urls.add(str(info["url"]))

    # 削除実行（dry_run時はスキップ）
    deleted_count = 0
    failed_deletes: List[Dict[str, str]] = []
    if not dry_run:
        for t in delete_targets:
            cid = t["confluence_id"]
            try:
                ok = delete_client.delete_database(cid) if t["is_database"] else delete_client.delete_page(cid)
                if ok:
                    deleted_count += 1
                    logger.info(f"[Rollback] Deleted {'database' if t['is_database'] else 'page'} [{t['title']}] (ID: {cid})")
                elif getattr(delete_client, "last_delete_status", None) == 404:
                    deleted_count += 1
                    logger.info(
                        f"[Rollback] Skip already-deleted/archived {'database' if t['is_database'] else 'page'} "
                        f"[{t['title']}] (ID: {cid})"
                    )
                else:
                    failed_deletes.append({"confluence_id": cid, "title": t["title"], "reason": "API returned False"})
            except Exception as e:
                failed_deletes.append({"confluence_id": cid, "title": t["title"], "reason": str(e)})

    # もし ZIP上の親ページが残存していて resolved_references に無くても直接リンクを持っていた場合の検出用
    extra_refs_by_page: Dict[str, List[Dict[str, Any]]] = {}
    if parent_node is not None:
        p_nid = normalize_notion_id(getattr(parent_node, "id", ""))
        p_info = reg_nodes.get(p_nid) or reg_nodes.get(str(getattr(parent_node, "id", "")))
        if isinstance(p_info, dict) and p_info.get("confluence_id"):
            p_cid = str(p_info["confluence_id"])
            if p_cid not in deleted_conf_ids:
                t_nid = normalize_notion_id(getattr(target_node, "id", ""))
                t_type = getattr(target_node, "node_type", "page")
                t_title = getattr(target_node, "title", "")
                t_info = reg_nodes.get(t_nid) or {}
                extra_refs_by_page[p_cid] = [{
                    "id": "u-" + hashlib.sha1(f"{p_nid}|rollback|{t_nid}".encode("utf-8")).hexdigest()[:12],
                    "marker_id": "u-" + hashlib.sha1(f"{p_nid}|rollback|{t_nid}".encode("utf-8")).hexdigest()[:12],
                    "ref_type": "link_to_page_db" if t_type == "database" else "link_to_page",
                    "source_confluence_id": p_cid,
                    "source_notion_id": p_nid,
                    "source_title": p_info.get("title") or getattr(parent_node, "title", ""),
                    "target_notion_id": t_nid,
                    "target_raw_title": t_title,
                    "resolved_confluence_id": str(t_info.get("confluence_id") or ""),
                    "resolved_url": str(t_info.get("url") or ""),
                    "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "_synthetic_parent_revert": True,
                }]

    ref_res = revert_resolved_references_in_registry(
        reg_data=reg_data,
        rollback_nids=rollback_nids,
        deleted_conf_ids=deleted_conf_ids,
        confluence_client=delete_client,
        default_space_key=space_key,
        deleted_titles=deleted_titles,
        deleted_urls=deleted_urls,
        extra_refs_by_page=extra_refs_by_page,
        dry_run=dry_run,
    )
    reverted_count = ref_res["reverted_references"]
    cleaned_checkpoints: List[str] = []
    if not dry_run:
        save_registry_file(registry_path, reg_data)

        for cp_path, cp_data in loaded_checkpoints:
            orig_cp_nodes = cp_data.get("nodes") or {}
            cleaned_cp_nodes = {
                k: v
                for k, v in orig_cp_nodes.items()
                if normalize_notion_id(k) not in rollback_nids
                and k not in rollback_nids
                and str((v or {}).get("confluence_id") or "") not in deleted_conf_ids
            }
            if len(cleaned_cp_nodes) != len(orig_cp_nodes):
                cp_data["nodes"] = cleaned_cp_nodes
                if isinstance(cp_data.get("stats"), dict):
                    cp_data["stats"]["total_recorded_nodes"] = len(cleaned_cp_nodes)
                    cp_data["stats"]["shell_created"] = sum(
                        1
                        for n in cleaned_cp_nodes.values()
                        if isinstance(n, dict) and n.get("shell_created") and not n.get("pass1_done")
                    )
                    cp_data["stats"]["pass1_completed"] = sum(
                        1 for n in cleaned_cp_nodes.values() if isinstance(n, dict) and n.get("pass1_done")
                    )
                    cp_data["stats"]["pass2_completed"] = sum(
                        1 for n in cleaned_cp_nodes.values() if isinstance(n, dict) and n.get("pass2_done")
                    )
                _write_checkpoint_atomic(cp_path, cp_data)
                cleaned_checkpoints.append(cp_path)

    return {
        "delete_targets": delete_targets,
        "deleted_count": deleted_count,
        "failed_deletes": failed_deletes,
        "revert_pages_count": ref_res["revert_pages_count"],
        "reverted_refs_count": reverted_count,
        "cleaned_checkpoints": cleaned_checkpoints,
    }
