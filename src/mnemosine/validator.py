"""
Project Mnemosine - Style Compliance Validator (Layer 3, V4.1)
--------------------------------------------------------------
Zero-dependency stdlib validator checking deterministic style compliance for
plain text/Markdown, .docx (body + headers/footers), .pptx (body font size
>= 16 pt and inherited run count), and Java Allman style (with multiline
comment /* ... */ and string literal stripping).
"""

import argparse
import json
import math
import os
import posixpath
import re
import sys
from urllib.parse import unquote
import zipfile
import zlib
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from pathlib import Path

from mnemosine import fsio, style_detect

VALIDATOR_PROFILES = ("none", "minimal", "academic")

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

EMOJI_RE = re.compile(
    "["
    "\U0001F0CF"
    "\U0001F170-\U0001F18E"
    "\U0001F191-\U0001F19A"
    "\U0001F1E6-\U0001F1FF"
    "\U0001F300-\U0001F6FF"
    "\U0001F7E0-\U0001F7F0"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\u20E3"
    "\u231A-\u231B"
    "\u2328"
    "\u23E9-\u23FA"
    "\u2600-\u26FF"
    "\u2700-\u27BF"
    "\u2B05-\u2B07"
    "\u2B50\u2B55"
    "]"
)

BLACKLIST_PATTERNS = [
    ("ai_typography", "Typographic em-dash (—)", re.compile(r"\u2014")),
    ("ai_typography", "Guillemet quote (« or »)", re.compile(r"[\u00ab\u00bb]")),
    ("ai_disclaimer", "Word-count meta-note left in body", re.compile(r"word count\s*:|extensi[oó]n de la conclusi[oó]n|within the requested range", re.I)),
    ("ai_disclaimer", "Hypothetical scenario disclaimer", re.compile(r"hypothetical scenario|escenario hipot[eé]tico|descrit[ao] de manera hipot[eé]tica", re.I)),
    ("ai_disclaimer", "Defensive verification meta-note", re.compile(r"must be verified with the business|se debe confirmar con el negocio|not a commercial quote|no es cotizaci[oó]n comercial", re.I)),
    ("ai_template", "Generic LLM opener/filler", re.compile(r"in today'?s fast-paced world|delve into the intricacies|en el vertiginoso mundo|en conclusi[oó]n,\s+es fundamental", re.I)),
    ("ai_template", "Template contrast 'not limited to X: also Y'", re.compile(r"not limited to .{2,40}:\s*(?:it )?(?:must )?also|no se limita a .{2,40}:\s*tambi[eé]n debe", re.I)),
    ("visual_blank", "Blank placeholder underscore line", re.compile(r"(?:Name|Nombre|Group|Grupo|Date|Fecha)\s*:\s*_{5,}|_{20,}")),
]


MAX_ZIP_ENTRIES = 500
MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_XML_MEMBER_BYTES = 10 * 1024 * 1024


class UnverifiableFileError(ValueError):
    """Raised when an OOXML package is corrupt, incomplete, unsafe, or exceeds size limits."""


_OOXML_ERRORS = (
    UnverifiableFileError,
    zipfile.BadZipFile,
    zlib.error,
    RuntimeError,
    KeyError,
    ET.ParseError,
    OSError,
)


def _validate_zip_limits(zf: zipfile.ZipFile) -> None:
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        raise UnverifiableFileError(f"ZIP entry limit exceeded ({len(infos)} > {MAX_ZIP_ENTRIES})")
    total_size = 0
    for info in infos:
        if info.file_size > MAX_XML_MEMBER_BYTES and info.filename.lower().endswith((".xml", ".rels")):
            raise UnverifiableFileError(f"XML member exceeds limit: {info.filename} ({info.file_size} bytes)")
        total_size += max(0, info.file_size)
        if total_size > MAX_ZIP_UNCOMPRESSED_BYTES:
            raise UnverifiableFileError(f"ZIP uncompressed size limit exceeded (> {MAX_ZIP_UNCOMPRESSED_BYTES} bytes)")


def _assert_safe_xml_expat(raw: bytes, member_name: str) -> None:
    """Rejects DTD/DOCTYPE/ENTITY declarations across any encoding supported by Expat."""
    ep = expat.ParserCreate()

    def _forbid(*_args) -> None:
        raise UnverifiableFileError(f"Unsafe XML declaration (DOCTYPE/ENTITY) in {member_name}")

    ep.StartDoctypeDeclHandler = _forbid
    ep.EntityDeclHandler = _forbid
    ep.ElementDeclHandler = _forbid
    ep.AttlistDeclHandler = _forbid
    ep.NotationDeclHandler = _forbid
    try:
        ep.Parse(raw, True)
    except UnverifiableFileError:
        raise
    except expat.ExpatError as exc:
        raise ET.ParseError(str(exc)) from None
    except ValueError as exc:
        raise UnverifiableFileError(f"Unsupported XML encoding in {member_name}: {exc}") from None


def _safe_read_xml_member(
    zf: zipfile.ZipFile,
    member_name: str,
    budget: list[int] | None = None,
) -> ET.Element:
    raw_m = (member_name or "").replace("\\", "/")
    if not raw_m or raw_m.startswith("/") or ".." in raw_m.split("/"):
        raise UnverifiableFileError(f"Unsafe ZIP member path: {member_name}")
    norm_name = posixpath.normpath(raw_m).lstrip("/")
    if not norm_name or norm_name.startswith("..") or "/../" in f"/{norm_name}/":
        raise UnverifiableFileError(f"Unsafe ZIP member path: {member_name}")
    with zf.open(norm_name, "r") as fh:
        raw = fh.read(MAX_XML_MEMBER_BYTES + 1)
    if len(raw) > MAX_XML_MEMBER_BYTES:
        raise UnverifiableFileError(f"XML member decompressed beyond {MAX_XML_MEMBER_BYTES} bytes: {norm_name}")
    if budget is not None:
        budget[0] += len(raw)
        if budget[0] > MAX_ZIP_UNCOMPRESSED_BYTES:
            raise UnverifiableFileError(f"ZIP uncompressed size limit exceeded (> {MAX_ZIP_UNCOMPRESSED_BYTES} bytes)")
    _assert_safe_xml_expat(raw, norm_name)
    return ET.fromstring(raw)


