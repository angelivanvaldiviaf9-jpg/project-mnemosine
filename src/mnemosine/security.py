"""Shared compartment constants, secret scrubbing, sanitization, and URL validation."""

import functools
import os
import posixpath
from pathlib import Path
import re
from typing import NamedTuple
import unicodedata

COMPARTMENTS_PUBLIC = ("style", "technical", "academic")
COMPARTMENTS_ALL = ("style", "technical", "academic", "personal")
VALID_SCOPES = ("one_off", "recurring", "global_rule", "contextual_exception")
ALLOWED_VALIDITIES = ("active", "historical", "superseded", "pending")
ALLOWED_FACT_TYPES = ("fact", "preference", "decision", "antibody", "quote")
ALLOWED_EPISODE_STATES = ("active", "historical", "superseded")

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff\u00ad\u034f\ufe0e\ufe0f]")
_UNICODE_BREAKS_RE = re.compile(r"[\r\n\x0b\x0c\x1c-\x1e\u0085\u2028\u2029]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_META_KEY_NAMES = frozenset(
    {
        "scope",
        "status",
        "validity",
        "supersedes",
        "confidence",
        "alcance",
        "estado",
        "vigencia",
        "confianza",
    }
)
_COLON_TOKEN_RE = re.compile(r"([^\s:：\ufe13\ufe55]+)(\s*)[:：\ufe13\ufe55]")
_RESERVED_PROJECT_RE = re.compile(r"^\s*(consolidation|consolidacion|expired|caducado)\b", re.I)
_DEFAULT_COMPARTMENTS = {
    "style": ["style/"],
    "academic": ["academic/"],
    "personal": ["personal/"],
    "technical": ["technical/"],
}
_EXCLUDED_DIR_PARTS = {"backups", "trash", "papelera", "benchmarks_out", "__pycache__"}
_PERSONAL_STEM_PREFIXES = (
    "personal-", "personal_", "private-", "private_", "privado-", "privado_",
    "inbox-personal", "inbox-privado",
)
_COMPARTMENT_KEY_ALIASES = {"estilo": "style", "tecnico": "technical", "escuela": "academic", "privado": "personal"}
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


_PERSONAL_QUEUE_PATH_RE = re.compile(r"(?:^|[\s\"'`(\[/\\])(?:personal|privado)[/\\]", re.I)
_PRIV_QUEUE_UID_RE = re.compile(r"\bpriv:[a-f0-9]{16}(?::\d+)?\b", re.I)


def is_link_or_junction(p: Path) -> bool:
    """Returns True for symlinks and Windows NTFS junctions (Python 3.10+)."""
    if p.is_symlink():
        return True
    fn = getattr(p, "is_junction", None)
    if callable(fn):
        return bool(fn())
    if os.name == "nt":
        try:
            st = os.lstat(p)
            attrs = getattr(st, "st_file_attributes", 0)
            tag = getattr(st, "st_reparse_tag", 0)
            if (attrs & 0x0400) and (tag == 0xA0000003 or tag == 0):
                return True
        except OSError:
            return False
    return False


def _normalize_rel_mem_path(rel_to_memory: str) -> str | None:
    if isinstance(rel_to_memory, str) and rel_to_memory:
        if (
            "\\" not in rel_to_memory
            and "//" not in rel_to_memory
            and not rel_to_memory.startswith("/")
            and not rel_to_memory.endswith("/")
        ):
            parts = rel_to_memory.split("/")
            if "." not in parts and ".." not in parts:
                return rel_to_memory.lower()
    raw_p = str(rel_to_memory or "").replace("\\", "/").strip("/")
    if not raw_p:
        return None
    raw_parts = [seg for seg in raw_p.split("/") if seg]
    if not raw_parts or ".." in raw_parts:
        return None
    norm = posixpath.normpath("/".join(raw_parts)).strip("/").lower()
    if not norm or norm == "." or norm.startswith(".."):
        return None
    return norm


class _CompiledCompartments(NamedTuple):
    rel_personal_inbox: str | None
    dir_map: dict[str, tuple[str, ...]]
    file_map: dict[str, frozenset[str]]


