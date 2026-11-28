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
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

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


def _extract_docx_blocks(path: Path) -> list[tuple[str, str]]:
    blocks = []
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        targets: list[tuple[str, str]] = []
        if "word/document.xml" in names:
            targets.append(("word/document.xml", "paragraph"))
        for h_name in sorted(n for n in names if re.match(r"word/header\d*\.xml$", n)):
            targets.append((h_name, f"{Path(h_name).stem} p"))
        for f_name in sorted(n for n in names if re.match(r"word/footer\d*\.xml$", n)):
            targets.append((f_name, f"{Path(f_name).stem} p"))

        for xml_name, prefix in targets:
            root = ET.fromstring(zf.read(xml_name))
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


def validate_pptx(path: Path, min_pt: float = 16.0) -> dict:
    findings = []
    text_blocks = []
    sizes_seen = []
    inherited_runs = 0
    slides_count = 0

    with zipfile.ZipFile(path, "r") as zf:
        slide_files = sorted(
            [n for n in zf.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)],
            key=lambda x: int(re.search(r"(\d+)", x).group(1)),
        )
        slides_count = len(slide_files)
        ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
        for sname in slide_files:
            snum = int(re.search(r"(\d+)", sname).group(1))
            root = ET.fromstring(zf.read(sname))
            for p_idx, p in enumerate(root.findall(".//a:p", ns), start=1):
                ppr = p.find("a:pPr", ns)
                def_sz = None
                if ppr is not None:
                    dr = ppr.find("a:defRPr", ns)
                    if dr is not None and dr.get("sz"):
                        def_sz = int(dr.get("sz")) / 100.0
                parts = []
                for r in p.findall("a:r", ns):
                    t_el = r.find("a:t", ns)
                    t_val = (t_el.text or "") if t_el is not None else ""
                    if not t_val.strip():
                        continue
                    parts.append(t_val)
                    rpr = r.find("a:rPr", ns)
                    sz_val = def_sz
                    if rpr is not None and rpr.get("sz"):
                        sz_val = int(rpr.get("sz")) / 100.0
                    if sz_val is None:
                        inherited_runs += 1
                    else:
                        sizes_seen.append(sz_val)
                        if sz_val < min_pt and len(t_val.strip()) > 15:
                            findings.append(
                                {
                                    "category": "pptx_readability",
                                    "rule": f"Text smaller than {min_pt:.0f} pt ({sz_val:.1f} pt)",
                                    "location": f"slide {snum}, p {p_idx}",
                                    "snippet": t_val.strip()[:120],
                                }
                            )
                joined = "".join(parts).strip()
                if joined:
                    text_blocks.append((f"slide {snum}", joined))

    findings.extend(analyze_text_blocks(text_blocks))
    return {
        "file": str(path),
        "type": "pptx",
        "slides": slides_count,
        "min_pt": min(sizes_seen) if sizes_seen else None,
        "max_pt": max(sizes_seen) if sizes_seen else None,
        "inherited_runs_count": inherited_runs,
        "ok": len(findings) == 0,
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


def validate_file(path_str: str) -> dict:
    p = Path(path_str)
    if not p.exists():
        return {"file": path_str, "ok": False, "error": "File not found", "findings": []}
    ext = p.suffix.lower()
    if ext == ".pptx":
        return validate_pptx(p)
    if ext == ".java":
        return validate_java(path=p)
    if ext == ".docx":
        blocks = _extract_docx_blocks(p)
        f = analyze_text_blocks(blocks)
        return {"file": str(p), "type": "docx", "blocks": len(blocks), "ok": len(f) == 0, "findings": f}
    text = p.read_text(encoding="utf-8", errors="replace")
    blocks = [(f"line {i}", l) for i, l in enumerate(text.splitlines(), start=1) if l.strip()]
    f = analyze_text_blocks(blocks)
    return {"file": str(p), "type": ext.lstrip(".") or "txt", "ok": len(f) == 0, "findings": f}


def main() -> None:
    parser = argparse.ArgumentParser(description="Project Mnemosine Style Compliance Validator (V4.1)")
    parser.add_argument("path", nargs="?", help="File path (.docx, .pptx, .java, .md, .txt)")
    parser.add_argument("--text", help="Inline text to scan for style compliance")
    parser.add_argument("--java-text", help="Inline Java code to validate Allman style")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if args.text is not None:
        blocks = [(f"line {i}", l) for i, l in enumerate(args.text.splitlines(), start=1) if l.strip()]
        f = analyze_text_blocks(blocks)
        res = {"file": "<inline>", "type": "text", "ok": len(f) == 0, "findings": f}
    elif args.java_text is not None:
        res = validate_java(code=args.java_text)
    elif args.path:
        res = validate_file(args.path)
    else:
        parser.error("Provide a file path, --text, or --java-text")
        return

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if res.get("ok") else "FAIL"
        print(f"[{status}] {res.get('file')} ({res.get('type')}) - Findings: {len(res.get('findings', []))}")
        for item in res.get("findings", []):
            print(f"  - [{item['category']}] {item['rule']} ({item['location']}): {item['snippet']}")

    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
