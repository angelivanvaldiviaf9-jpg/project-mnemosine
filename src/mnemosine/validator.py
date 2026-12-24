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
import posixpath
import re
import sys
import zipfile
import zlib
import xml.etree.ElementTree as ET
from pathlib import Path

VALIDATOR_PROFILES = ("none", "minimal", "academic")

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F6FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA70-\U0001FAFF"
    "\u2600-\u26FF"
    "\u2700-\u27BF"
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
_UNSAFE_XML_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.I)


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


_UNSAFE_XML_TEXT_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.I)


def _decode_xml_for_safety_scan(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return raw.decode("utf-32", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    if b"\x00" in raw[:64]:
        # UTF-16/UTF-32 without BOM: try UTF-16LE/BE before falling back to UTF-8
        for enc in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
            try:
                dec = raw.decode(enc)
                if "<" in dec:
                    return dec
            except UnicodeDecodeError:
                continue
    return raw.decode("utf-8", errors="replace")


def _safe_read_xml_member(zf: zipfile.ZipFile, member_name: str) -> ET.Element:
    norm_name = posixpath.normpath(member_name.replace("\\", "/")).lstrip("/")
    if not norm_name or norm_name.startswith("..") or "/../" in f"/{norm_name}/":
        raise UnverifiableFileError(f"Unsafe ZIP member path: {member_name}")
    with zf.open(norm_name, "r") as fh:
        raw = fh.read(MAX_XML_MEMBER_BYTES + 1)
    if len(raw) > MAX_XML_MEMBER_BYTES:
        raise UnverifiableFileError(f"XML member decompressed beyond {MAX_XML_MEMBER_BYTES} bytes: {norm_name}")
    decoded = _decode_xml_for_safety_scan(raw)
    if _UNSAFE_XML_TEXT_RE.search(decoded):
        raise UnverifiableFileError(f"Unsafe XML declaration (DOCTYPE/ENTITY) in {norm_name}")
    return ET.fromstring(raw)


def _extract_docx_blocks(path: Path) -> list[tuple[str, str]]:
    blocks = []
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    with zipfile.ZipFile(path, "r") as zf:
        _validate_zip_limits(zf)
        names = set(zf.namelist())
        if "word/document.xml" not in names:
            raise UnverifiableFileError("Missing required word/document.xml in DOCX package")
        targets: list[tuple[str, str]] = [("word/document.xml", "paragraph")]
        for h_name in sorted(n for n in names if re.match(r"word/header\d*\.xml$", n)):
            targets.append((h_name, f"{Path(h_name).stem} p"))
        for f_name in sorted(n for n in names if re.match(r"word/footer\d*\.xml$", n)):
            targets.append((f_name, f"{Path(f_name).stem} p"))

        for xml_name, prefix in targets:
            root = _safe_read_xml_member(zf, xml_name)
            for idx, p in enumerate(root.findall(".//w:p", ns), start=1):
                txt = "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
                if txt:
                    blocks.append((f"{prefix} {idx}", txt))
    return blocks


def analyze_text_blocks(blocks: list[tuple[str, str]]) -> list[dict]:
    findings = []
    for location, text in blocks:
        for cat, desc, regex in BLACKLIST_PATTERNS:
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
    if target.startswith("/"):
        return posixpath.normpath(target.lstrip("/"))
    base_dir = posixpath.dirname(base_part)
    return posixpath.normpath(posixpath.join(base_dir, target)).lstrip("/")


def _load_slide_inheritance(
    zf: zipfile.ZipFile,
    slide_name: str,
    ns: dict[str, str],
    layout_cache: dict[str, tuple[dict, str | None]] | None = None,
    master_cache: dict[str, dict] | None = None,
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
        rels_root = _safe_read_xml_member(zf, rels_name)
    except (UnverifiableFileError, ET.ParseError, KeyError):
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
            layout_root = _safe_read_xml_member(zf, layout_path)
        except (UnverifiableFileError, ET.ParseError, KeyError):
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
                lrels_root = _safe_read_xml_member(zf, layout_rels)
                for rel in lrels_root:
                    if "slidemaster" in (rel.get("Type") or "").lower():
                        cand = _resolve_rel_target(layout_path, rel.get("Target") or "")
                        if cand in names and not cand.startswith(".."):
                            master_path = cand
                        break
            except (UnverifiableFileError, ET.ParseError, KeyError):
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
        master_root = _safe_read_xml_member(zf, master_path)
    except (UnverifiableFileError, ET.ParseError, KeyError):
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


def validate_pptx(path: Path, min_pt: float = 16.0) -> dict:
    findings = []
    text_blocks = []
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
            for sname in slide_files:
                snum = int(re.search(r"(\d+)", sname).group(1))
                root = _safe_read_xml_member(zf, sname)
                inheritance = _load_slide_inheritance(zf, sname, ns, layout_cache, master_cache)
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

    findings.extend(analyze_text_blocks(text_blocks))
    return {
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


def _validate_ooxml_minimal(path: Path, ext: str) -> dict:
    kind = ext.lstrip(".")
    try:
        with zipfile.ZipFile(path, "r") as zf:
            _validate_zip_limits(zf)
            names = set(zf.namelist())
            if ext == ".docx":
                if "word/document.xml" not in names:
                    raise UnverifiableFileError("Missing required word/document.xml in DOCX package")
                targets = ["word/document.xml"]
                targets.extend(sorted(n for n in names if re.match(r"word/(?:header|footer)\d*\.xml$", n)))
            else:
                targets = sorted(
                    [n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)],
                    key=lambda x: int(re.search(r"(\d+)", x).group(1)),
                )
                if not targets:
                    raise UnverifiableFileError("PPTX contains no slides")
            for member in targets:
                _safe_read_xml_member(zf, member)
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


def validate_file(path_str: str, profile: str = "academic") -> dict:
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
        if ext in (".docx", ".pptx"):
            return _validate_ooxml_minimal(p, ext)
        try:
            with p.open("rb") as fh:
                fh.read(1)
        except OSError as exc:
            return {"file": str(p), "type": ext.lstrip(".") or "txt", "profile": "minimal", "ok": False, "status": "UNVERIFIABLE", "error": str(exc), "findings": []}
        return {"file": str(p), "type": ext.lstrip(".") or "txt", "profile": "minimal", "ok": True, "status": "PASS", "findings": []}

    if ext == ".pptx":
        return validate_pptx(p)
    if ext == ".java":
        res = validate_java(path=p)
        res["profile"] = "academic"
        return res
    if ext == ".docx":
        try:
            blocks = _extract_docx_blocks(p)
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
        f = analyze_text_blocks(blocks)
        return {
            "file": str(p),
            "type": "docx",
            "profile": "academic",
            "blocks": len(blocks),
            "ok": len(f) == 0,
            "status": "PASS" if len(f) == 0 else "FAIL",
            "findings": f,
        }
    text = p.read_text(encoding="utf-8", errors="replace")
    blocks = [(f"line {i}", l) for i, l in enumerate(text.splitlines(), start=1) if l.strip()]
    f = analyze_text_blocks(blocks)
    return {
        "file": str(p),
        "type": ext.lstrip(".") or "txt",
        "profile": "academic",
        "ok": len(f) == 0,
        "status": "PASS" if len(f) == 0 else "FAIL",
        "findings": f,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Project Mnemosine Style Compliance Validator (V4.1)")
    parser.add_argument("path", nargs="?", help="File path (.docx, .pptx, .java, .md, .txt)")
    parser.add_argument("--text", help="Inline text to scan for style compliance")
    parser.add_argument("--java-text", help="Inline Java code to validate Allman style")
    parser.add_argument("--profile", choices=VALIDATOR_PROFILES, default="academic", help="Validation preset (default: academic)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if args.text is not None:
        if args.profile == "none":
            res = {"file": "<inline>", "type": "text", "profile": "none", "ok": True, "status": "SKIPPED", "findings": []}
        elif args.profile == "minimal":
            res = {"file": "<inline>", "type": "text", "profile": "minimal", "ok": True, "status": "PASS", "findings": []}
        else:
            blocks = [(f"line {i}", l) for i, l in enumerate(args.text.splitlines(), start=1) if l.strip()]
            f = analyze_text_blocks(blocks)
            res = {"file": "<inline>", "type": "text", "profile": "academic", "ok": len(f) == 0, "findings": f}
    elif args.java_text is not None:
        if args.profile == "none":
            res = {"file": "<inline>", "type": "java", "profile": "none", "ok": True, "status": "SKIPPED", "findings": []}
        elif args.profile == "minimal":
            res = {"file": "<inline>", "type": "java", "profile": "minimal", "ok": True, "status": "PASS", "findings": []}
        else:
            res = validate_java(code=args.java_text)
            res["profile"] = "academic"
    elif args.path:
        res = validate_file(args.path, profile=args.profile)
    else:
        parser.error("Provide a file path, --text, or --java-text")
        return

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        status = res.get("status") or ("PASS" if res.get("ok") else "FAIL")
        print(f"[{status}] {res.get('file')} ({res.get('type')}) - Findings: {len(res.get('findings', []))}")
        for item in res.get("findings", []):
            print(f"  - [{item['category']}] {item['rule']} ({item['location']}): {item['snippet']}")

    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
