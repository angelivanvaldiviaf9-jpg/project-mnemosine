"""Bilingual (EN/ES) deterministic anti-slop, rhythm, and stylometry analyzer."""

from collections import Counter
import functools
import json
import math
import os
from pathlib import Path
import re
import unicodedata

from mnemosine import security

VALID_LANGS = ("auto", "en", "es")
VALID_REGISTERS = ("auto", "academic", "technical", "informal")

REGISTER_PROFILES: dict[str, dict[str, float | int]] = {
    "academic": {"tic_scale": 1.0, "target_cv": 0.38, "min_para_cv": 0.16, "trigram_min": 3, "mattr_target": 0.68, "semicolon_min": 3, "triad_min": 3, "natural_min": 85.0, "review_min": 70.0},
    "technical": {"tic_scale": 0.65, "target_cv": 0.25, "min_para_cv": 0.0, "trigram_min": 5, "mattr_target": 0.55, "semicolon_min": 4, "triad_min": 5, "natural_min": 80.0, "review_min": 65.0},
    "informal": {"tic_scale": 0.85, "target_cv": 0.30, "min_para_cv": 0.12, "trigram_min": 3, "mattr_target": 0.62, "semicolon_min": 3, "triad_min": 3, "natural_min": 82.0, "review_min": 68.0},
}

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff\u00ad\u034f\ufe0e\ufe0f]")
_WORD_RE = re.compile(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9]+")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_TOC_DOTS_RE = re.compile(r"\.{3,}\s*\d+\s*$")
_MD_LINK_RE = re.compile(r"\[([^\]\n]{1,200})\]\((?:https?://|/|#)[^)\n]{1,400}\)")
_URL_RE = re.compile(r"https?://\S{1,400}")
_CLI_PATH_RE = re.compile(
    r"(?:--[a-z][a-z0-9-]{1,32}"
    r"|\b\w+\.(?:py|js|ts|json|jsonl|md|sql|db|yaml|yml|toml|sh|ps1|java|c|cpp|rs|go|docx|pptx|xlsx|tex|xml|html|css|csv)\b"
    r"|\b(?:SQLite|FTS5|MCP|JSON|API|HTTP|HTTPS|CLI|WAL|OOXML|UTF-8|STDLIB|CPU|GPU|RAM|JDK|JVM|SQL|TCP|UDP|TLS|SSH|JWT|HTML|CSS|XML|CSV|REST|SDK)\b)"
)
_INFORMAL_ES_RE = re.compile(r"\b(?:bueno|pues|la verdad|o sea|digamos|checar|armar|jalar|onda|neta|tipo|chido|nomas|igual y|pa')\b", re.I)
_INFORMAL_EN_RE = re.compile(r"\b(?:honestly|pretty much|kind of|sort of|tbh|btw|stuff|things|cool|yeah|nope|wanna|gonna|actually|just)\b|\b(?:don't|can't|won't|isn't|aren't|it's|that's|i'm|we're|you're)\b", re.I)
_HTML_COMMENT_FULL_RE = re.compile(r"<!--.*?-->")
_LINE_NUM_RE = re.compile(r"(\d+)")
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_QUOTE_PREFIX_RE = re.compile(r"^\s*>\s*")
_DECIMAL_VER_RE = re.compile(r"\bv?\d+(?:\.\d+)+\b", re.I)
_ABBREV_RE = re.compile(
    r"\b(?:Dr|Sr|Sra|Ing|Lic|Prof|Mr|Mrs|Ms|St|Jr|vs|etc|Fig|Vol|No|al|ej|e\.g|i\.e|p\.\s*ej|U\.S)\.",
    re.I,
)

STOPWORDS_ES = frozenset({
    "de", "la", "el", "en", "y", "a", "los", "las", "del", "se", "un", "una", "por",
    "con", "para", "su", "que", "es", "al", "lo", "como", "mas", "o", "pero", "sus",
    "le", "ya", "si", "sin", "sobre", "entre", "cuando", "todo", "esta", "ser", "son",
    "dos", "tambien", "fue", "habia", "muy", "era", "desde", "nos", "durante", "uno",
    "este", "esa", "ese", "estos", "estas", "hay", "puede", "pueden", "solo", "hasta",
})

STOPWORDS_EN = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "are", "was", "were", "have",
    "has", "had", "not", "but", "what", "all", "can", "will", "just", "more", "when",
    "who", "their", "there", "been", "into", "than", "then", "also", "only", "very",
    "some", "such", "about", "after", "before", "between", "under", "over", "would",
    "could", "should", "they", "them", "its", "our", "your", "you", "which", "while",
})

# Each tuple: (type, weight, rule, compiled_regex, hint)
STRUCTURAL_TICS_ES = [
    ("negative_parallelism", 4.5, "Paralelismo negativo estilo LLM ('no solo X, sino...')",
     re.compile(r"\bno\s+(?:solo|s[oó]lo|se\s+trata\s+de|es\s+[uú]nicamente)\b[^.?!;\n]{3,90}\bsino(?:\s+tambi[eé]n)?\b", re.I),
     "Reemplaza la fórmula por una afirmación directa."),
    ("trailing_gerund", 3.5, "Gerundio de consecuencia pegado al cierre",
     re.compile(r",\s*(?:permitiendo|logrando|garantizando|asegurando|generando|contribuyendo|fortaleciendo|destacando|impulsando|facilitando)(?:\s+as[ií])?\b", re.I),
     "Corta la cláusula en otra oración con verbo conjugado."),
    ("institutional_filler", 4.0, "Muletilla institucional o de transición tipo LLM",
     re.compile(r"\b(?:cabe\s+(?:destacar|mencionar|se[nñ]alar)|es\s+fundamental|es\s+crucial|en\s+la\s+actualidad|en\s+el\s+mundo\s+actual|en\s+la\s+era\s+digital|en\s+el\s+vertiginoso\s+mundo|marc[oó]\s+un\s+antes\s+y\s+un\s+despu[eé]s|un\s+sinf[ií]n\s+de|en\s+ese\s+escenario|est[aá]\s+atravesad[oa]\s+por|en\s+conclusi[oó]n,\s+es\s+fundamental)\b", re.I),
     "Elimina la frase de relleno y arranca con el dato concreto."),
    ("mechanical_signposting", 4.0, "Transición mecánica en serie",
     re.compile(r"\b(?:en\s+primer\s+lugar|en\s+segundo\s+lugar|en\s+tercer\s+lugar|por\s+un\s+lado[^.?!\n]{3,110}\bpor\s+(?:el\s+)?otro)\b", re.I),
     "Conecta los puntos por relación lógica en vez de enumerar etiquetas."),
    ("llm_buzzword", 3.5, "Vocabulario comodín típico de LLM en español",
     re.compile(r"\b(?:hol[ií]stic[oa]s?|disruptiv[oa]s?|sinergia|ecosistema\s+digital|panorama\s+actual|aprovechar\s+el\s+potencial|transformaci[oó]n\s+digital\s+integral|brindar\s+soluciones|piedra\s+angular|entramado\s+complejo|multifac[eé]tic[oa]s?)\b", re.I),
     "Sustituye la abstracción por un verbo o sustantivo medible."),
    ("stacked_hedging", 3.0, "Atenuación acumulada (hedging)",
     re.compile(r"\b(?:podr[ií]a\s+(?:eventualmente|potencialmente|llegar\s+a)|es\s+importante\s+se[nñ]alar\s+que\s+podr[ií]a|resulta\s+posible\s+que\s+eventualmente|en\s+cierta\s+medida\s+podr[ií]a)\b", re.I),
     "Deja una sola postura clara o especifica la condición exacta."),
]