@functools.lru_cache(maxsize=64)
def _compile_compartment_rules(
    mem_dir_str: str,
    ws_root_str: str,
    priv_inbox_str: str,
    comp_items: tuple[tuple[str, tuple[str, ...]], ...],
) -> _CompiledCompartments:
    rel_personal_inbox: str | None = None
    if priv_inbox_str and mem_dir_str:
        try:
            mem_res = Path(mem_dir_str).resolve(strict=False)
            inb_p = Path(priv_inbox_str)
            if inb_p.is_absolute():
                inb_res = inb_p.resolve(strict=False)
            else:
                base_inb = Path(ws_root_str).resolve(strict=False) if ws_root_str else mem_res
                inb_res = (base_inb / inb_p).resolve(strict=False)
            if inb_res.is_relative_to(mem_res):
                rel_personal_inbox = _normalize_rel_mem_path(inb_res.relative_to(mem_res).as_posix())
        except OSError:
            rel_personal_inbox = None

    dir_sets: dict[str, set[str]] = {c: set() for c in ("personal", "style", "academic", "technical")}
    file_sets: dict[str, set[str]] = {c: set() for c in ("personal", "style", "academic", "technical")}
    for raw_k, raw_pats in comp_items:
        norm_k = normalize_text(raw_k).strip()
        comp_name = _COMPARTMENT_KEY_ALIASES.get(norm_k, norm_k)
        if comp_name not in dir_sets:
            continue
        for raw_pat in raw_pats:
            pat = raw_pat.replace("\\", "/").strip().lower()
            if not pat:
                continue
            norm_pat = _normalize_rel_mem_path(pat)
            if not norm_pat:
                continue
            if pat.endswith("/"):
                dir_sets[comp_name].add(norm_pat)
            else:
                file_sets[comp_name].add(norm_pat)
    return _CompiledCompartments(
        rel_personal_inbox=rel_personal_inbox,
        dir_map={c: tuple(sorted(vals, key=len, reverse=True)) for c, vals in dir_sets.items()},
        file_map={c: frozenset(vals) for c, vals in file_sets.items()},
    )


def _get_compiled_rules(cfg: dict) -> _CompiledCompartments:
    mem_dir_str = str(cfg.get("memory_dir") or "")
    ws_root_str = str(cfg.get("workspace_root") or "")
    priv_inbox_str = str((cfg.get("inbox_by_compartment") or {}).get("personal") or "")
    raw_comp_map = cfg.get("compartments") or _DEFAULT_COMPARTMENTS
    comp_items = tuple(
        (str(raw_k), tuple(sorted(str(p) for p in raw_pats)) if isinstance(raw_pats, set) else tuple(str(p) for p in raw_pats))
        for raw_k, raw_pats in raw_comp_map.items()
        if isinstance(raw_pats, (list, tuple, set))
    )
    return _compile_compartment_rules(mem_dir_str, ws_root_str, priv_inbox_str, comp_items)


def _is_personal_norm_parts(p_low: str, parts: list[str], rules: _CompiledCompartments | None) -> bool:
    last = parts[-1]
    dot = last.rfind(".")
    stem = last[:dot] if dot > 0 else last
    if (
        "personal" in parts[:-1]
        or "privado" in parts[:-1]
        or stem in ("personal", "privado")
        or stem.startswith(_PERSONAL_STEM_PREFIXES)
    ):
        return True
    if rules is None:
        return False
    if rules.rel_personal_inbox and p_low == rules.rel_personal_inbox:
        return True
    if p_low in rules.file_map["personal"] or (len(parts) == 1 and parts[0] in rules.file_map["personal"]):
        return True
    if any(p_low == d or p_low.startswith(d + "/") for d in rules.dir_map["personal"]):
        return True
    return False


def is_personal_rel_path(rel_to_memory: str, cfg: dict | None = None) -> bool:
    """Extension-agnostic personal compartment check for symlink/junction audits."""
    p_low = _normalize_rel_mem_path(rel_to_memory)
    if not p_low:
        return False
    parts = [seg for seg in p_low.split("/") if seg]
    if not parts:
        return False
    rules = _get_compiled_rules(cfg) if cfg else None
    return _is_personal_norm_parts(p_low, parts, rules)


