"""Bilingual (EN/ES) deterministic anti-slop, rhythm, and stylometry analyzer."""

from collections import Counter
import math
import re
import unicodedata

VALID_LANGS = ("auto", "en", "es")
VALID_REGISTERS = ("auto", "academic", "technical", "informal")

REGISTER_PROFILES: dict[str, dict[str, float | int]] = {
    "academic": {"tic_scale": 1.0, "target_cv": 0.38, "min_para_cv": 0.16, "trigram_min": 3, "mattr_target": 0.68, "semicolon_min": 3, "triad_min": 3, "natural_min": 85.0, "review_min": 70.0},
    "technical": {"tic_scale": 0.65, "target_cv": 0.25, "min_para_cv": 0.0, "trigram_min": 5, "mattr_target": 0.55, "semicolon_min": 4, "triad_min": 5, "natural_min": 80.0, "review_min": 65.0},
    "informal": {"tic_scale": 0.85, "target_cv": 0.30, "min_para_cv": 0.12, "trigram_min": 3, "mattr_target": 0.62, "semicolon_min": 3, "triad_min": 3, "natural_min": 82.0, "review_min": 68.0},
}

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_WORD_RE = re.compile(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9]+")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_TOC_DOTS_RE = re.compile(r"\.{3,}\s*\d+\s*$")
_INLINE_CODE_RE = re.compile(r"`[^`\n]{1,240}`")
_MD_LINK_RE = re.compile(r"\[([^\]\n]{1,200})\]\((?:https?://|/|#)[^)\n]{1,400}\)")
_URL_RE = re.compile(r"https?://\S{1,400}")
_CLI_PATH_RE = re.compile(r"(?:--[a-z][a-z0-9-]{1,32}|\b\w+\.(?:py|js|ts|json|jsonl|md|sql|db|yaml|yml|toml|sh|ps1)\b|\b(?:SQLite|FTS5|MCP|JSON|API|HTTP|HTTPS|CLI|WAL|OOXML|UTF-8|STDLIB)\b)")
_INFORMAL_ES_RE = re.compile(r"\b(?:bueno|pues|la verdad|o sea|digamos|checar|armar|jalar|onda|neta|tipo|chido|nomas|igual y|pa')\b", re.I)
_INFORMAL_EN_RE = re.compile(r"\b(?:honestly|pretty much|kind of|sort of|tbh|btw|stuff|things|cool|yeah|nope|wanna|gonna|actually|just)\b|\b(?:don't|can't|won't|isn't|aren't|it's|that's|i'm|we're|you're)\b", re.I)
_HTML_COMMENT_FULL_RE = re.compile(r"<!--[^>]{0,400}-->")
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
    return _ZERO_WIDTH_RE.sub("", text or "")


def _norm_basic(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", strip_zero_width(text))
    no_acc = "".join(c for c in nfkd if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", no_acc).strip().lower()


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
                in_frontmatter = True
                continue
        elif in_frontmatter:
            if stripped == "---":
                in_frontmatter = False
            continue

        if _FENCE_RE.match(stripped):
            flush_para()
            if not in_fence:
                fenced_blocks += 1
            in_fence = not in_fence
            prev_line_num = cur_line_num
            continue
        if in_fence:
            prev_line_num = cur_line_num
            continue
        if in_comment:
            if "-->" in stripped:
                in_comment = False
            prev_line_num = cur_line_num
            continue
        if stripped.startswith("<!--"):
            flush_para()
            in_comment = "-->" not in stripped
            prev_line_num = cur_line_num
            continue
        stripped = _HTML_COMMENT_FULL_RE.sub(" ", stripped).strip()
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
        inline_code_hits += len(_INLINE_CODE_RE.findall(stripped))
        stripped = _URL_RE.sub(" ", _MD_LINK_RE.sub(r"\1", _INLINE_CODE_RE.sub(" ", stripped)))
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