STRUCTURAL_TICS_EN = [
    ("negative_parallelism", 4.5, "LLM negative parallelism ('not just X, but Y')",
     re.compile(r"\b(?:not\s+(?:only|just|merely)|it\s+is\s+not\s+simply)\b[^.?!;\n]{3,90}\bbut\s+(?:also|rather)\b", re.I),
     "State the core claim directly without the contrast formula."),
    ("trailing_participle", 3.5, "Trailing participial consequence clause",
     re.compile(r",\s*(?:enabling|ensuring|allowing|fostering|driving|highlighting|underscoring|enhancing|streamlining|empowering)(?:\s+seamless|\s+overall|\s+greater)?\b", re.I),
     "Split into a concrete sentence with a finite verb."),
    ("institutional_filler", 4.0, "Generic LLM opener or filler transition",
     re.compile(r"\b(?:it\s+is\s+(?:crucial|essential|worth\s+noting|important)\s+to\s+(?:note|highlight|understand|remember)|in\s+today'?s\s+fast-paced\s+world|in\s+the\s+ever-evolving\s+landscape|a\s+testament\s+to|plays\s+a\s+pivotal\s+role|delve\s+into\s+the\s+intricacies|at\s+the\s+end\s+of\s+the\s+day|needless\s+to\s+say)\b", re.I),
     "Cut the throat-clearing opener and lead with the concrete point."),
    ("mechanical_signposting", 4.0, "Mechanical serial signposting",
     re.compile(r"\b(?:firstly|secondly|thirdly|on\s+the\s+one\s+hand[^.?!\n]{3,110}\bon\s+the\s+other\s+hand)\b", re.I),
     "Replace rigid signposting with natural causal flow."),
    ("llm_buzzword", 3.5, "Common LLM buzzword or abstraction",
     re.compile(r"\b(?:holistic|synergy|pivotal|tapestry|underscore[sd]?|leverage\s+the\s+power|game-?chang(?:er|ing)|seamless(?:ly)?|robust\s+ecosystem|multifaceted|paradigm\s+shift|realm\s+of|unlock\s+the\s+potential|cutting-?edge\s+solutions)\b", re.I),
     "Swap the buzzword for a plain, specific term."),
    ("stacked_hedging", 3.0, "Stacked hedging qualifier",
     re.compile(r"\b(?:may\s+potentially|could\s+arguably|might\s+possibly|arguably\s+could|somewhat\s+potentially|can\s+potentially\s+help)\b", re.I),
     "Pick one qualifier or state the exact condition."),
]

_CONNECTORS_ES_RE = re.compile(
    r"\b(junto\s+con|asimismo|por\s+otra\s+parte|de\s+igual\s+manera|de\s+este\s+modo|por\s+consiguiente|no\s+obstante|sin\s+embargo|en\s+cuanto\s+a)\b",
    re.I,
)
_CONNECTORS_EN_RE = re.compile(
    r"\b(furthermore|moreover|additionally|consequently|nevertheless|nonetheless|in\s+addition|on\s+the\s+contrary|as\s+a\s+result)\b",
    re.I,
)
_FORCED_TRIAD_RE = re.compile(
    r"\b([a-zA-ZÁÉÍÓÚÜÑáéíóúüñ]{5,24}),\s+([a-zA-ZÁÉÍÓÚÜÑáéíóúüñ]{5,24})(?:,)?\s+(?:and|y|e)\s+([a-zA-ZÁÉÍÓÚÜÑáéíóúüñ]{5,24})\b"
)
_ORDINAL_START_RE = re.compile(
    r"^(?:(?:el|la)\s+(?:primer[oa]?|segund[oa]|tercer[oa]?|cuart[oa])|the\s+(?:first|second|third|fourth))\b",
    re.I,
)


def strip_zero_width(text: str) -> str:
    return unicodedata.normalize("NFC", _ZERO_WIDTH_RE.sub("", text)) if text else ""


def _strip_inline_code(line: str) -> tuple[str, int]:
    """Bounded linear-time CommonMark multi-backtick inline code stripper."""
    out: list[str] = []
    i, n, hits = 0, len(line), 0
    while i < n:
        if line[i] == "\\" and i + 1 < n and line[i + 1] == "`":
            out.append(line[i : i + 2]); i += 2; continue
        if line[i] != "`":
            out.append(line[i]); i += 1; continue
        j = i
        while j < n and line[j] == "`":
            j += 1
        tick_len = j - i
        k, close_at = j, -1
        while k < n and (k - j) <= 240:
            if line[k] != "`":
                k += 1; continue
            m = k
            while m < n and line[m] == "`":
                m += 1
            if m - k == tick_len:
                close_at = m; break
            k = m
        if close_at != -1:
            out.append(" "); hits += 1; i = close_at
        else:
            out.append(line[i:j]); i = j
    return "".join(out), hits


_WS_RUN_RE = re.compile(r"\s+")


@functools.lru_cache(maxsize=4096)
def _norm_short_cached(text: str) -> str:
    if text.isascii():
        if text.isalpha():
            return text.lower()
        return " ".join(text.split()).lower()
    nfkd = unicodedata.normalize("NFKD", strip_zero_width(text))
    no_acc = "".join(c for c in nfkd if not unicodedata.combining(c))
    return _WS_RUN_RE.sub(" ", no_acc).strip().lower()


def _norm_basic(text: str) -> str:
    if not text:
        return ""
    if len(text) <= 64:
        return _norm_short_cached(text)
    if text.isascii():
        return " ".join(text.split()).lower()
    nfkd = unicodedata.normalize("NFKD", strip_zero_width(text))
    no_acc = "".join(c for c in nfkd if not unicodedata.combining(c))
    return _WS_RUN_RE.sub(" ", no_acc).strip().lower()


def split_sentences(text: str) -> list[str]:
    clean = strip_zero_width(text).strip()
    if not clean:
        return []
    safe = _DECIMAL_VER_RE.sub(lambda m: m.group(0).replace(".", "\x00"), clean)
    safe = _ABBREV_RE.sub(lambda m: m.group(0).replace(".", "\x00"), safe)
    parts = re.split(r"[.!?]+(?:\s+|$)", safe)
    return [p.replace("\x00", ".").strip() for p in parts if p.strip()]


