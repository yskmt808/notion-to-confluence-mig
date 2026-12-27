#!/usr/bin/env python3
"""
Confluence XHTML エラー時の xhtml_dump XML を解析し、
本文・URL・タイトルを出力せずに問題のある <ri:*> / <ac:*> 構造だけを短く表示する診断ツール。
"""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter


def _mask_val(v: str) -> str:
    if v == "":
        return "EMPTY"
    if v.strip() == "":
        return f"WS({len(v)})"
    flags = []
    if any(c.isspace() for c in v):
        flags.append("ws")
    if any(ord(c) < 32 or ord(c) == 127 for c in v):
        flags.append("ctrl")
    if "&" in v:
        flags.append("amp")
    if '"' in v or "'" in v:
        flags.append("q")
    bad_uri = [ch for ch in '\\|`^{}' if ch in v]
    if bad_uri:
        flags.append("bad=" + "".join(bad_uri))
    if len(v) > 200:
        flags.append("long")
    scheme = (v.split("://", 1)[0] + ":") if "://" in v[:12] else "no-scheme"
    fstr = "," + ",".join(flags) if flags else ""
    return f"{scheme}len={len(v)}{fstr}"


def diagnose(path: str) -> int:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        s = f.read()

    print(f"len={len(s)}")
    wrapped = (
        '<root xmlns:ac="http://atlassian.com/content" '
        'xmlns:ri="http://atlassian.com/resource/identifier">'
        f"{s}</root>"
    )
    try:
        root = ET.fromstring(wrapped)
        print("xml=OK")
    except ET.ParseError as e:
        pos = e.position[1] if e.position else 0
        # 周辺テキストはタグ名だけ残してマスク
        around = re.sub(r'="[^"]*"', '="..."', s[max(0, pos - 60) : pos + 60])
        print(f"xml=FAIL {e}")
        print(f"around={around}")
        root = None

    ri_counts = Counter(re.findall(r"<ri:([a-zA-Z0-9_\-:]+)", s))
    print("ri=" + ",".join(f"{k}:{v}" for k, v in ri_counts.most_common()))

    macro_counts = Counter(re.findall(r'<ac:structured-macro[^>]*ac:name="([^"]*)"', s))
    print("macros=" + ",".join(f"{k}:{v}" for k, v in macro_counts.most_common()))

    # 1) <ac:image> / <ac:link> の直接子要素チェック
    if root is not None:
        ac_ns = "{http://atlassian.com/content}"
        ri_ns = "{http://atlassian.com/resource/identifier}"
        for container_name in ("image", "link"):
            child_sig = Counter()
            for el in root.iter(f"{ac_ns}{container_name}"):
                tags = []
                for ch in el:
                    t = ch.tag.replace(ac_ns, "ac:").replace(ri_ns, "ri:")
                    if t.startswith("ri:"):
                        ak = ",".join(sorted(a.replace(ri_ns, "ri:") for a in ch.attrib.keys()))
                        t = f"{t}[{ak or 'NOATTR'}]"
                    tags.append(t)
                child_sig["+".join(tags) if tags else "EMPTY"] += 1
            if child_sig:
                print(f"{container_name}_ch=" + ";".join(f"{k}:{v}" for k, v in child_sig.most_common(10)))

    # 2) 全 <ri:*> タグの属性値・スキーム・異常フラグ
    suspect = []
    for m in re.finditer(r"<ri:([a-zA-Z0-9_\-:]+)\b([^>]*)>", s):
        name, raw = m.group(1), m.group(2)
        attrs = re.findall(r'([a-zA-Z0-9_\-:]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', raw)
        d = {k: (v1 if v1 != "" or v2 == "" else v2) for k, v1, v2 in attrs}
        is_bad = (not attrs)
        for k, v in d.items():
            if v.strip() == "" or any(ord(c) < 32 or ord(c) == 127 for c in v):
                is_bad = True
            if name == "url" and (k != "ri:value" or not v.lower().startswith(("http://", "https://")) or any(c.isspace() for c in v)):
                is_bad = True
        if is_bad or name not in ("attachment", "page", "user"):
            sig = ",".join(f"{k}={_mask_val(v)}" for k, v in d.items()) if d else "NOATTR"
            suspect.append(f"ri:{name}({sig})")

    print(f"suspect_ri={len(suspect)}")
    for item, cnt in Counter(suspect).most_common(15):
        print(f"  {cnt}x {item}")

    # 3) <ac:parameter ac:name="src"> の要約
    srcs = re.findall(r'<ac:parameter[^>]*ac:name="src"[^>]*>(.*?)</ac:parameter>', s, re.S)
    if srcs:
        src_sig = Counter()
        for inner in srcs:
            has_ri = "<ri:url" in inner
            src_sig[f"ri_url={has_ri},len={len(inner)}"] += 1
        print("param_src=" + ";".join(f"{k}:{v}" for k, v in src_sig.most_common(10)))

    # 4) & が壊れている実体参照数（参考）
    bad_amp = len(re.findall(r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)", s))
    if bad_amp:
        print(f"bad_amp={bad_amp}")

    # 5) <ri:url> を含む要素の親タグ要約
    if root is not None:
        ri_ns = "{http://atlassian.com/resource/identifier}"
        ac_ns = "{http://atlassian.com/content}"
        parent_map = {c: p for p in root.iter() for c in p}
        url_parents = Counter()
        for el in root.iter(f"{ri_ns}url"):
            p = parent_map.get(el)
            pt = p.tag.replace(ac_ns, "ac:").replace(ri_ns, "ri:") if p is not None else "ROOT"
            if p is not None and p.attrib:
                p_attrs = ",".join(f"{k.replace(ac_ns, 'ac:')}={v}" for k, v in sorted(p.attrib.items()))
                pt += f"({p_attrs})"
            ak = ",".join(sorted(k.replace(ri_ns, "ri:") for k in el.attrib.keys())) or "NOATTR"
            val = el.attrib.get(f"{ri_ns}value", "")
            url_parents[f"{pt}>ri:url[{ak}={_mask_val(val)}]"] += 1
        if url_parents:
            print("ri_url_ctx=" + ";".join(f"{k}:{v}" for k, v in url_parents.most_common(10)))

    return 0


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: python3 scripts/diagnose_xhtml_dump.py <confluence_xhtml_error_*.xml>", file=sys.stderr)
        return 2
    return diagnose(sys.argv[1])


if __name__ == "__main__":
    raise SystemExit(main())