def _analyze_docx_document_root(root: ET.Element) -> list[dict]:
    """Detects table-simulated TOC without native Word TOC and gray left-bar callout overuse."""
    findings: list[dict] = []
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    body = root.find("w:body", ns)
    if body is None:
        return findings

    has_toc = any("TOC" in (el.text or "") for el in root.findall(".//w:instrText", ns))
    if not has_toc:
        for sdt in root.findall(".//w:sdt", ns):
            gal = sdt.find(".//w:docPartGallery", ns)
            if gal is not None and "table of contents" in (gal.get(f"{w_ns}val") or "").lower():
                has_toc = True
                break

    children = list(body)
    toc_titles = {"indice", "tabla de contenido", "contenido", "table of contents", "contents"}
    if not has_toc:
        for i, child in enumerate(children):
            if child.tag != f"{w_ns}p":
                continue
            txt = "".join(t.text or "" for t in child.findall(".//w:t", ns)).strip()
            tnorm = style_detect._norm_basic(txt).rstrip(":")
            if tnorm in toc_titles:
                for off in (1, 2):
                    if i + off < len(children) and children[i + off].tag == f"{w_ns}tbl":
                        rows = children[i + off].findall("w:tr", ns)
                        if len(rows) >= 3:
                            findings.append({"category": "docx_fake_toc", "rule": "Simulated TOC using a table instead of a native Word TOC field", "location": f"block {i + 1}", "snippet": f"{txt} -> table ({len(rows)} rows)"})
                            break
                break

    callouts: list[tuple[int, str]] = []
    for idx, child in enumerate(children, start=1):
        if child.tag != f"{w_ns}p":
            continue
        ppr = child.find("w:pPr", ns)
        if ppr is None:
            continue
        pbdr, shd = ppr.find("w:pBdr", ns), ppr.find("w:shd", ns)
        if pbdr is None or shd is None:
            continue
        left, right = pbdr.find("w:left", ns), pbdr.find("w:right", ns)
        l_val = (left.get(f"{w_ns}val") or "").lower() if left is not None else ""
        r_val = (right.get(f"{w_ns}val") or "").lower() if right is not None else ""
        fill = (shd.get(f"{w_ns}fill") or "").lower()
        if l_val and l_val not in ("none", "nil") and (not r_val or r_val in ("none", "nil")) and fill and fill not in ("auto", "ffffff"):
            txt = "".join(t.text or "" for t in child.findall(".//w:t", ns)).strip()
            callouts.append((idx, txt[:100]))
    if len(callouts) >= 3:
        findings.append({"category": "docx_callout_overuse", "rule": f"Overuse of shaded left-border callout boxes ({len(callouts)} paragraphs)", "location": f"paragraphs {', '.join(str(c[0]) for c in callouts[:5])}", "snippet": callouts[0][1] or "Shaded left-border box"})
    return findings


def _extract_docx_blocks_and_structure(path: Path) -> tuple[list[tuple[str, str]], list[dict]]:
    blocks: list[tuple[str, str]] = []
    budget = [0]
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    with zipfile.ZipFile(path, "r") as zf:
        _validate_zip_limits(zf)
        names = set(zf.namelist())
        if "word/document.xml" not in names:
            raise UnverifiableFileError("Missing required word/document.xml in DOCX package")
        doc_root = _safe_read_xml_member(zf, "word/document.xml", budget=budget)
        for idx, p in enumerate(doc_root.findall(".//w:p", ns), start=1):
            txt = "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
            if txt:
                blocks.append((f"paragraph {idx}", txt))
        struct_findings = _analyze_docx_document_root(doc_root)

        extra_targets: list[tuple[str, str]] = []
        for h_name in sorted(n for n in names if re.match(r"word/header\d*\.xml$", n)):
            extra_targets.append((h_name, f"{Path(h_name).stem} p"))
        for f_name in sorted(n for n in names if re.match(r"word/footer\d*\.xml$", n)):
            extra_targets.append((f_name, f"{Path(f_name).stem} p"))

        for xml_name, prefix in extra_targets:
            root = _safe_read_xml_member(zf, xml_name, budget=budget)
            for idx, p in enumerate(root.findall(".//w:p", ns), start=1):
                txt = "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
                if txt:
                    blocks.append((f"{prefix} {idx}", txt))
    return blocks, struct_findings


def _extract_docx_blocks(path: Path) -> list[tuple[str, str]]:
    blocks, _ = _extract_docx_blocks_and_structure(path)
    return blocks


def _analyze_docx_structure(path: Path) -> list[dict]:
    """Detects table-simulated TOC without native Word TOC and gray left-bar callout overuse."""
    with zipfile.ZipFile(path, "r") as zf:
        _validate_zip_limits(zf)
        if "word/document.xml" not in zf.namelist():
            return []
        root = _safe_read_xml_member(zf, "word/document.xml", budget=[0])
    return _analyze_docx_document_root(root)


def _has_clear_spanish(text: str) -> bool:
    if re.search(r"[áéíóúüñÁÉÍÓÚÜÑ]", text):
        return True
    toks = re.findall(r"[A-Za-z]{2,}", text.lower())
    return sum(1 for w in toks if w in style_detect.STOPWORDS_ES) >= 2


def analyze_text_blocks(blocks: list[tuple[str, str]], custom_hard_rules: list[tuple[str, str, re.Pattern]] | None = None) -> list[dict]:
    findings = []
    for location, raw_text in blocks:
        text = style_detect.strip_zero_width(raw_text)
        for cat, desc, regex in BLACKLIST_PATTERNS:
            if regex.search(text):
                findings.append({"category": cat, "rule": desc, "location": location, "snippet": text[:140]})
        if custom_hard_rules:
            for cat, desc, regex in custom_hard_rules:
                if regex.search(text):
                    findings.append({"category": cat, "rule": desc, "location": location, "snippet": text[:140]})
        if EMOJI_RE.search(text):
            findings.append({"category": "emoji", "rule": "Emoji found in deliverable", "location": location, "snippet": text[:140]})
    return findings


def _extract_lst_style_sz(lst_el: ET.Element | None, ns: dict[str, str]) -> dict[int, float]:
    out: dict[int, float] = {}
    if lst_el is None:
        return out
    a_ns = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    for child in list(lst_el):
        tag_local = child.tag.replace(a_ns, "")
        lvl: int | None = None
        if tag_local == "defPPr":
            lvl = -1
        elif re.match(r"^lvl([1-9])pPr$", tag_local):
            lvl = int(tag_local[3]) - 1
        if lvl is None:
            continue
        dr = child.find("a:defRPr", ns)
        if dr is not None and dr.get("sz") and dr.get("sz").isdigit():
            out[lvl] = int(dr.get("sz")) / 100.0
    if -1 in out and 0 not in out:
        out[0] = out[-1]
    return out


def _resolve_rel_target(base_part: str, target: str) -> str:
    norm_t = (target or "").replace("\\", "/")
    norm_b = (base_part or "").replace("\\", "/")
    if norm_t.startswith("/"):
        return posixpath.normpath(norm_t.lstrip("/")).lstrip("/")
    base_dir = posixpath.dirname(norm_b)
    return posixpath.normpath(posixpath.join(base_dir, norm_t)).lstrip("/")