def extract_prose_blocks(blocks: list[tuple[str, str]]) -> dict:
    """Filters code fences, frontmatter, comments, tables, headers/footers, and URLs."""
    prose: list[tuple[str, str]] = []
    paragraphs: list[tuple[str, str]] = []
    fenced_blocks = inline_code_hits = heading_count = bullet_count = cli_or_path_hits = 0
    in_fence = in_comment = in_frontmatter = seen_first_line = False
    fence_char, fence_len = "", 0
    cur_para_loc, cur_para_parts, prev_line_num = "", [], None

    def flush_para() -> None:
        nonlocal cur_para_loc, cur_para_parts
        if cur_para_parts:
            paragraphs.append((cur_para_loc, " ".join(cur_para_parts)))
            cur_para_parts, cur_para_loc = [], ""

    for loc, raw_text in blocks:
        loc_low = loc.lower()
        if "header" in loc_low or "footer" in loc_low:
            continue
        stripped = strip_zero_width(raw_text).strip()
        if not stripped:
            flush_para()
            continue
        is_line_block = loc_low.startswith(("line ", "linea "))
        m_ln = _LINE_NUM_RE.search(loc) if is_line_block else None
        cur_line_num = int(m_ln.group(1)) if m_ln else None

        if not seen_first_line:
            seen_first_line = True
            if stripped == "---" and is_line_block and cur_line_num == 1:
                if any(strip_zero_width(t).strip() == "---" for _, t in blocks[1:80]):
                    in_frontmatter = True
                    continue
        elif in_frontmatter:
            if stripped == "---":
                in_frontmatter = False
            continue

        if in_comment:
            end_c = stripped.find("-->")
            if end_c == -1:
                prev_line_num = cur_line_num
                continue
            in_comment = False
            stripped = stripped[end_c + 3 :].strip()
            if not stripped:
                prev_line_num = cur_line_num
                continue

        m_f = _FENCE_RE.match(stripped)
        if m_f and not (m_f.group(1)[0] == "`" and "`" in m_f.group(2)):
            f_tok, f_rest = m_f.group(1), m_f.group(2)
            if not in_fence:
                flush_para()
                fenced_blocks += 1
                in_fence, fence_char, fence_len = True, f_tok[0], len(f_tok)
                prev_line_num = cur_line_num
                continue
            if f_tok[0] == fence_char and len(f_tok) >= fence_len and not f_rest.strip():
                in_fence = False
                prev_line_num = cur_line_num
                continue
        if in_fence:
            prev_line_num = cur_line_num
            continue
        stripped = _HTML_COMMENT_FULL_RE.sub(" ", stripped).strip()
        if "<!--" in stripped:
            flush_para()
            stripped = stripped.split("<!--", 1)[0].strip()
            in_comment = True
            if not stripped:
                prev_line_num = cur_line_num
                continue
        if not stripped or _TABLE_SEP_RE.match(stripped) or _TOC_DOTS_RE.search(stripped):
            flush_para()
            prev_line_num = cur_line_num
            continue
        if _HEADING_RE.match(stripped):
            flush_para()
            heading_count += 1
            prev_line_num = cur_line_num
            continue

        is_bullet = bool(_BULLET_PREFIX_RE.match(stripped))
        if is_bullet:
            bullet_count += 1
        stripped = _BULLET_PREFIX_RE.sub("", _QUOTE_PREFIX_RE.sub("", stripped))
        cli_or_path_hits += len(_CLI_PATH_RE.findall(stripped))
        scrub_code, code_hits = _strip_inline_code(stripped)
        inline_code_hits += code_hits
        stripped = _URL_RE.sub(" ", _MD_LINK_RE.sub(r"\1", scrub_code))
        stripped = re.sub(r"\s+", " ", re.sub(r"[*_~]+", "", stripped)).strip()
        if not stripped or not _WORD_RE.findall(stripped):
            prev_line_num = cur_line_num
            continue
        prose.append((loc, stripped))
        if is_line_block:
            same = cur_para_parts and not is_bullet and prev_line_num is not None and cur_line_num == prev_line_num + 1
            if not same:
                flush_para()
                cur_para_loc = loc
            cur_para_parts.append(stripped)
        else:
            flush_para()
            paragraphs.append((loc, stripped))
        prev_line_num = cur_line_num

    flush_para()
    return {
        "prose_blocks": prose, "paragraphs": paragraphs,
        "fenced_blocks": fenced_blocks, "inline_code_hits": inline_code_hits,
        "heading_count": heading_count, "bullet_count": bullet_count, "cli_or_path_hits": cli_or_path_hits,
    }


def detect_language(text: str) -> str:
    clean = strip_zero_width(text)
    toks = [w.lower() for w in _WORD_RE.findall(clean)]
    es_hits = sum(1 for w in toks if _norm_basic(w) in STOPWORDS_ES)
    en_hits = sum(1 for w in toks if w in STOPWORDS_EN)
    es_score = es_hits + min(8, len(re.findall(r"[áéíóúüñÁÉÍÓÚÜÑ]", clean)))
    if es_hits >= 5 and en_hits >= 5 and min(es_hits, en_hits) / max(es_hits, en_hits) >= 0.35:
        return "mixed"
    return "es" if es_score > en_hits else "en"


def detect_register(prose_info: dict, file_ext: str = "") -> str:
    full_text = " ".join(t for _, t in prose_info["prose_blocks"])
    wc = max(1, len(_WORD_RE.findall(full_text)))
    tech_density = (prose_info["inline_code_hits"] + prose_info["cli_or_path_hits"]) / wc
    bullet_ratio = prose_info["bullet_count"] / max(1, len(prose_info["prose_blocks"]))
    if prose_info["fenced_blocks"] >= 1 or tech_density >= 0.04 or (bullet_ratio >= 0.45 and tech_density >= 0.02):
        return "technical"
    sents = [s for s in split_sentences(full_text) if len(_WORD_RE.findall(s)) >= 3]
    avg_s = (sum(len(_WORD_RE.findall(s)) for s in sents) / len(sents)) if sents else 0.0
    inf_hits = len(_INFORMAL_ES_RE.findall(full_text)) + len(_INFORMAL_EN_RE.findall(full_text))
    if file_ext.lower() not in (".docx", ".pptx") and ((inf_hits >= 2 and avg_s <= 14.0) or (inf_hits / wc >= 0.03)):
        return "informal"
    return "academic"


def compute_mattr(tokens: list[str], window: int = 50) -> float | None:
    n = len(tokens)
    if window <= 1 or n < window + 10:
        return None
    counts = Counter(tokens[:window])
    total = len(counts) / window
    steps = n - window
    for i in range(steps):
        out_tok = tokens[i]
        counts[out_tok] -= 1
        if counts[out_tok] == 0:
            del counts[out_tok]
        counts[tokens[i + window]] += 1
        total += len(counts) / window
    return total / (steps + 1)


def _cv(vals: list[int | float]) -> float:
    if len(vals) < 3:
        return 0.0
    mean = sum(vals) / len(vals)
    return 0.0 if mean <= 0 else math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals)) / mean


def _punct_rates(text: str, total_words: int) -> dict[str, float]:
    denom = max(total_words / 100.0, 0.5)
    return {
        "comma": round(text.count(",") / denom, 2), "semicolon": round(text.count(";") / denom, 2),
        "colon": round(text.count(":") / denom, 2), "paren": round((text.count("(") + text.count(")")) / (2.0 * denom), 2),
        "question": round(text.count("?") / denom, 2), "exclamation": round(text.count("!") / denom, 2),
    }


def _find_matching_sentence(sentences: list[str], match_text: str, fallback: str) -> str:
    needle = _norm_basic(match_text)
    if needle and needle not in ("cv", "semicolons"):
        for s in sentences:
            if needle in _norm_basic(s):
                return s[:220]
    return (sentences[0] if sentences else fallback)[:220]