def is_personal_queue_entry(
    obj: dict | None,
    text: str,
    cfg: dict | None = None,
    extra_hints: tuple[str, ...] = (),
) -> bool:
    """Shared fail-closed personal filter for consolidation queue and SessionStart hook."""
    if isinstance(obj, dict):
        raw_comp = normalize_text(strip_zero_width(str(obj.get("compartment") or ""))).strip()
        if _COMPARTMENT_KEY_ALIASES.get(raw_comp, raw_comp) == "personal" or bool(obj.get("is_personal")):
            return True
        path_val = strip_zero_width(str(obj.get("path") or obj.get("file") or "")).replace("\\", "/").strip()
        if path_val:
            p_low = normalize_text(path_val)
            if _PERSONAL_QUEUE_PATH_RE.search(p_low) or any(pref in p_low for pref in _PERSONAL_STEM_PREFIXES):
                return True
            if is_personal_rel_path(path_val, cfg):
                return True
            if cfg:
                for raw_k, raw_pats in (cfg.get("compartments") or {}).items():
                    nk = normalize_text(str(raw_k)).strip()
                    if _COMPARTMENT_KEY_ALIASES.get(nk, nk) != "personal" or not isinstance(raw_pats, (list, tuple, set)):
                        continue
                    for rp in raw_pats:
                        pat = normalize_text(str(rp).replace("\\", "/").strip())
                        if pat and pat in p_low:
                            return True
    norm_txt = normalize_text(strip_zero_width(text))
    if not norm_txt:
        return False
    if extra_hints and any(pk in norm_txt for pk in extra_hints):
        return True
    if _PERSONAL_QUEUE_PATH_RE.search(norm_txt) or _PRIV_QUEUE_UID_RE.search(norm_txt):
        return True
    if any(pref in norm_txt for pref in _PERSONAL_STEM_PREFIXES):
        return True
    if cfg:
        inbox_priv = (cfg.get("inbox_by_compartment") or {}).get("personal")
        if inbox_priv:
            inb_p = str(inbox_priv).replace("\\", "/")
            mem_cfg = cfg.get("memory_dir")
            candidates_inb = [Path(inb_p).name]
            if mem_cfg:
                try:
                    mem_r = Path(mem_cfg).resolve(strict=False)
                    inb_r = Path(inbox_priv).resolve(strict=False)
                    if inb_r.is_relative_to(mem_r):
                        candidates_inb.append(inb_r.relative_to(mem_r).as_posix())
                except OSError:
                    pass
            for cand_i in candidates_inb:
                ni = normalize_text(cand_i).strip()
                if ni and len(ni) >= 4 and ni != "inbox.md" and ni in norm_txt:
                    return True
        for raw_k, raw_pats in (cfg.get("compartments") or {}).items():
            nk = normalize_text(str(raw_k)).strip()
            if _COMPARTMENT_KEY_ALIASES.get(nk, nk) != "personal" or not isinstance(raw_pats, (list, tuple, set)):
                continue
            for rp in raw_pats:
                pat = normalize_text(str(rp).replace("\\", "/").strip())
                if pat and pat in norm_txt:
                    return True
    return False

_SECRET_PATTERN_SPECS = (
    (
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.S,
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[^\n]*(?:\n(?![ \t]*\n)[^\n]*)*",
        0,
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        r"\bssh-(?:rsa|ed25519|dss)\s+[A-Za-z0-9+/=]{32,}(?:\s+[^\s\n]+)?",
        0,
        "[REDACTED_SSH_KEY]",
    ),
    (
        r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b",
        0,
        "[REDACTED_JWT]",
    ),
    (
        r"\b(?:sk-(?:proj-|ant-[A-Za-z0-9_\-]{1,32}-)?[A-Za-z0-9_\-]{16,}|"
        r"(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}|"
        r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
        r"glpat-[A-Za-z0-9_\-=]{16,}|npm_[A-Za-z0-9]{20,}|hf_[A-Za-z0-9]{20,}|"
        r"pypi-[A-Za-z0-9_\-]{20,}|SG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}|"
        r"AIza[0-9A-Za-z_\-]{30,}|xox[baprs]-[0-9A-Za-z\-]{10,}|"
        r"(?:AKIA|ASIA)[0-9A-Z]{16})\b",
        0,
        "[REDACTED_SECRET]",
    ),
    (
        r"\b(Bearer\s+)(?![\[<])[A-Za-z0-9._\-+/=]{12,}",
        re.I,
        r"\1[REDACTED_TOKEN]",
    ),
    (
        r"\b(Authorization\s*:\s*Basic\s+)(?![\[<])[A-Za-z0-9+/]{8,}={0,2}\b",
        re.I,
        r"\1[REDACTED_BASIC_AUTH]",
    ),
    (
        r"\b(Basic\s+)(?=[A-Za-z0-9+/=]*[0-9+/=])(?![\[<])[A-Za-z0-9+/]{12,}={0,2}\b",
        re.I,
        r"\1[REDACTED_BASIC_AUTH]",
    ),
    (
        r"(?<![A-Za-z0-9+.\-])([a-zA-Z][a-zA-Z0-9+.\-]{0,15}://)(?![\[<])(?:[^/\s:@]*):([^/\s@]+)@",
        0,
        r"\1[REDACTED_CREDS]@",
    ),
    (
        r"\b((?:[A-Za-z0-9_]{0,40}?(?:password|passwd|pwd|api[_-]?key|secret[_-]?key|"
        r"client[_-]?secret|access[_-]?token|auth[_-]?token|refresh[_-]?token|private[_-]?key)|"
        r"aws_secret_access_key|secret)['\"]?\s*[:=]\s*(['\"`]))"
        r"(?![\[<])(?!(?:true|false|null|none)\2)(?!(?-i:[A-Z]+(?:_[A-Z0-9]+){2,})\2)((?:(?!\2)[^\n]){6,})(\2)",
        re.I,
        r"\1[REDACTED_SECRET]\4",
    ),
    (
        r"\b((?:[A-Za-z0-9_]{0,40}?(?:password|passwd|pwd|api[_-]?key|secret[_-]?key|"
        r"client[_-]?secret|access[_-]?token|auth[_-]?token|refresh[_-]?token|private[_-]?key)|"
        r"aws_secret_access_key|secret)['\"]?\s*[:=]\s*)"
        r"(?![\[<'\"`])(?!(?:true|false|null|none)\b)(?!(?-i:[A-Z]+(?:_[A-Z0-9]+){2,})\b)([^\s'\"`,;&|}\]>\n]{6,})",
        re.I,
        r"\1[REDACTED_SECRET]",
    ),
    (
        r"\b((?:my\s+|mi\s+)?(?:password|passwd|contrase[nñ]a)\s+(?:is|was|es|era)\s+['\"`]?)"
        r"(?![\[<])([^\s'\"`,.;&|}\]>\n]{4,})",
        re.I,
        r"\1[REDACTED_SECRET]",
    ),
)