def _load_slide_inheritance(
    zf: zipfile.ZipFile,
    slide_name: str,
    ns: dict[str, str],
    layout_cache: dict[str, tuple[dict, str | None]] | None = None,
    master_cache: dict[str, dict] | None = None,
    budget: list[int] | None = None,
) -> dict:
    info: dict = {
        "layout_ph": {},
        "master": {"title": {}, "body": {}, "other": {}},
    }
    names = set(zf.namelist())
    rels_name = posixpath.join(
        posixpath.dirname(slide_name),
        "_rels",
        f"{posixpath.basename(slide_name)}.rels",
    )
    if rels_name not in names:
        return info

    layout_path = None
    try:
        rels_root = _safe_read_xml_member(zf, rels_name, budget=budget)
    except (ET.ParseError, KeyError):
        return info
    for rel in rels_root:
        if "slidelayout" in (rel.get("Type") or "").lower():
            cand = _resolve_rel_target(slide_name, rel.get("Target") or "")
            if cand in names and not cand.startswith(".."):
                layout_path = cand
            break
    if not layout_path:
        return info

    if layout_cache is not None and layout_path in layout_cache:
        info["layout_ph"], master_path = layout_cache[layout_path]
    else:
        try:
            layout_root = _safe_read_xml_member(zf, layout_path, budget=budget)
        except (ET.ParseError, KeyError):
            return info
        layout_ph: dict = {}
        for sp in layout_root.findall(".//p:sp", ns):
            ph = sp.find(".//p:ph", ns)
            if ph is None:
                continue
            ph_type = ph.get("type") or "body"
            tx_body = sp.find("p:txBody", ns)
            if tx_body is not None:
                sz_map = _extract_lst_style_sz(tx_body.find("a:lstStyle", ns), ns)
                if sz_map:
                    layout_ph[ph_type] = sz_map

        master_path = None
        layout_rels = posixpath.join(
            posixpath.dirname(layout_path),
            "_rels",
            f"{posixpath.basename(layout_path)}.rels",
        )
        if layout_rels in names:
            try:
                lrels_root = _safe_read_xml_member(zf, layout_rels, budget=budget)
                for rel in lrels_root:
                    if "slidemaster" in (rel.get("Type") or "").lower():
                        cand = _resolve_rel_target(layout_path, rel.get("Target") or "")
                        if cand in names and not cand.startswith(".."):
                            master_path = cand
                        break
            except (ET.ParseError, KeyError):
                master_path = None
        info["layout_ph"] = layout_ph
        if layout_cache is not None:
            layout_cache[layout_path] = (layout_ph, master_path)

    if not master_path:
        return info

    if master_cache is not None and master_path in master_cache:
        info["master"] = master_cache[master_path]
        return info

    try:
        master_root = _safe_read_xml_member(zf, master_path, budget=budget)
    except (ET.ParseError, KeyError):
        return info
    tx_styles = master_root.find("p:txStyles", ns)
    master_map = {"title": {}, "body": {}, "other": {}}
    if tx_styles is not None:
        master_map["title"] = _extract_lst_style_sz(tx_styles.find("p:titleStyle", ns), ns)
        master_map["body"] = _extract_lst_style_sz(tx_styles.find("p:bodyStyle", ns), ns)
        master_map["other"] = _extract_lst_style_sz(tx_styles.find("p:otherStyle", ns), ns)
    info["master"] = master_map
    if master_cache is not None:
        master_cache[master_path] = master_map
    return info


def validate_pptx(path: Path, min_pt: float = 16.0, *, custom_hard_rules: list | None = None, collect_prose: bool = False) -> dict:
    findings = []
    text_blocks = []
    prose_blocks = []
    sizes_seen = []
    inherited_runs = 0
    resolved_inherited_runs = 0
    slides_count = 0

    try:
        with zipfile.ZipFile(path, "r") as zf:
            _validate_zip_limits(zf)
            slide_files = sorted(
                [n for n in zf.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)],
                key=lambda x: int(re.search(r"(\d+)", x).group(1)),
            )
            slides_count = len(slide_files)
            if slides_count == 0:
                raise UnverifiableFileError("PPTX contains no slides")
            ns = {
                "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
                "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
            }
            layout_cache: dict[str, tuple[dict, str | None]] = {}
            master_cache: dict[str, dict] = {}
            budget = [0]
            for sname in slide_files:
                snum = int(re.search(r"(\d+)", sname).group(1))
                root = _safe_read_xml_member(zf, sname, budget=budget)
                inheritance = _load_slide_inheritance(zf, sname, ns, layout_cache, master_cache, budget=budget)
                lang_flagged = False
                shapes = root.findall(".//p:sp", ns)
                containers = shapes if shapes else [root]
                p_idx = 0
                for sp in containers:
                    ph = sp.find(".//p:ph", ns) if sp is not root else None
                    ph_type = ph.get("type") if ph is not None else None
                    if ph_type in ("sldNum", "ftr", "dt"):
                        continue
                    tx_body = sp.find("p:txBody", ns) if sp is not root else sp
                    sp_lst = _extract_lst_style_sz(tx_body.find("a:lstStyle", ns), ns) if tx_body is not None else {}

                    for p in (tx_body.findall(".//a:p", ns) if tx_body is not None else []):
                        p_idx += 1
                        ppr = p.find("a:pPr", ns)
                        def_sz = None
                        lvl = 0
                        if ppr is not None:
                            if ppr.get("lvl") and ppr.get("lvl").isdigit():
                                lvl = int(ppr.get("lvl"))
                            dr = ppr.find("a:defRPr", ns)
                            if dr is not None and dr.get("sz") and dr.get("sz").isdigit():
                                def_sz = int(dr.get("sz")) / 100.0

                        inherited_base = None
                        if def_sz is None:
                            if lvl in sp_lst:
                                inherited_base = sp_lst[lvl]
                            elif ph_type and ph_type in inheritance["layout_ph"] and lvl in inheritance["layout_ph"][ph_type]:
                                inherited_base = inheritance["layout_ph"][ph_type][lvl]
                            elif ph_type in ("title", "ctrTitle"):
                                inherited_base = inheritance["master"]["title"].get(lvl) or inheritance["master"]["title"].get(0)
                            elif ph_type is not None:
                                inherited_base = inheritance["master"]["body"].get(lvl) or inheritance["master"]["body"].get(0)
                            else:
                                inherited_base = inheritance["master"]["other"].get(lvl) or inheritance["master"]["other"].get(0)

                        parts = []
                        for r in p.findall("a:r", ns):
                            t_el = r.find("a:t", ns)
                            t_val = (t_el.text or "") if t_el is not None else ""
                            if not t_val.strip():
                                continue
                            parts.append(t_val)
                            rpr = r.find("a:rPr", ns)
                            if (
                                not lang_flagged
                                and rpr is not None
                                and (rpr.get("lang") or "").lower().startswith("en-")
                                and len(t_val.strip()) > 15
                                and _has_clear_spanish(t_val)
                            ):
                                lang_flagged = True
                                findings.append({"category": "pptx_language_mismatch", "rule": f"Run language '{rpr.get('lang')}' set on Spanish text; use es-MX/es", "location": f"slide {snum}, p {p_idx}", "snippet": t_val.strip()[:120]})
                            sz_val = def_sz
                            from_inherited = False
                            if rpr is not None and rpr.get("sz") and rpr.get("sz").isdigit():
                                sz_val = int(rpr.get("sz")) / 100.0
                            elif sz_val is None and inherited_base is not None:
                                sz_val = inherited_base
                                from_inherited = True

                            if sz_val is None:
                                inherited_runs += 1
                            else:
                                if from_inherited:
                                    resolved_inherited_runs += 1
                                sizes_seen.append(sz_val)
                                if sz_val < min_pt and len(t_val.strip()) > 15:
                                    lbl = f"inherited {sz_val:.1f} pt" if from_inherited else f"{sz_val:.1f} pt"
                                    findings.append(
                                        {
                                            "category": "pptx_readability",
                                            "rule": f"Text smaller than {min_pt:.0f} pt ({lbl})",
                                            "location": f"slide {snum}, p {p_idx}",
                                            "snippet": t_val.strip()[:120],
                                        }
                                    )
                        joined = "".join(parts).strip()
                        if joined:
                            text_blocks.append((f"slide {snum}", joined))
                            if collect_prose:
                                prose_blocks.append((f"slide {snum} p {p_idx}", joined))
    except _OOXML_ERRORS as exc:
        return {
            "file": str(path),
            "type": "pptx",
            "profile": "academic",
            "ok": False,
            "status": "UNVERIFIABLE",
            "error": str(exc),
            "findings": [],
        }

    findings.extend(analyze_text_blocks(text_blocks, custom_hard_rules=custom_hard_rules))
    out = {
        "file": str(path),
        "type": "pptx",
        "profile": "academic",
        "slides": slides_count,
        "min_pt": min(sizes_seen) if sizes_seen else None,
        "max_pt": max(sizes_seen) if sizes_seen else None,
        "inherited_runs_count": inherited_runs,
        "resolved_inherited_runs_count": resolved_inherited_runs,
        "ok": len(findings) == 0,
        "status": "PASS" if len(findings) == 0 else "FAIL",
        "findings": findings,
    }
    if collect_prose:
        out["_prose_blocks"] = prose_blocks
    return out