def analyze_prose(
    blocks: list[tuple[str, str]],
    *,
    lang: str = "auto",
    register: str = "auto",
    file_ext: str = "",
    style_profile: dict | None = None,
    custom_slop_tics: list[tuple] | None = None,
    explain: bool = False,
) -> dict:
    """Runs bilingual anti-slop, burstiness, MATTR, repetition, and paragraph rhythm analysis."""
    req_lang = str(lang or "auto").strip().lower()
    req_reg = str(register or "auto").strip().lower()
    if req_lang not in VALID_LANGS:
        raise ValueError(f"Invalid lang {lang!r}; expected one of {VALID_LANGS}")
    if req_reg not in VALID_REGISTERS:
        raise ValueError(f"Invalid register {register!r}; expected one of {VALID_REGISTERS}")

    info = extract_prose_blocks(blocks)
    paragraphs = info["paragraphs"]
    full_text = " ".join(t for _, t in info["prose_blocks"])
    det_lang = detect_language(full_text) if req_lang == "auto" else req_lang
    det_reg = detect_register(info, file_ext=file_ext) if req_reg == "auto" else req_reg
    rp = REGISTER_PROFILES[det_reg]
    scale = float(rp["tic_scale"])

    findings: list[dict] = []
    penalty_records: list[dict] = []
    weighted_tics = 0.0
    sent_lengths: list[int] = []
    sent_records: list[tuple[int, str]] = []
    para_lengths: list[int] = []
    para_openers: list[tuple[str, str, str]] = []
    content_tokens: list[str] = []
    all_tokens_lc: list[str] = []
    ordinal_starts: list[tuple[str, str, str]] = []
    connectors_seen: dict[str, list[tuple[str, str]]] = {}
    triads_seen: list[tuple[str, str, str]] = []
    stops = STOPWORDS_ES if det_lang == "es" else (STOPWORDS_EN if det_lang == "en" else (STOPWORDS_ES | STOPWORDS_EN))

    def _add_finding(loc: str, f_type: str, w_applied: float, rule: str, match: str, snippet: str, hint: str, sents_ctx: list[str] | None = None) -> None:
        nonlocal weighted_tics
        weighted_tics += w_applied
        findings.append({"location": loc, "type": f_type, "rule": rule, "match": match, "snippet": snippet, "hint": hint})
        if explain:
            exact_s = _find_matching_sentence(sents_ctx or [], match, snippet)
            penalty_records.append({"location": loc, "type": f_type, "weight_applied": round(w_applied, 2), "sentence": exact_s, "match": match, "hint": hint})

    tics: list[tuple] = []
    if det_lang in ("es", "mixed"):
        tics.extend(STRUCTURAL_TICS_ES)
    if det_lang in ("en", "mixed"):
        tics.extend(STRUCTURAL_TICS_EN)
    if custom_slop_tics:
        tics.extend(custom_slop_tics)

    conn_res = []
    if det_lang in ("es", "mixed"):
        conn_res.append(_CONNECTORS_ES_RE)
    if det_lang in ("en", "mixed"):
        conn_res.append(_CONNECTORS_EN_RE)

    for loc, txt in paragraphs:
        pw = _WORD_RE.findall(txt)
        all_tokens_lc.extend(w.lower() for w in pw)
        if len(pw) < 4:
            continue
        content_tokens.extend(w.lower() for w in pw if len(w) > 2 and _norm_basic(w) not in stops)
        if len(pw) >= 15:
            para_lengths.append(len(pw))
        if len(pw) >= 6:
            para_openers.append((loc, " ".join(_norm_basic(w) for w in pw[:2]), txt[:140]))

        sents = split_sentences(txt)
        prev_first, run_len, run_loc, run_snip = "", 0, loc, ""
        for s in sents:
            sw = _WORD_RE.findall(s)
            if len(sw) >= 4:
                sent_lengths.append(len(sw))
                if explain:
                    sent_records.append((len(sw), s[:220]))
                first = _norm_basic(sw[0])
                if first and first == prev_first:
                    run_len += 1
                else:
                    if run_len >= 3:
                        _add_finding(run_loc, "repeated_opener", 2.5 * scale, f"3+ consecutive sentences start with '{prev_first}'", prev_first, run_snip, "Vary the opening word or combine two short sentences.", [run_snip])
                    prev_first, run_len, run_loc, run_snip = first, 1, loc, s[:140]
        if run_len >= 3:
            _add_finding(run_loc, "repeated_opener", 2.5 * scale, f"3+ consecutive sentences start with '{prev_first}'", prev_first, run_snip or txt[:140], "Vary the opening word across consecutive sentences.", [run_snip or txt[:140]])

        semi_cnt = txt.count(";")
        if semi_cnt >= int(rp["semicolon_min"]):
            _add_finding(loc, "serial_symmetry", 3.5 * scale, f"Long chain with {semi_cnt} semicolons in one block", f"{semi_cnt} semicolons", txt[:140], "Break chained clauses into shorter sentences.", sents)

        m_ord = _ORDINAL_START_RE.match(txt)
        if m_ord:
            ordinal_starts.append((loc, m_ord.group(0), txt[:140]))

        for tic_item in tics:
            t_type, t_weight, t_rule, t_re = tic_item[0], float(tic_item[1]), tic_item[2], tic_item[3]
            t_hint = tic_item[4] if len(tic_item) > 4 else "Rewrite with concrete, direct phrasing."
            t_lang = tic_item[5] if len(tic_item) > 5 else "all"
            if t_lang not in ("all", det_lang) and det_lang != "mixed":
                continue
            for m in t_re.finditer(txt):
                _add_finding(loc, t_type, t_weight * scale, t_rule, m.group(0)[:80], txt[:140], t_hint, sents)

        for c_re in conn_res:
            for mc in c_re.finditer(txt):
                key = re.sub(r"\s+", " ", mc.group(1).lower())
                connectors_seen.setdefault(key, []).append((loc, txt[:140]))

        for mt in _FORCED_TRIAD_RE.finditer(txt):
            w1, w2, w3 = mt.group(1), mt.group(2), mt.group(3)
            if not (w1[0].isupper() and w2[0].isupper() and w3[0].isupper()):
                triads_seen.append((loc, mt.group(0)[:80], txt[:140]))

    for key, occ in connectors_seen.items():
        if len(occ) >= 3:
            for loc, frag in occ[2:]:
                _add_finding(loc, "repeated_connector", 2.5 * scale, f"Connector '{key}' repeated {len(occ)} times", key, frag, "Cut redundant transitions or vary sentence flow.", split_sentences(frag))

    if len(ordinal_starts) >= 2:
        for loc, ini, frag in ordinal_starts:
            _add_finding(loc, "serial_symmetry", 2.5 * scale, "Consecutive blocks use symmetric ordinal openers", ini, frag, "Lead each block with its subject instead of ordinal labels.", split_sentences(frag))

    triad_min = int(rp["triad_min"])
    if len(triads_seen) >= triad_min:
        for loc, hit, frag in triads_seen[triad_min - 1 :]:
            _add_finding(loc, "forced_triad", 2.0 * scale, f"Frequent rule-of-three padding ({len(triads_seen)} triads)", hit, frag, "Keep only the essential items or give one concrete example.", split_sentences(frag))

    opener_counts = Counter(op for _, op, _ in para_openers if op)
    for op, cnt in opener_counts.items():
        if cnt >= 3:
            hits = [(loc, frag) for loc, o, frag in para_openers if o == op]
            _add_finding(hits[2][0], "repeated_opener", 2.5 * scale, f"{cnt} paragraphs open with '{op}'", op, hits[2][1], "Diversify paragraph openings across sections.", split_sentences(hits[2][1]))

    words_analyzed = len(all_tokens_lc)
    para_cv = _cv(para_lengths) if len(para_lengths) >= 4 else 0.0
    min_para_cv = float(rp["min_para_cv"])
    if min_para_cv > 0.0 and len(para_lengths) >= 4 and para_cv < min_para_cv:
        _add_finding(paragraphs[0][0], "paragraph_monotony", 3.0 * scale, f"Uniform paragraph lengths (CV {para_cv:.2f} < {min_para_cv:.2f})", f"CV={para_cv:.2f}", f"{len(para_lengths)} paragraphs average {sum(para_lengths)/len(para_lengths):.1f} words", "Mix short punchy paragraphs with longer analytical ones.")

    sent_cv = _cv(sent_lengths)
    avg_sent = (sum(sent_lengths) / len(sent_lengths)) if sent_lengths else 0.0
    mattr = compute_mattr(all_tokens_lc, window=50)
    punct = _punct_rates(full_text, words_analyzed)

    if words_analyzed < 30 and not findings:
        return {
            "score": None, "level": "INSUFFICIENT_TEXT", "insufficient_text": True,
            "detected_lang": det_lang, "register": det_reg,
            "words_analyzed": words_analyzed, "sentences_analyzed": len(sent_lengths),
            "paragraphs_analyzed": len(para_lengths), "avg_sentence_words": round(avg_sent, 1),
            "sentence_cv": round(sent_cv, 3), "paragraph_cv": round(para_cv, 3),
            "mattr": round(mattr, 3) if mattr is not None else None,
            "tics_per_100w": 0.0, "score_breakdown": {}, "repeated_trigrams": [],
            "slop_findings": [], "punct_per_100w": punct,
        }

    trigram_min = int(rp["trigram_min"])
    trigrams = Counter(" ".join(content_tokens[i : i + 3]) for i in range(max(0, len(content_tokens) - 2)))
    rep_tri = [(tg, cnt) for tg, cnt in trigrams.most_common(10) if cnt >= trigram_min]
    excess_tri = sum(cnt - (trigram_min - 1) for _, cnt in rep_tri)

    tics_score = max(0.0, min(64.0, 64.0 - (weighted_tics / max(words_analyzed / 100.0, 1.0)) * 7.2))
    burst_score = min(20.0, (sent_cv / float(rp["target_cv"])) * 20.0) if len(sent_lengths) >= 3 else (14.0 if not findings else 12.0)
    tri_pts = max(0.0, 8.0 - excess_tri * 1.5)
    mattr_pts = min(8.0, (mattr / float(rp["mattr_target"])) * 8.0) if mattr is not None else 6.0
    score = round(max(0.0, min(100.0, tics_score + burst_score + tri_pts + mattr_pts)), 1)
    level = "NATURAL" if score >= float(rp["natural_min"]) else ("REVIEW_RHYTHM" if score >= float(rp["review_min"]) else "AI_TEMPLATE")

    result = {
        "score": score, "level": level, "insufficient_text": False,
        "detected_lang": det_lang, "register": det_reg,
        "words_analyzed": words_analyzed, "sentences_analyzed": len(sent_lengths),
        "paragraphs_analyzed": len(para_lengths), "avg_sentence_words": round(avg_sent, 1),
        "sentence_cv": round(sent_cv, 3), "paragraph_cv": round(para_cv, 3),
        "mattr": round(mattr, 3) if mattr is not None else None,
        "tics_per_100w": round((len(findings) / max(1, words_analyzed)) * 100.0, 2),
        "score_breakdown": {"tics": round(tics_score, 1), "burstiness": round(burst_score, 1), "trigrams": round(tri_pts, 1), "mattr": round(mattr_pts, 1)},
        "repeated_trigrams": [{"trigram": tg, "count": cnt} for tg, cnt in rep_tri],
        "slop_findings": findings, "punct_per_100w": punct,
    }
    if style_profile is not None:
        result["voice_drift"] = compare_against_style_profile(result, style_profile)
    if explain:
        denom_100 = max(words_analyzed / 100.0, 1.0)
        for pr in penalty_records:
            pr["points_lost_est"] = round((pr["weight_applied"] / denom_100) * 7.2, 2)
        extremes = None
        if sent_records:
            sh = min(sent_records, key=lambda x: x[0])
            lg = max(sent_records, key=lambda x: x[0])
            extremes = {
                "shortest_sentence": {"words": sh[0], "text": sh[1]},
                "longest_sentence": {"words": lg[0], "text": lg[1]},
                "sentence_word_counts": sent_lengths[:30],
            }
        result["explain"] = {
            "score_components": {
                "tics": round(tics_score, 1), "tics_max": 64.0,
                "burstiness": round(burst_score, 1), "burstiness_max": 20.0,
                "trigrams": round(tri_pts, 1), "trigrams_max": 8.0,
                "mattr": round(mattr_pts, 1), "mattr_max": 8.0,
                "weighted_tics_total": round(weighted_tics, 2),
                "target_cv": float(rp["target_cv"]), "mattr_target": float(rp["mattr_target"]),
            },
            "penalties": penalty_records,
            "rhythm_extremes": extremes,
        }
    return result