_SECRET_PATTERNS_CACHE: tuple[tuple[re.Pattern, str], ...] | None = None
_SAFE_REDIRECT_HANDLER_CLS: type | None = None


def _get_secret_patterns() -> tuple[tuple[re.Pattern, str], ...]:
    global _SECRET_PATTERNS_CACHE
    if _SECRET_PATTERNS_CACHE is None:
        _SECRET_PATTERNS_CACHE = tuple(
            (re.compile(pat, flags), repl) for pat, flags, repl in _SECRET_PATTERN_SPECS
        )
    return _SECRET_PATTERNS_CACHE


def strip_zero_width(text: str) -> str:
    """Removes invisible zero-width formatting characters before security/tag checks."""
    if not text:
        return ""
    return _ZERO_WIDTH_RE.sub("", text) if _ZERO_WIDTH_RE.search(text) else text


def scrub_secrets(text: str) -> tuple[str, int]:
    """Redacts private key blocks, API tokens, and URL credentials before persistence.

    Zero-width formatting characters are always removed, even when no secret
    pattern matches, so stored `text`/`text_norm` never carry invisible
    characters that would break FTS matching or tag/delimiter checks.
    """
    if not text:
        return "", 0
    candidate = strip_zero_width(text)
    cleaned = candidate
    total = 0
    for pattern, replacement in _get_secret_patterns():
        cleaned, n = pattern.subn(replacement, cleaned)
        total += n
    if total == 0:
        return candidate, 0
    return cleaned, total


def normalize_text(text: str) -> str:
    if not text:
        return ""
    if text.isascii():
        return text.lower()
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def _neutralize_meta_colons(text: str) -> str:
    def _repl(m: re.Match) -> str:
        folded = re.sub(r"[^a-z]", "", normalize_text(m.group(1)))
        if any(folded.endswith(k) for k in _META_KEY_NAMES):
            return f"{m.group(1)}{m.group(2)}="
        return m.group(0)

    return _COLON_TOKEN_RE.sub(_repl, text)


def sanitize_free_text(
    text: str,
    *,
    single_line: bool = True,
    escape_pipes: bool = False,
    escape_brackets: bool = False,
    neutralize_meta: bool = False,
) -> str:
    """Strips control chars, normalizes Unicode breaks, and prevents metadata/structure forging."""
    if not text:
        return ""
    s = _UNICODE_BREAKS_RE.sub("\n", str(text))
    s = _CONTROL_CHARS_RE.sub("", s)
    if single_line:
        s = re.sub(r"\s*\n+\s*", " ", s).strip()
        if s.startswith("#"):
            s = "\\" + s
    else:
        s = re.sub(r"(?m)^(\s*)#", r"\1\\#", s).strip()
    if escape_pipes:
        s = s.replace("|", "/")
    if escape_brackets:
        s = s.replace("[", "(").replace("]", ")")
    if neutralize_meta:
        s = _neutralize_meta_colons(s)
    return s