def _strip_java_comments_and_strings(src: str) -> list[str]:
    """Strips //, /* ... */ comments and string/char literals while keeping exact line numbers."""
    out: list[str] = []
    n = len(src)
    i = 0
    state = "NORMAL"

    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""

        if state == "NORMAL":
            if ch == "/" and nxt == "/":
                state = "LINE_COMMENT"
                i += 2
                continue
            if ch == "/" and nxt == "*":
                state = "BLOCK_COMMENT"
                out.append("  ")
                i += 2
                continue
            if ch == '"':
                state = "DOUBLE_QUOTE"
                out.append('""')
                i += 1
                continue
            if ch == "'":
                state = "SINGLE_QUOTE"
                out.append("''")
                i += 1
                continue
            out.append(ch)
            i += 1
        elif state == "LINE_COMMENT":
            if ch == "\n":
                out.append("\n")
                state = "NORMAL"
            i += 1
        elif state == "BLOCK_COMMENT":
            if ch == "*" and nxt == "/":
                out.append("  ")
                state = "NORMAL"
                i += 2
            elif ch == "\n":
                out.append("\n")
                i += 1
            else:
                out.append(" ")
                i += 1
        elif state == "DOUBLE_QUOTE":
            if ch == "\\" and i + 1 < n:
                if nxt == "\n":
                    out.append("\n")
                i += 2
                continue
            if ch == "\n":
                out.append("\n")
                state = "NORMAL"
            elif ch == '"':
                state = "NORMAL"
            i += 1
        elif state == "SINGLE_QUOTE":
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "\n":
                out.append("\n")
                state = "NORMAL"
            elif ch == "'":
                state = "NORMAL"
            i += 1

    return "".join(out).splitlines()


def validate_java(path: Path | None = None, code: str | None = None) -> dict:
    src = code if code is not None else path.read_text(encoding="utf-8", errors="replace")
    findings = []
    raw_lines = src.splitlines()
    clean_lines = _strip_java_comments_and_strings(src)

    for num in range(1, max(len(raw_lines), len(clean_lines)) + 1):
        line = raw_lines[num - 1] if num - 1 < len(raw_lines) else ""
        clean = clean_lines[num - 1] if num - 1 < len(clean_lines) else ""
        if EMOJI_RE.search(line):
            findings.append({"category": "emoji", "rule": "Emoji found in source code", "location": f"line {num}", "snippet": line.strip()[:120]})
        s = clean.strip()
        if not s:
            continue
        if "{" in s and s != "{" and not re.search(r"=\s*\{[^}]*\}\s*;?$", s):
            findings.append({"category": "java_allman", "rule": "Opening brace '{' must be on its own line (Allman)", "location": f"line {num}", "snippet": line.strip()[:120]})
        if re.search(r"\}\s*else\b", s):
            findings.append({"category": "java_allman", "rule": "'else' must be on a separate line after '}' (Allman)", "location": f"line {num}", "snippet": line.strip()[:120]})
        if re.search(r"\bdouble\b", s):
            findings.append({"category": "java_types", "rule": "Found 'double'; use 'float' with 'f' suffix", "location": f"line {num}", "snippet": line.strip()[:120]})
        if re.search(r"\bprintf\s*\(", s):
            findings.append({"category": "java_io", "rule": "Found 'printf'; use println/print", "location": f"line {num}", "snippet": line.strip()[:120]})

    return {"file": str(path) if path else "<inline>", "type": "java", "ok": len(findings) == 0, "findings": findings}


_XLSX_ERROR_VALUES = frozenset({"#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!", "#NULL!"})
_MD_LINK_VALID_RE = re.compile(r"!?\[[^\]\n]{0,200}\]\(([^)\n]{1,400})\)")
_TEX_INPUT_RE = re.compile(r"\\(includegraphics|input)(?:\[[^\]]*\])?\{([^}\n]{1,240})\}")
_TEX_LABEL_RE = re.compile(r"\\label\{([^}\n]{1,120})\}")
_TEX_REF_RE = re.compile(r"\\(?:ref|eqref|autoref)\{([^}\n]{1,120})\}")
_TEX_ENV_RE = re.compile(r"\\(begin|end)\{([A-Za-z0-9*]+)\}")


def _strip_tex_comment(line: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(line):
        if line[i] == "\\" and i + 1 < len(line):
            out.append(line[i : i + 2]); i += 2; continue
        if line[i] == "%":
            break
        out.append(line[i]); i += 1
    return "".join(out)


_VERBATIM_TEX_ENVS = frozenset({"verbatim", "verbatim*", "lstlisting", "minted", "comment"})
_URI_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]{1,31}:")
_MD_OPT_TITLE_RE = re.compile(r"""\s+(?:"[^"]*"|'[^']*')\s*$""")


def _mask_escaped_dollars(line: str) -> str:
    return re.sub(r"(?<!\\)((?:\\\\)*)\\\$", r"\1  ", line)


def _check_local_target_exists(base_dir: Path, raw_target: str, is_tex_cmd: str = "") -> bool:
    stripped = raw_target.strip()
    is_angle = stripped.startswith("<") and stripped.endswith(">")
    t = stripped[1:-1].strip() if is_angle else stripped
    if not t:
        return True
    if t.startswith("#") or (_URI_SCHEME_RE.match(t) and not re.match(r"^[a-zA-Z]:[/\\]", t)):
        return True
    if t.startswith(("/", "\\\\", "//")) or re.match(r"^[a-zA-Z]:[/\\]", t):
        return False
    if "{" in t and "}" in t:
        return True
    if not is_angle and not is_tex_cmd and " " in t:
        t = _MD_OPT_TITLE_RE.sub("", t).strip()
    cleaned = unquote(t.split("#", 1)[0].split("?", 1)[0]).strip()
    if not cleaned:
        return True
    if any(ch in cleaned for ch in ("*", "<", ">", "\x00")):
        return False
    cand = base_dir / cleaned
    if cand.exists():
        return True
    if is_tex_cmd == "input" and not cand.suffix and cand.with_suffix(".tex").exists():
        return True
    if is_tex_cmd == "includegraphics" and not cand.suffix:
        if any(cand.with_suffix(ext).exists() for ext in (".png", ".jpg", ".jpeg", ".pdf", ".svg", ".eps")):
            return True
    return False