_MAX_CUSTOM_RULES = 100
_MAX_CUSTOM_PATTERN_LEN = 256
_BACKREF_RE = re.compile(r"(?<!\\)(?:\\\\)*\\(?:[1-9]|g<)")
_NAMED_BACKREF_RE = re.compile(r"\(\?P=")
_QUANT_REPEAT_RE = re.compile(r"^\{\s*(\d*)\s*(?:,\s*(\d*)\s*)?\}")
_INLINE_FLAG_GROUP_RE = re.compile(r"^\(\?([aiLmsux-]+)([:)])")
_NAMED_GROUP_RE = re.compile(r"^\(\?P<([A-Za-z_][A-Za-z0-9_]*)>")
_WILDCARD_ESCAPES = frozenset("wWdDsS")


def is_personal_file_path(path: Path, cfg: dict | None = None) -> bool:
    """Returns True if path (resolved through symlinks) targets the personal compartment."""
    resolved = path.resolve()
    parts_low = [seg.lower() for seg in resolved.parts]
    stem_low = resolved.stem.lower()
    if (
        "personal" in parts_low[:-1]
        or "privado" in parts_low[:-1]
        or stem_low in ("personal", "privado")
        or stem_low.startswith(security._PERSONAL_STEM_PREFIXES)
    ):
        return True
    if cfg is not None and cfg.get("memory_dir"):
        mem_dir = Path(cfg["memory_dir"]).resolve()
        if resolved.is_relative_to(mem_dir):
            rel = resolved.relative_to(mem_dir).as_posix()
            probe = f"{rel}/_probe.md" if (resolved.is_dir() and rel and rel != ".") else rel
            if probe and security.classify_compartment(probe, cfg) == "personal":
                return True
    return False