def classify_compartment(rel_to_memory: str, cfg: dict) -> str | None:
    p_low = _normalize_rel_mem_path(rel_to_memory)
    if not p_low:
        return None
    if p_low.endswith((".db", ".db-wal", ".db-shm", ".docx", ".pdf", ".pyc", ".png", ".jpg", ".html", ".log", ".lock", ".tmp")):
        return None
    parts = [seg for seg in p_low.split("/") if seg]
    if not parts or ".." in parts:
        return None
    if any(seg in _EXCLUDED_DIR_PARTS for seg in parts[:-1]) or parts[-1] == "consolidator_state.json":
        return None
    rules = _get_compiled_rules(cfg)
    if _is_personal_norm_parts(p_low, parts, rules):
        return "personal"

    for comp_name in ("style", "academic", "technical"):
        if p_low in rules.file_map[comp_name] or (len(parts) == 1 and parts[0] in rules.file_map[comp_name]):
            return comp_name

    best_match: tuple[int, str] | None = None
    for comp_name in ("style", "academic", "technical"):
        for d in rules.dir_map[comp_name]:
            if p_low == d or p_low.startswith(d + "/"):
                if best_match is None or len(d) > best_match[0]:
                    best_match = (len(d), comp_name)
    if best_match is not None:
        return best_match[1]
    if len(parts) >= 2:
        return None
    return "technical"


def validate_endpoint_url(url: str, *, allow_insecure_remote: bool = False) -> str:
    """Allows HTTPS everywhere and HTTP only on loopback unless explicitly opted in."""
    from urllib.parse import urlparse

    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("Endpoint URL must not be empty.")
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not parsed.netloc or not host:
        raise ValueError(f"Invalid endpoint URL: {cleaned[:120]}")
    if scheme == "https":
        return cleaned
    if scheme == "http":
        env_opt_in = os.environ.get("MNEMOSINE_ALLOW_INSECURE_HTTP", "").strip().lower() in ("1", "true", "yes")
        if host in _LOOPBACK_HOSTS or allow_insecure_remote or env_opt_in:
            return cleaned
        raise ValueError(
            f"Refusing insecure HTTP endpoint to non-loopback host '{host}'. "
            "Use HTTPS or set MNEMOSINE_ALLOW_INSECURE_HTTP=1 explicitly."
        )
    raise ValueError(f"Disallowed URL scheme '{scheme}' in endpoint URL.")


def _get_safe_redirect_handler_cls() -> type:
    global _SAFE_REDIRECT_HANDLER_CLS
    if _SAFE_REDIRECT_HANDLER_CLS is None:
        import urllib.error
        import urllib.request
        from urllib.parse import urlparse

        class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
            """Re-validates redirect targets, blocks HTTPS->HTTP downgrade, and strips auth on host change."""

            def redirect_request(self, req, fp, code, msg, headers, newurl):
                old_parsed = urlparse(req.full_url)
                new_parsed = urlparse(newurl)
                if old_parsed.scheme.lower() == "https" and new_parsed.scheme.lower() != "https":
                    raise urllib.error.HTTPError(
                        newurl, code, f"Blocked insecure redirect downgrade to {new_parsed.scheme}", headers, fp
                    )
                try:
                    validate_endpoint_url(newurl)
                except ValueError as exc:
                    raise urllib.error.HTTPError(newurl, code, f"Blocked redirect target: {exc}", headers, fp) from None
                new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
                if new_req is None:
                    return None
                old_origin = (old_parsed.scheme.lower(), (old_parsed.hostname or "").lower(), old_parsed.port)
                new_origin = (new_parsed.scheme.lower(), (new_parsed.hostname or "").lower(), new_parsed.port)
                if old_origin != new_origin:
                    for hdr_name in list(new_req.headers.keys()):
                        if hdr_name.lower() == "authorization":
                            del new_req.headers[hdr_name]
                    for hdr_name in list(new_req.unredirected_hdrs.keys()):
                        if hdr_name.lower() == "authorization":
                            del new_req.unredirected_hdrs[hdr_name]
                return new_req

        _SAFE_REDIRECT_HANDLER_CLS = _SafeRedirectHandler
    return _SAFE_REDIRECT_HANDLER_CLS


def urlopen_safe(req, *, timeout: int = 120):
    """Opens HTTP(S) requests with redirect re-validation and cross-origin auth stripping."""
    import urllib.request

    validate_endpoint_url(req.full_url)
    handler_cls = _get_safe_redirect_handler_cls()
    opener = urllib.request.build_opener(handler_cls())
    return opener.open(req, timeout=timeout)


def __getattr__(name: str):
    if name == "_SECRET_PATTERNS":
        return _get_secret_patterns()
    if name == "_SafeRedirectHandler":
        return _get_safe_redirect_handler_cls()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