def _analyze_markup_structure(path: Path | None, text: str, ext: str) -> list[dict]:
    """Detects unclosed code fences/math/LaTeX envs, orphan refs, and broken local links."""
    findings: list[dict] = []
    lines = text.splitlines()
    is_tex, is_md = (ext == ".tex"), (ext in (".md", ".rmd"))
    base_dir = path.parent if path is not None else None
    in_fence, in_comment, fence_char, fence_len, fence_line = False, False, "", 0, 0
    math_count, last_math_line = 0, 0
    labels: set[str] = set()
    refs: list[tuple[int, str]] = []
    env_stack: list[tuple[int, str]] = []
    verbatim_env = ""
    has_tex_markers = is_tex or ("\\label{" in text or "\\begin{" in text or "$$" in text)

    for ln_no, raw_line in enumerate(lines, start=1):
        if is_md:
            line = style_detect.strip_zero_width(raw_line)
            if in_comment:
                end_c = line.find("-->")
                if end_c == -1:
                    continue
                in_comment = False
                line = line[end_c + 3 :]
            s = line.strip()
            m_f = re.match(r"^(`{3,}|~{3,})(.*)$", s)
            if m_f and not (m_f.group(1)[0] == "`" and "`" in m_f.group(2)):
                f_tok, f_rest = m_f.group(1), m_f.group(2)
                if not in_fence:
                    in_fence, fence_char, fence_len, fence_line = True, f_tok[0], len(f_tok), ln_no
                    continue
                if f_tok[0] == fence_char and len(f_tok) >= fence_len and not f_rest.strip():
                    in_fence = False
                    continue
            if in_fence:
                continue
            line = re.sub(r"<!--.*?-->", " ", line)
            if "<!--" in line:
                line = line.split("<!--", 1)[0]
                in_comment = True
            scrub_inline, _ = style_detect._strip_inline_code(line)
            scrub_esc = _mask_escaped_dollars(scrub_inline)
            hits_dd = scrub_esc.count("$$")
            if hits_dd:
                math_count += hits_dd
                last_math_line = ln_no
            if base_dir is not None:
                for ml in _MD_LINK_VALID_RE.finditer(scrub_inline):
                    tgt = ml.group(1)
                    if not _check_local_target_exists(base_dir, tgt):
                        findings.append({"category": "markup_broken_link", "rule": f"Broken local link/image target: {tgt[:80]}", "location": f"line {ln_no}", "snippet": raw_line.strip()[:140]})
            if has_tex_markers:
                for mlb in _TEX_LABEL_RE.finditer(scrub_inline):
                    labels.add(mlb.group(1).strip())
                for mrf in _TEX_REF_RE.finditer(scrub_inline):
                    refs.append((ln_no, mrf.group(1).strip()))
        elif is_tex:
            pos = 0
            while pos < len(raw_line):
                if verbatim_env:
                    end_m = re.search(rf"\\end\{{{re.escape(verbatim_env)}\}}", raw_line[pos:])
                    if not end_m:
                        break
                    if env_stack and env_stack[-1][1] == verbatim_env:
                        env_stack.pop()
                    verbatim_env = ""
                    pos += end_m.end()
                    continue
                seg = _strip_tex_comment(raw_line[pos:])
                if not seg:
                    break
                # Stop before any verbatim \begin so trailing text after \end is processed on raw_line.
                next_verb = None
                for me_v in _TEX_ENV_RE.finditer(seg):
                    if me_v.group(1) == "begin" and me_v.group(2) in _VERBATIM_TEX_ENVS:
                        next_verb = me_v
                        break
                chunk = seg[: next_verb.start()] if next_verb else seg
                scrub_esc = _mask_escaped_dollars(chunk)
                hits_dd = scrub_esc.count("$$")
                if hits_dd:
                    math_count += hits_dd
                    last_math_line = ln_no
                if base_dir is not None:
                    for mi in _TEX_INPUT_RE.finditer(chunk):
                        cmd, tgt = mi.group(1), mi.group(2)
                        if not _check_local_target_exists(base_dir, tgt, is_tex_cmd=cmd):
                            findings.append({"category": "markup_broken_link", "rule": f"Broken LaTeX \\{cmd} target: {tgt[:80]}", "location": f"line {ln_no}", "snippet": raw_line.strip()[:140]})
                for mlb in _TEX_LABEL_RE.finditer(chunk):
                    labels.add(mlb.group(1).strip())
                for mrf in _TEX_REF_RE.finditer(chunk):
                    refs.append((ln_no, mrf.group(1).strip()))
                for me in _TEX_ENV_RE.finditer(chunk):
                    kind, env_name = me.group(1), me.group(2)
                    if kind == "begin":
                        env_stack.append((ln_no, env_name))
                    elif not env_stack or env_stack[-1][1] != env_name:
                        findings.append({"category": "latex_unclosed_env", "rule": f"Mismatched \\end{{{env_name}}}", "location": f"line {ln_no}", "snippet": raw_line.strip()[:140]})
                    else:
                        env_stack.pop()
                if next_verb is None:
                    break
                env_stack.append((ln_no, next_verb.group(2)))
                verbatim_env = next_verb.group(2)
                pos += next_verb.end()

    if in_fence:
        findings.append({"category": "markup_unclosed_fence", "rule": f"Unclosed code fence ({fence_char * 3})", "location": f"line {fence_line}", "snippet": f"Opened at line {fence_line}"})
    if math_count % 2 == 1:
        findings.append({"category": "markup_unclosed_math", "rule": "Unclosed display math block ($$)", "location": f"line {last_math_line}", "snippet": f"Unmatched $$ at line {last_math_line}"})
    for ln_no, env_name in env_stack:
        findings.append({"category": "latex_unclosed_env", "rule": f"Unclosed LaTeX environment \\begin{{{env_name}}}", "location": f"line {ln_no}", "snippet": f"\\begin{{{env_name}}}"})
    for ln_no, ref_key in refs:
        if ref_key not in labels:
            findings.append({"category": "latex_orphan_ref", "rule": f"Orphan reference '\\ref{{{ref_key}}}' without matching \\label", "location": f"line {ln_no}", "snippet": ref_key})
    return findings