def _is_repeating_quant_at(pattern: str, idx: int) -> tuple[bool, int, bool]:
    """Returns (is_repeating, span_including_modifier, is_optional_or_quant)."""
    ch = pattern[idx]
    n = len(pattern)
    if ch in ("+", "*"):
        span = 2 if (idx + 1 < n and pattern[idx + 1] in ("?", "+")) else 1
        return True, span, True
    if ch == "?":
        return False, 1, True
    if ch == "{":
        m = _QUANT_REPEAT_RE.match(pattern[idx:])
        if m:
            lo, hi = m.group(1), m.group(2)
            has_comma = "," in m.group(0)
            is_rep = (has_comma and (hi == "" or int(hi) > 1)) or (not has_comma and lo.isdigit() and int(lo) > 1)
            is_opt = is_rep or (has_comma and lo != hi) or (lo == "0")
            span = len(m.group(0))
            if idx + span < n and pattern[idx + span] in ("?", "+"):
                span += 1
            return is_rep, span, is_opt
    return False, 0, False


def _split_top_level_branches(body: str) -> list[str]:
    branches, buf, depth, in_cls, cls_start, i, n = [], [], 0, False, -1, 0, len(body)
    while i < n:
        c = body[i]
        if c == "\\" and i + 1 < n:
            buf.append(body[i : i + 2]); i += 2; continue
        if in_cls:
            buf.append(c)
            if c == "]" and i > cls_start:
                in_cls = False
            i += 1; continue
        if c == "[":
            in_cls = True
            cls_start = i + 2 if (i + 1 < n and body[i + 1] == "^") else i + 1
            buf.append(c); i += 1; continue
        if c == "(":
            depth += 1; buf.append(c); i += 1; continue
        if c == ")":
            depth = max(0, depth - 1); buf.append(c); i += 1; continue
        if c == "|" and depth == 0:
            branches.append("".join(buf)); buf = []; i += 1; continue
        buf.append(c); i += 1
    branches.append("".join(buf)); return branches


def _branch_is_plain_literal(branch: str) -> bool:
    """Allows only literal characters (and escaped punctuation like \\.) inside quantified alternations."""
    i, n = 0, len(branch)
    while i < n:
        c = branch[i]
        if c == "\\":
            if i + 1 >= n or branch[i + 1] not in ".+-*?^$()[]{}|\\/:":
                return False
            i += 2; continue
        if c in "({[^$.+*?":
            return False
        i += 1
    return True


def _parse_group_open(pattern: str, i: int, cur_fold_i: bool) -> tuple[int, list[object] | None, bool | None]:
    if i + 1 >= len(pattern) or pattern[i + 1] != "?":
        return i + 1, [False, False, i + 1, False, cur_fold_i], None
    rest = pattern[i:]
    if rest.startswith("(?#"):
        end_c = pattern.find(")", i + 3)
        if end_c == -1:
            raise ValueError("Invalid custom rule regex: unclosed comment group.")
        return end_c + 1, None, None
    for pfx, is_look in (("(?:", False), ("(?=", True), ("(?!", True), ("(?<=", True), ("(?<!", True)):
        if rest.startswith(pfx):
            return i + len(pfx), [False, False, i + len(pfx), is_look, cur_fold_i], None
    m_ng = _NAMED_GROUP_RE.match(rest)
    if m_ng:
        nxt = i + len(m_ng.group(0))
        return nxt, [False, False, nxt, False, cur_fold_i], None
    m_fl = _INLINE_FLAG_GROUP_RE.match(rest)
    if m_fl:
        flags_raw = m_fl.group(1)
        pos_flags = flags_raw.split("-", 1)[0]
        neg_flags = flags_raw.split("-", 1)[1] if "-" in flags_raw else ""
        if "x" in pos_flags:
            raise ValueError("Unsupported regex verbose flag (?x) in custom rule.")
        new_fold = True if "i" in pos_flags else (False if "i" in neg_flags else cur_fold_i)
        nxt = i + len(m_fl.group(0))
        if m_fl.group(2) == ")":
            return nxt, None, new_fold
        return nxt, [False, False, nxt, False, new_fold], None
    raise ValueError("Unsupported regex group construct in custom rule.")


def _atoms_overlap(a: str, b: str, fold_i: bool) -> bool:
    if a == b or "." in (a, b) or "[]" in (a, b):
        return True
    if fold_i and len(a) == 1 and len(b) == 1 and a.lower() == b.lower():
        return True
    disjoint = (frozenset({r"\w", r"\s"}), frozenset({r"\d", r"\s"}), frozenset({r"\w", r"\W"}), frozenset({r"\d", r"\D"}), frozenset({r"\s", r"\S"}))
    if frozenset({a, b}) in disjoint:
        return False
    classes = (r"\w", r"\W", r"\d", r"\D", r"\s", r"\S")
    if a in classes or b in classes:
        cls, lit = (a, b) if (a in classes and b not in classes) else ((b, a) if (b in classes and a not in classes) else ("", ""))
        if cls and len(lit) == 1:
            return {r"\w": lit.isalnum() or lit == "_", r"\W": not (lit.isalnum() or lit == "_"), r"\d": lit.isdigit(), r"\D": not lit.isdigit(), r"\s": lit.isspace(), r"\S": not lit.isspace()}[cls]
        return True
    return False


def _check_safe_regex(pattern: str, ignore_case: bool = True) -> re.Pattern:
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError("Custom rule pattern must be a non-empty string.")
    if len(pattern) > _MAX_CUSTOM_PATTERN_LEN:
        raise ValueError(f"Custom rule pattern exceeds {_MAX_CUSTOM_PATTERN_LEN} characters.")
    if _BACKREF_RE.search(pattern) or _NAMED_BACKREF_RE.search(pattern):
        raise ValueError("Custom rule pattern must not use backreferences.")
    # Static nested/polynomial quantifier, lookaround-quantifier, and literal-only alternation guard.
    stack: list[list[object]] = []
    in_class, cls_start, i, n, prev_was_quant = False, -1, 0, len(pattern), False
    cur_fold_i, prev_unbounded, cur_atom = ignore_case, None, ""
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            cur_atom = pattern[i : i + 2]; i += 2; prev_was_quant = False
            if i >= n or _is_repeating_quant_at(pattern, i)[1] == 0:
                prev_unbounded = None
            continue
        if in_class:
            if ch == "]" and i > cls_start:
                in_class = False; cur_atom = "[]"
                if i + 1 >= n or _is_repeating_quant_at(pattern, i + 1)[1] == 0:
                    prev_unbounded = None
            i += 1; continue
        if ch == "[":
            in_class = True; cls_start = i + 2 if (i + 1 < n and pattern[i + 1] == "^") else i + 1; prev_was_quant = False; i += 1; continue
        if ch == "(":
            i, frame, flag_upd = _parse_group_open(pattern, i, cur_fold_i)
            if flag_upd is not None:
                cur_fold_i = flag_upd
            if frame is not None:
                stack.append(frame)
            prev_was_quant = False; prev_unbounded = None; cur_atom = ""; continue
        if ch == "|" and stack:
            stack[-1][1] = True; prev_was_quant = False; prev_unbounded = None; cur_atom = ""; i += 1; continue
        if ch == ")":
            has_q, has_alt, inner_start, is_look, fold_i = (lambda f: (bool(f[0]), bool(f[1]), int(f[2]), bool(f[3]), bool(f[4])))(stack.pop() if stack else [False, False, i, False, cur_fold_i])
            nxt_idx = i + 1
            is_rep, span, is_opt = _is_repeating_quant_at(pattern, nxt_idx) if nxt_idx < n else (False, 0, False)
            if is_rep:
                if is_look:
                    raise ValueError("Unsafe regex: quantified lookaround detected.")
                if has_q:
                    raise ValueError("Unsafe regex: nested quantifier detected.")
                if has_alt:
                    raw_branches = _split_top_level_branches(pattern[inner_start:i])
                    if not all(_branch_is_plain_literal(b) for b in raw_branches):
                        raise ValueError("Unsafe regex: non-literal alternation with quantifier.")
                    branches = [b.strip().lower() if fold_i else b.strip() for b in raw_branches]
                    if any(not b for b in branches) or len(branches) != len(set(branches)):
                        raise ValueError("Unsafe regex: overlapping or empty alternation with quantifier.")
                    sb = sorted(branches, key=len)
                    if any(sb[j].startswith(sb[k]) for k in range(len(sb)) for j in range(k + 1, len(sb))):
                        raise ValueError("Unsafe regex: prefix-overlapping alternation with quantifier.")
            if is_opt:
                for open_f in stack:
                    open_f[0] = True
                prev_was_quant = True; prev_unbounded = None; cur_atom = ""; i = nxt_idx + span; continue
            prev_was_quant = False; prev_unbounded = None; cur_atom = ""; i += 1; continue
        is_rep, span, is_opt = _is_repeating_quant_at(pattern, i)
        if span > 0:
            if is_rep and prev_was_quant:
                raise ValueError("Unsafe regex: consecutive quantifiers detected.")
            if is_rep and (pattern[i] in ("*", "+") or (pattern[i] == "{" and ",}" in pattern[i : i + span])):
                if prev_unbounded is not None and cur_atom and _atoms_overlap(prev_unbounded, cur_atom, cur_fold_i):
                    raise ValueError("Unsafe regex: adjacent overlapping unbounded quantifiers detected.")
                prev_unbounded = cur_atom or "."
            elif not is_opt:
                prev_unbounded = None
            if is_opt:
                for open_f in stack:
                    open_f[0] = True
            prev_was_quant = True; i += span; continue
        cur_atom = ch; prev_was_quant = False
        if i + 1 >= n or _is_repeating_quant_at(pattern, i + 1)[1] == 0:
            prev_unbounded = None
        i += 1
    try:
        return re.compile(pattern, re.I if ignore_case else 0)
    except re.error as exc:
        raise ValueError(f"Invalid custom rule regex: {exc}") from None


def load_custom_rules(path: Path, cfg: dict | None = None) -> tuple[list[tuple[str, str, re.Pattern]], list[tuple[str, float, str, re.Pattern, str, str]]]:
    """Loads validated user-defined hard_rules and slop_tics from JSON with ReDoS checks."""
    p = Path(path)
    if is_personal_file_path(p, cfg=cfg):
        raise PermissionError("Refusing to load public validator asset from personal compartment.")
    raw = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError("Custom rules file must be a JSON object.")
    raw_hard = raw.get("hard_rules", [])
    raw_tics = raw.get("slop_tics", [])
    if not isinstance(raw_hard, list) or not isinstance(raw_tics, list):
        raise ValueError("Custom rules keys 'hard_rules' and 'slop_tics' must be lists.")
    if len(raw_hard) + len(raw_tics) > _MAX_CUSTOM_RULES:
        raise ValueError(f"Custom rules exceed maximum of {_MAX_CUSTOM_RULES} total entries.")

    hard_rules: list[tuple[str, str, re.Pattern]] = []
    for item in raw_hard:
        if not isinstance(item, dict):
            raise ValueError("Each hard_rules entry must be an object.")
        cat = str(item.get("category") or "custom_rule").strip()[:48]
        rule = str(item.get("rule") or "Custom rule violation").strip()[:160]
        pat = _check_safe_regex(item.get("pattern", ""), ignore_case=bool(item.get("ignore_case", True)))
        hard_rules.append((cat, rule, pat))

    slop_tics: list[tuple[str, float, str, re.Pattern, str, str]] = []
    for item in raw_tics:
        if not isinstance(item, dict):
            raise ValueError("Each slop_tics entry must be an object.")
        t_type = str(item.get("type") or "custom_tic").strip()[:48]
        raw_w = item.get("weight", 3.0)
        if isinstance(raw_w, bool):
            raise ValueError(f"Invalid slop tic weight: {raw_w!r}")
        try:
            weight = float(raw_w)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid slop tic weight: {raw_w!r}") from None
        if not math.isfinite(weight):
            raise ValueError(f"Invalid non-finite slop tic weight: {raw_w!r}")
        weight = max(0.5, min(10.0, weight))
        rule = str(item.get("rule") or "Custom style tic").strip()[:160]
        hint = str(item.get("hint") or "Rewrite with direct wording.").strip()[:160]
        t_lang = str(item.get("lang") or "all").strip().lower()
        if t_lang not in ("all", "en", "es"):
            raise ValueError(f"Invalid slop tic lang {t_lang!r}; expected all, en, or es.")
        pat = _check_safe_regex(item.get("pattern", ""), ignore_case=bool(item.get("ignore_case", True)))
        slop_tics.append((t_type, weight, rule, pat, hint, t_lang))
    return hard_rules, slop_tics