def validate_xlsx(path: Path, *, custom_hard_rules: list | None = None) -> dict:
    """Validates XLSX OOXML safety, empty sheets, cached formula errors, and text compliance."""
    findings: list[dict] = []
    text_blocks: list[tuple[str, str]] = []
    sheet_count = 0
    try:
        budget = [0]
        with zipfile.ZipFile(path, "r") as zf:
            _validate_zip_limits(zf)
            names = set(zf.namelist())
            if "xl/workbook.xml" not in names:
                raise UnverifiableFileError("Missing required xl/workbook.xml in XLSX package")
            wb_root = _safe_read_xml_member(zf, "xl/workbook.xml", budget=budget)
            s_ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
            r_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
            rels_map: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in names:
                rels_root = _safe_read_xml_member(zf, "xl/_rels/workbook.xml.rels", budget=budget)
                for rel in rels_root:
                    rid = rel.get("Id") or ""
                    tgt = rel.get("Target") or ""
                    r_type = (rel.get("Type") or "").lower()
                    t_mode = (rel.get("TargetMode") or "").lower()
                    if rid and tgt and "worksheet" in r_type and t_mode != "external":
                        rels_map[rid] = _resolve_rel_target("xl/workbook.xml", tgt)
            sheets: list[tuple[str, str]] = []
            for sh in wb_root.findall(f".//{s_ns}sheet"):
                s_name = sh.get("name") or "Sheet"
                rid = sh.get(f"{r_ns}id") or ""
                tgt = rels_map.get(rid, "")
                if tgt in names and not tgt.startswith(".."):
                    sheets.append((s_name, tgt))
            if not sheets:
                for n in sorted(n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)):
                    sheets.append((Path(n).stem, n))
            sheet_count = len(sheets)
            if sheet_count == 0:
                raise UnverifiableFileError("XLSX contains no worksheets")

            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                ss_root = _safe_read_xml_member(zf, "xl/sharedStrings.xml", budget=budget)
                for si in ss_root.findall(f".//{s_ns}si"):
                    shared.append("".join(t.text or "" for t in si.findall(f".//{s_ns}t")))

            for s_name, s_path in sheets:
                s_root = _safe_read_xml_member(zf, s_path, budget=budget)
                has_data = False
                for cell in s_root.findall(f".//{s_ns}c"):
                    c_ref = cell.get("r") or "?"
                    c_type = cell.get("t") or ""
                    v_el = cell.find(f"{s_ns}v")
                    f_el = cell.find(f"{s_ns}f")
                    is_el = cell.find(f"{s_ns}is")
                    v_txt = (v_el.text or "").strip() if v_el is not None else ""
                    f_txt = (f_el.text or "").strip() if f_el is not None else ""
                    is_txt = "".join(t.text or "" for t in is_el.findall(f".//{s_ns}t")).strip() if is_el is not None else ""
                    if v_txt or f_txt or is_txt:
                        has_data = True
                    if c_type == "e" or v_txt in _XLSX_ERROR_VALUES:
                        findings.append({"category": "xlsx_formula_error", "rule": f"Formula/cell error '{v_txt or 'ERROR'}'", "location": f"{s_name}!{c_ref}", "snippet": f"{s_name}!{c_ref}: {v_txt or c_type}"})
                    elif c_type == "s" and v_txt.isdigit():
                        idx = int(v_txt)
                        if 0 <= idx < len(shared):
                            s_val = shared[idx]
                            if s_val.strip() in _XLSX_ERROR_VALUES:
                                findings.append({"category": "xlsx_formula_error", "rule": f"Formula/cell error '{s_val.strip()}'", "location": f"{s_name}!{c_ref}", "snippet": f"{s_name}!{c_ref}: {s_val.strip()}"})
                            elif s_val.strip():
                                text_blocks.append((f"{s_name}!{c_ref}", s_val))
                    elif is_txt:
                        if is_txt in _XLSX_ERROR_VALUES:
                            findings.append({"category": "xlsx_formula_error", "rule": f"Formula/cell error '{is_txt}'", "location": f"{s_name}!{c_ref}", "snippet": f"{s_name}!{c_ref}: {is_txt}"})
                        else:
                            text_blocks.append((f"{s_name}!{c_ref}", is_txt))
                    elif c_type == "str" and v_txt:
                        text_blocks.append((f"{s_name}!{c_ref}", v_txt))
                if not has_data:
                    findings.append({"category": "xlsx_empty_sheet", "rule": f"Empty worksheet '{s_name}'", "location": s_name, "snippet": s_name})
    except _OOXML_ERRORS as exc:
        return {"file": str(path), "type": "xlsx", "profile": "academic", "ok": False, "status": "UNVERIFIABLE", "error": str(exc), "findings": []}

    findings.extend(analyze_text_blocks(text_blocks, custom_hard_rules=custom_hard_rules))
    return {"file": str(path), "type": "xlsx", "profile": "academic", "sheets": sheet_count, "ok": len(findings) == 0, "status": "PASS" if len(findings) == 0 else "FAIL", "findings": findings}


def _validate_ooxml_minimal(path: Path, ext: str) -> dict:
    kind = ext.lstrip(".")
    try:
        budget = [0]
        with zipfile.ZipFile(path, "r") as zf:
            _validate_zip_limits(zf)
            names = set(zf.namelist())
            if ext == ".docx":
                if "word/document.xml" not in names:
                    raise UnverifiableFileError("Missing required word/document.xml in DOCX package")
                targets = ["word/document.xml"]
                targets.extend(sorted(n for n in names if re.match(r"word/(?:header|footer)\d*\.xml$", n)))
            elif ext == ".xlsx":
                if "xl/workbook.xml" not in names:
                    raise UnverifiableFileError("Missing required xl/workbook.xml in XLSX package")
                targets = ["xl/workbook.xml"]
                sheets: list[str] = []
                if "xl/_rels/workbook.xml.rels" in names:
                    rels_root = _safe_read_xml_member(zf, "xl/_rels/workbook.xml.rels", budget=budget)
                    for rel in rels_root:
                        if "worksheet" in (rel.get("Type") or "").lower():
                            cand = _resolve_rel_target("xl/workbook.xml", rel.get("Target") or "")
                            if cand in names and not cand.startswith(".."):
                                sheets.append(cand)
                if not sheets:
                    sheets = sorted(n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
                if not sheets:
                    raise UnverifiableFileError("XLSX contains no worksheets")
                targets.extend(sheets)
                if "xl/sharedStrings.xml" in names:
                    targets.append("xl/sharedStrings.xml")
            else:
                targets = sorted(
                    [n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)],
                    key=lambda x: int(re.search(r"(\d+)", x).group(1)),
                )
                if not targets:
                    raise UnverifiableFileError("PPTX contains no slides")
            for member in targets:
                _safe_read_xml_member(zf, member, budget=budget)
    except _OOXML_ERRORS as exc:
        return {
            "file": str(path),
            "type": kind,
            "profile": "minimal",
            "ok": False,
            "status": "UNVERIFIABLE",
            "error": str(exc),
            "findings": [],
        }
    return {
        "file": str(path),
        "type": kind,
        "profile": "minimal",
        "ok": True,
        "status": "PASS",
        "findings": [],
    }