def build_style_profile(paths: list[Path], cfg: dict | None = None) -> dict:
    """Builds a raw-text-free statistical voice baseline from approved public samples."""
    if not paths:
        raise ValueError("Provide at least one sample file or directory.")
    sample_files: list[Path] = []
    for raw_p in paths:
        p = Path(raw_p)
        if not p.exists():
            raise FileNotFoundError(f"Style sample path not found: {p}")
        if is_personal_file_path(p, cfg=cfg):
            raise PermissionError("Refusing to build public style profile from personal compartment.")
        if p.is_dir():
            visited_dirs: set[tuple[int, int]] = set()
            for root_str, dirnames, filenames in os.walk(p, topdown=True, followlinks=True):
                root_p = Path(root_str)
                try:
                    st_r = os.stat(root_p.resolve(strict=True))
                    key_r = (st_r.st_dev, st_r.st_ino)
                    if key_r in visited_dirs:
                        dirnames[:] = []; continue
                    visited_dirs.add(key_r)
                except OSError:
                    dirnames[:] = []; continue
                kept_dirs: list[str] = []
                for d in sorted(dirnames):
                    dp = root_p / d
                    if security.is_link_or_junction(dp) and is_personal_file_path(dp, cfg=cfg):
                        raise PermissionError("Refusing to build public style profile from personal compartment.")
                    if is_personal_file_path(dp, cfg=cfg):
                        continue
                    kept_dirs.append(d)
                dirnames[:] = kept_dirs
                for fn in sorted(filenames):
                    child = root_p / fn
                    if child.suffix.lower() not in (".md", ".txt") or child.name.lower().startswith("inbox"):
                        continue
                    if security.is_link_or_junction(child) and is_personal_file_path(child, cfg=cfg):
                        raise PermissionError("Refusing to build public style profile from personal compartment.")
                    if not child.is_file() or is_personal_file_path(child, cfg=cfg):
                        continue
                    sample_files.append(child)
        elif p.is_file():
            sample_files.append(p)

    if not sample_files:
        raise ValueError("No eligible .md/.txt sample files found.")

    sent_lengths: list[int] = []
    para_lengths: list[int] = []
    all_tokens: list[str] = []
    punct_totals = {"comma": 0, "semicolon": 0, "colon": 0, "paren": 0, "question": 0, "exclamation": 0}
    for fp in sample_files:
        raw_txt = fp.read_text(encoding="utf-8", errors="replace")
        blocks = [(f"line {i}", ln) for i, ln in enumerate(raw_txt.splitlines(), start=1)]
        info = extract_prose_blocks(blocks)
        for _, txt in info["paragraphs"]:
            pw = _WORD_RE.findall(txt)
            all_tokens.extend(w.lower() for w in pw)
            if len(pw) >= 15:
                para_lengths.append(len(pw))
            for s in split_sentences(txt):
                sw = _WORD_RE.findall(s)
                if len(sw) >= 4:
                    sent_lengths.append(len(sw))
            punct_totals["comma"] += txt.count(","); punct_totals["semicolon"] += txt.count(";")
            punct_totals["colon"] += txt.count(":"); punct_totals["paren"] += txt.count("(") + txt.count(")")
            punct_totals["question"] += txt.count("?"); punct_totals["exclamation"] += txt.count("!")

    total_words = len(all_tokens)
    if total_words < 60:
        raise ValueError(f"Style profile needs at least 60 prose words; found {total_words}.")
    denom = total_words / 100.0
    mattr = compute_mattr(all_tokens, window=50)
    return {
        "version": 1, "sample_count": len(sample_files), "total_words": total_words,
        "total_sentences": len(sent_lengths),
        "avg_sentence_words": round((sum(sent_lengths) / len(sent_lengths)) if sent_lengths else 0.0, 2),
        "sentence_cv": round(_cv(sent_lengths), 3),
        "avg_paragraph_words": round((sum(para_lengths) / len(para_lengths)) if para_lengths else 0.0, 2),
        "paragraph_cv": round(_cv(para_lengths) if len(para_lengths) >= 4 else 0.0, 3),
        "mattr": round(mattr, 3) if mattr is not None else None,
        "punct_per_100w": {
            "comma": round(punct_totals["comma"] / denom, 2), "semicolon": round(punct_totals["semicolon"] / denom, 2),
            "colon": round(punct_totals["colon"] / denom, 2), "paren": round((punct_totals["paren"] / 2.0) / denom, 2),
            "question": round(punct_totals["question"] / denom, 2), "exclamation": round(punct_totals["exclamation"] / denom, 2),
        },
    }


def load_style_profile(path: Path, cfg: dict | None = None) -> dict:
    """Loads and validates a statistical voice profile JSON file."""
    p = Path(path)
    if is_personal_file_path(p, cfg=cfg):
        raise PermissionError("Refusing to load public validator asset from personal compartment.")
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("Style profile must be a JSON object.")
    if data.get("version") != 1:
        raise ValueError(f"Unsupported style profile version: {data.get('version')!r}")
    for key in ("avg_sentence_words", "sentence_cv", "punct_per_100w"):
        if key not in data:
            raise ValueError(f"Style profile missing required key: {key}")
    if not isinstance(data["punct_per_100w"], dict):
        raise ValueError("Style profile 'punct_per_100w' must be an object.")
    for key in ("avg_sentence_words", "sentence_cv"):
        val = data[key]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            raise ValueError(f"Style profile '{key}' must be a finite number.")
    if data.get("mattr") is not None:
        m_val = data["mattr"]
        if isinstance(m_val, bool) or not isinstance(m_val, (int, float)) or not math.isfinite(m_val):
            raise ValueError("Style profile 'mattr' must be a finite number or null.")
    for pk, pv in data["punct_per_100w"].items():
        if isinstance(pv, bool) or not isinstance(pv, (int, float)) or not math.isfinite(pv):
            raise ValueError(f"Style profile 'punct_per_100w.{pk}' must be a finite number.")
    return data


def compare_against_style_profile(detect_result: dict, profile: dict) -> dict:
    """Computes voice drift match_score (0-100) and metric deviations against a profile."""
    deviations: list[dict] = []
    penalty = 0.0
    checks = [
        ("avg_sentence_words", detect_result.get("avg_sentence_words"), profile.get("avg_sentence_words"), 6.0, 2.2, "Shift sentence length closer to your baseline."),
        ("sentence_cv", detect_result.get("sentence_cv"), profile.get("sentence_cv"), 0.14, 75.0, "Match your usual variation between short and long sentences."),
        ("mattr", detect_result.get("mattr"), profile.get("mattr"), 0.08, 120.0, "Lexical variety diverges from your sample baseline."),
    ]
    for metric, actual, base, tol, p_scale, note in checks:
        if actual is None or base is None:
            continue
        delta = round(float(actual) - float(base), 3)
        if abs(delta) > tol:
            penalty += min(25.0, (abs(delta) - tol) * p_scale)
            deviations.append({"metric": metric, "actual": actual, "baseline": base, "delta": delta, "note": note})

    act_punct = detect_result.get("punct_per_100w") or {}
    base_punct = profile.get("punct_per_100w") or {}
    for pk, tol, p_scale in (("semicolon", 1.2, 8.0), ("comma", 4.0, 2.5), ("colon", 1.8, 5.0), ("paren", 1.5, 6.0)):
        if pk not in act_punct or pk not in base_punct:
            continue
        delta = round(float(act_punct[pk]) - float(base_punct[pk]), 2)
        if abs(delta) > tol:
            penalty += min(15.0, (abs(delta) - tol) * p_scale)
            deviations.append({"metric": f"punct.{pk}", "actual": act_punct[pk], "baseline": base_punct[pk], "delta": delta, "note": f"{pk} rate differs from your baseline."})

    return {"match_score": round(max(0.0, min(100.0, 100.0 - penalty)), 1), "deviations": deviations}


def compare_detect_results(before: dict, after: dict) -> dict:
    """Computes before/after revision deltas between two analyze_prose results."""
    b_sc, a_sc = before.get("score"), after.get("score")
    if b_sc is None or a_sc is None:
        return {"score_delta": None, "cv_delta": None, "mattr_delta": None, "tics_delta": None, "resolved_types": [], "introduced_types": [], "verdict": "INCOMPARABLE"}
    b_types = {f["type"] for f in (before.get("slop_findings") or [])}
    a_types = {f["type"] for f in (after.get("slop_findings") or [])}
    score_delta = round(float(a_sc) - float(b_sc), 1)
    cv_delta = round(float(after.get("sentence_cv") or 0.0) - float(before.get("sentence_cv") or 0.0), 3)
    b_m, a_m = before.get("mattr"), after.get("mattr")
    mattr_delta = round(float(a_m) - float(b_m), 3) if (b_m is not None and a_m is not None) else None
    tics_delta = round(float(after.get("tics_per_100w") or 0.0) - float(before.get("tics_per_100w") or 0.0), 2)
    verdict = "IMPROVED" if score_delta > 0.5 else ("REGRESSED" if score_delta < -0.5 else "UNCHANGED")
    return {
        "score_delta": score_delta, "cv_delta": cv_delta, "mattr_delta": mattr_delta,
        "tics_delta": tics_delta, "resolved_types": sorted(b_types - a_types),
        "introduced_types": sorted(a_types - b_types), "verdict": verdict,
    }