def _apply_detect_result(
    res: dict,
    blocks: list[tuple[str, str]],
    *,
    file_ext: str,
    lang: str,
    register: str,
    min_score: float | None,
    style_profile: dict | None,
    custom_slop_tics: list | None,
    explain: bool = False,
) -> dict:
    det = style_detect.analyze_prose(
        blocks, lang=lang, register=register, file_ext=file_ext,
        style_profile=style_profile, custom_slop_tics=custom_slop_tics,
        explain=explain,
    )
    res["detect"] = det
    if min_score is not None:
        ms = float(min_score)
        if not math.isfinite(ms):
            raise ValueError(f"min_score must be a finite number; got {min_score!r}")
        if not det.get("insufficient_text") and det.get("score") is not None and float(det["score"]) < ms:
            res["ok"] = False
            res["status"] = "FAIL"
    return res


def validate_file(
    path_str: str,
    profile: str = "academic",
    *,
    detect: bool = False,
    lang: str = "auto",
    register: str = "auto",
    min_score: float | None = None,
    style_profile: dict | None = None,
    custom_rules: tuple[list, list] | None = None,
    explain: bool = False,
) -> dict:
    prof = str(profile or "academic").strip().lower()
    if prof not in VALIDATOR_PROFILES:
        raise ValueError(f"Invalid validator profile {profile!r}; expected one of {VALIDATOR_PROFILES}")
    if prof == "none":
        return {"file": path_str, "ok": True, "status": "SKIPPED", "findings": [], "profile": "none"}

    p = Path(path_str)
    if not p.exists():
        return {"file": path_str, "ok": False, "error": "File not found", "findings": [], "profile": prof}
    ext = p.suffix.lower()
    if prof == "minimal":
        if ext in (".docx", ".pptx", ".xlsx"):
            return _validate_ooxml_minimal(p, ext)
        try:
            with p.open("rb") as fh:
                fh.read(1)
        except OSError as exc:
            return {"file": str(p), "type": ext.lstrip(".") or "txt", "profile": "minimal", "ok": False, "status": "UNVERIFIABLE", "error": str(exc), "findings": []}
        return {"file": str(p), "type": ext.lstrip(".") or "txt", "profile": "minimal", "ok": True, "status": "PASS", "findings": []}

    hard_custom, slop_custom = custom_rules if custom_rules is not None else (None, None)
    if ext == ".pptx":
        res = validate_pptx(p, custom_hard_rules=hard_custom, collect_prose=detect)
        prose_blocks = res.pop("_prose_blocks", [])
        if detect and res.get("status") != "UNVERIFIABLE":
            _apply_detect_result(res, prose_blocks, file_ext=ext, lang=lang, register=register, min_score=min_score, style_profile=style_profile, custom_slop_tics=slop_custom, explain=explain)
        return res
    if ext == ".xlsx":
        return validate_xlsx(p, custom_hard_rules=hard_custom)
    if ext == ".java":
        res = validate_java(path=p)
        res["profile"] = "academic"
        return res
    if ext == ".docx":
        try:
            blocks, struct_findings = _extract_docx_blocks_and_structure(p)
        except _OOXML_ERRORS as exc:
            return {
                "file": str(p),
                "type": "docx",
                "profile": "academic",
                "ok": False,
                "status": "UNVERIFIABLE",
                "error": str(exc),
                "findings": [],
            }
        f = analyze_text_blocks(blocks, custom_hard_rules=hard_custom) + struct_findings
        res = {
            "file": str(p),
            "type": "docx",
            "profile": "academic",
            "blocks": len(blocks),
            "ok": len(f) == 0,
            "status": "PASS" if len(f) == 0 else "FAIL",
            "findings": f,
        }
        if detect:
            _apply_detect_result(res, blocks, file_ext=ext, lang=lang, register=register, min_score=min_score, style_profile=style_profile, custom_slop_tics=slop_custom, explain=explain)
        return res
    text = p.read_text(encoding="utf-8", errors="replace")
    blocks = [(f"line {i}", l) for i, l in enumerate(text.splitlines(), start=1)]
    non_empty = [(loc, l) for loc, l in blocks if l.strip()]
    f = analyze_text_blocks(non_empty, custom_hard_rules=hard_custom)
    if ext in (".md", ".rmd", ".tex"):
        f.extend(_analyze_markup_structure(p, text, ext))
    res = {
        "file": str(p),
        "type": ext.lstrip(".") or "txt",
        "profile": "academic",
        "ok": len(f) == 0,
        "status": "PASS" if len(f) == 0 else "FAIL",
        "findings": f,
    }
    if detect:
        _apply_detect_result(res, blocks, file_ext=ext, lang=lang, register=register, min_score=min_score, style_profile=style_profile, custom_slop_tics=slop_custom, explain=explain)
    return res


def _print_detect_summary(res: dict, max_hints: int) -> None:
    d = res.get("detect")
    if not d:
        return
    if d.get("insufficient_text"):
        print(f"[DETECT] INSUFFICIENT_TEXT | lang={d['detected_lang']} | register={d['register']} | words={d['words_analyzed']}")
        return
    mattr_s = f"{d['mattr']:.3f}" if d.get("mattr") is not None else "n/a"
    print(
        f"[DETECT] Score: {d['score']}/100 ({d['level']}) | lang={d['detected_lang']} | "
        f"register={d['register']} | words={d['words_analyzed']} | sent_cv={d['sentence_cv']} | "
        f"para_cv={d['paragraph_cv']} | mattr={mattr_s} | tics/100w={d['tics_per_100w']}"
    )
    if d.get("voice_drift"):
        vd = d["voice_drift"]
        print(f"[VOICE] Match: {vd['match_score']}/100 | deviations={len(vd['deviations'])}")
        for dev in vd["deviations"][: (max_hints if max_hints > 0 else len(vd["deviations"]))]:
            print(f"  - [{dev['metric']}] actual={dev['actual']} baseline={dev['baseline']} (delta={dev['delta']:+}): {dev['note']}")
    hits = d.get("slop_findings") or []
    shown = hits if max_hints == 0 else hits[:max_hints]
    for item in shown:
        print(f"  - [{item['type']}] {item['rule']} ({item['location']}) -> '{item['match']}' | Hint: {item['hint']}")
    if max_hints > 0 and len(hits) > max_hints:
        print(f"  ... ({len(hits) - max_hints} more hints; pass --max-hints 0 to show all)")
    exp = d.get("explain")
    if exp:
        sc = exp["score_components"]
        print(
            f"[EXPLAIN] tics={sc['tics']}/{sc['tics_max']} (w={sc['weighted_tics_total']}) | "
            f"burstiness={sc['burstiness']}/{sc['burstiness_max']} (target_cv={sc['target_cv']}) | "
            f"trigrams={sc['trigrams']}/{sc['trigrams_max']} | mattr={sc['mattr']}/{sc['mattr_max']} (target={sc['mattr_target']})"
        )
        ext_r = exp.get("rhythm_extremes")
        if ext_r:
            print(f"  Shortest ({ext_r['shortest_sentence']['words']}w): {ext_r['shortest_sentence']['text']}")
            print(f"  Longest ({ext_r['longest_sentence']['words']}w): {ext_r['longest_sentence']['text']}")
        pen = exp.get("penalties") or []
        for p_item in (pen if max_hints == 0 else pen[:max_hints]):
            print(f"  - [-{p_item['points_lost_est']} pts] [{p_item['type']}] ({p_item['location']}) match='{p_item['match']}' | sentence: {p_item['sentence']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Project Mnemosine Style Compliance Validator (v0.5.0)")
    parser.add_argument("path", nargs="?", help="File path (.docx, .pptx, .java, .md, .txt)")
    parser.add_argument("--text", help="Inline text to scan for style compliance")
    parser.add_argument("--java-text", help="Inline Java code to validate Allman style")
    parser.add_argument("--profile", choices=VALIDATOR_PROFILES, default="academic", help="Validation preset (default: academic)")
    parser.add_argument("--detect", action="store_true", help="Run bilingual anti-slop, burstiness, and rhythm analysis")
    parser.add_argument("--lang", choices=style_detect.VALID_LANGS, default="auto", help="Language for --detect (default: auto)")
    parser.add_argument("--register", choices=style_detect.VALID_REGISTERS, default="auto", help="Register preset for --detect (default: auto)")
    parser.add_argument("--min-score", type=float, default=None, help="Fail when --detect score is below this threshold")
    parser.add_argument("--style-profile", help="Path to a voice baseline JSON built with --build-style-profile")
    parser.add_argument("--build-style-profile", help="Sample file or directory to build a statistical voice profile")
    parser.add_argument("--out", help="Output JSON path for --build-style-profile")
    parser.add_argument("--custom-rules", help="Path to custom hard_rules/slop_tics JSON file")
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"), help="Compare two drafts with --detect metrics")
    parser.add_argument("--max-hints", type=int, default=5, help="Max detect hints printed (0 = all)")
    parser.add_argument("--explain", action="store_true", help="Show score breakdown and exact offending sentences")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    try:
        active_cfg = None
        if args.build_style_profile or args.style_profile or args.custom_rules:
            try:
                from mnemosine.config import load_config

                active_cfg = load_config()
            except Exception as cfg_exc:
                if os.environ.get("MNEMOSINE_CONFIG") or (Path.cwd() / "mnemosine.config.json").exists():
                    raise ValueError(f"Failed to load config for personal-path check (fail-closed): {cfg_exc}") from None
                active_cfg = None
        if args.build_style_profile:
            prof = style_detect.build_style_profile([Path(args.build_style_profile)], cfg=active_cfg)
            payload = json.dumps(prof, ensure_ascii=False, indent=2) + "\n"
            if args.out:
                fsio.atomic_write_text(Path(args.out), payload)
                print(f"[OK] Wrote style profile: {args.out} ({prof['sample_count']} samples, {prof['total_words']} words)")
            else:
                print(payload, end="")
            sys.exit(0)

        loaded_profile = style_detect.load_style_profile(Path(args.style_profile), cfg=active_cfg) if args.style_profile else None
        loaded_rules = style_detect.load_custom_rules(Path(args.custom_rules), cfg=active_cfg) if args.custom_rules else None

        if args.compare:
            b_path, a_path = args.compare
            if not Path(b_path).exists() or not Path(a_path).exists():
                raise FileNotFoundError(f"Compare target missing: {b_path if not Path(b_path).exists() else a_path}")
            r_b = validate_file(b_path, profile=args.profile, detect=True, lang=args.lang, register=args.register, style_profile=loaded_profile, custom_rules=loaded_rules)
            r_a = validate_file(a_path, profile=args.profile, detect=True, lang=args.lang, register=args.register, min_score=args.min_score, style_profile=loaded_profile, custom_rules=loaded_rules)
            if r_b.get("status") == "UNVERIFIABLE" or r_a.get("status") == "UNVERIFIABLE":
                raise ValueError("Cannot compare unverifiable OOXML file.")
            delta = style_detect.compare_detect_results(r_b.get("detect") or {}, r_a.get("detect") or {})
            out = {"before": r_b, "after": r_a, "compare": delta}
            if args.json:
                print(json.dumps(out, ensure_ascii=False, indent=2))
            else:
                print(f"[COMPARE] {delta['verdict']} | score_delta={delta['score_delta']} | cv_delta={delta['cv_delta']} | mattr_delta={delta['mattr_delta']} | tics_delta={delta['tics_delta']}")
                if delta["resolved_types"]:
                    print(f"  Resolved: {', '.join(delta['resolved_types'])}")
                if delta["introduced_types"]:
                    print(f"  Introduced: {', '.join(delta['introduced_types'])}")
            sys.exit(0 if (r_a.get("ok") and delta["verdict"] != "REGRESSED") else 1)

        if args.text is not None:
            if args.profile == "none":
                res = {"file": "<inline>", "type": "text", "profile": "none", "ok": True, "status": "SKIPPED", "findings": []}
            elif args.profile == "minimal":
                res = {"file": "<inline>", "type": "text", "profile": "minimal", "ok": True, "status": "PASS", "findings": []}
            else:
                blocks = [(f"line {i}", l) for i, l in enumerate(args.text.splitlines(), start=1)]
                non_empty = [(loc, l) for loc, l in blocks if l.strip()]
                hard_c, slop_c = loaded_rules if loaded_rules is not None else (None, None)
                f = analyze_text_blocks(non_empty, custom_hard_rules=hard_c)
                res = {"file": "<inline>", "type": "text", "profile": "academic", "ok": len(f) == 0, "status": "PASS" if len(f) == 0 else "FAIL", "findings": f}
                if args.detect:
                    _apply_detect_result(res, blocks, file_ext=".md", lang=args.lang, register=args.register, min_score=args.min_score, style_profile=loaded_profile, custom_slop_tics=slop_c, explain=args.explain)
        elif args.java_text is not None:
            if args.profile == "none":
                res = {"file": "<inline>", "type": "java", "profile": "none", "ok": True, "status": "SKIPPED", "findings": []}
            elif args.profile == "minimal":
                res = {"file": "<inline>", "type": "java", "profile": "minimal", "ok": True, "status": "PASS", "findings": []}
            else:
                res = validate_java(code=args.java_text)
                res["profile"] = "academic"
        elif args.path:
            res = validate_file(
                args.path, profile=args.profile, detect=args.detect,
                lang=args.lang, register=args.register, min_score=args.min_score,
                style_profile=loaded_profile, custom_rules=loaded_rules,
                explain=args.explain,
            )
        else:
            parser.error("Provide a file path, --text, --java-text, --compare, or --build-style-profile")
            return
    except (PermissionError, ValueError, FileNotFoundError, json.JSONDecodeError, OSError) as exc:
        sys.stderr.write(f"[mnemosine-validator] {exc}\n")
        sys.exit(2)

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        status = res.get("status") or ("PASS" if res.get("ok") else "FAIL")
        print(f"[{status}] {res.get('file')} ({res.get('type')}) - Findings: {len(res.get('findings', []))}")
        for item in res.get("findings", []):
            print(f"  - [{item['category']}] {item['rule']} ({item['location']}): {item['snippet']}")
        if args.detect:
            _print_detect_summary(res, max(0, int(args.max_hints)))

    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
