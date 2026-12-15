"""Deterministic lexical normalization shared by FTS and retrieval callers."""

from __future__ import annotations

import io
import logging
import re
import warnings
from collections.abc import Iterable
from contextlib import contextmanager, redirect_stdout
from dataclasses import dataclass
from importlib import import_module
from threading import Lock
from typing import Any, Iterator

_UNLOADED = object()
_jieba: Any = _UNLOADED
_initialized_module: Any | None = None
_JIEBA_LOCK = Lock()


@contextmanager
def _quiet_jieba() -> Iterator[None]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        warnings.filterwarnings("ignore", message=r".*pkg_resources.*", category=Warning)
        with redirect_stdout(io.StringIO()):
            yield


def _get_jieba() -> Any | None:
    global _jieba
    if _jieba is _UNLOADED:
        with _JIEBA_LOCK:
            if _jieba is _UNLOADED:
                with _quiet_jieba():
                    try:
                        _jieba = import_module("jieba")
                    except ImportError:
                        _jieba = None
    module = _jieba
    if module is not None:
        _ensure_jieba_initialized(module)
    return module


def _ensure_jieba_initialized(module: Any) -> None:
    global _initialized_module
    if _initialized_module is module:
        return
    with _JIEBA_LOCK:
        if _initialized_module is module:
            return
        with _quiet_jieba():
            set_log_level = getattr(module, "setLogLevel", None)
            if set_log_level is not None:
                set_log_level(logging.ERROR)
            initialize = getattr(module, "initialize", None)
            if initialize is not None:
                initialize()
        _initialized_module = module


def warmup() -> None:
    _get_jieba()

_LATIN_OR_CODE = re.compile(r"[a-z0-9_]+")
_CJK_RUN = re.compile(r"[一-鿿]+")
_QUALIFIED_IDENTIFIER = re.compile(
    r"(?<![a-z0-9_])(?P<prefix>[a-z][a-z0-9.]*)"
    r"(?P<separator>/)"
    r"(?P<name>[a-z][a-z0-9_-]*(?:/[a-z][a-z0-9_-]*)*)(?![a-z0-9_/])",
    re.I,
)
_QUALIFIED_BOUNDARY_IDENTIFIER = re.compile(
    r"(?<![a-z0-9_])(?P<prefix>[a-z][a-z0-9.]*)"
    r"(?P<separator>[-_]|[ \t]+)"
    r"(?P<name>[a-z][a-z0-9_-]*)(?![a-z0-9_/])",
    re.I,
)
_QUALIFIED_IDENTIFIER_PATTERNS = (_QUALIFIED_IDENTIFIER, _QUALIFIED_BOUNDARY_IDENTIFIER)
_COMPACT_QUALIFIED_IDENTIFIER = re.compile(
    # Automatic compact extraction is intentionally narrower than the public
    # parser.  A one-letter namespace followed by a lower-case entity is the
    # only unambiguous compact form; otherwise ordinary CamelCase (notably
    # ``LinkedIn``) would become a false qualified-code query.
    r"(?<![A-Za-z0-9_])(?P<value>[A-Z][a-z][a-z0-9_]*)(?![A-Za-z0-9_])"
)
_NAMESPACE_WILDCARD = re.compile(
    r"(?<![a-z0-9_])(?P<prefix>[a-z][a-z0-9.]*)\s*/\s*\*(?![a-z0-9_])",
    re.I,
)
_MULTIWORD_RUN = re.compile(r"[a-z0-9_]+(?:\s+[a-z0-9_]+)+", re.I)
_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for", "from",
    "content", "contents", "detail", "details", "find", "how", "i", "in", "is", "of", "on", "or", "should", "the", "to",
    "what", "when", "where",
    "which", "who", "why", "with",
})
_CJK_STOPWORDS = frozenset({
    "为什么", "怎么", "什么", "哪些", "如何", "总是", "一下", "需要", "注意", "以及", "是否", "可以",
    "存在", "没有", "关于", "的", "了", "是", "在", "和", "与", "中", "对", "于", "吗", "呢", "有",
    "这", "那", "为", "什", "么",
})
_CJK_STOPWORD_PHRASES = re.compile("|".join(re.escape(word) for word in sorted(
    (word for word in _CJK_STOPWORDS if len(word) > 1), key=len, reverse=True,
)))
_CJK_STOPWORD_SINGLE = re.compile(
    r"(?<![\u4e00-\u9fff])[" + "".join(word for word in _CJK_STOPWORDS if len(word) == 1) + r"](?![\u4e00-\u9fff])"
)
_RAW_PREFIX_MIN_LENGTH = 3
@dataclass(frozen=True)
class QualifiedIdentifier:
    """Query-time representation of a namespace-qualified entity.

    The raw document and its index remain untouched.  All boundary spellings
    are derived here so callers can search ``N/auth`` and ``Nauth`` as the same
    entity while preserving separators inside the entity name itself.
    """

    prefix_segments: tuple[str, ...]
    name_segments: tuple[str, ...]
    canonical_id: str
    aliases: tuple[str, ...]
    raw_forms: tuple[str, ...]


@dataclass(frozen=True)
class NamespaceWildcard:
    """Query-time discovery intent for every entity in one namespace."""

    prefix_segments: tuple[str, ...]
    canonical_prefix: str
    aliases: tuple[str, ...]


@dataclass(frozen=True)
class LexicalQueryPlan:
    """Language-separated lexical signals used by recovery/discovery."""

    latin_terms: tuple[str, ...]
    cjk_terms: tuple[str, ...]
    qualified_identifiers: tuple[QualifiedIdentifier, ...]
    namespace_wildcards: tuple[NamespaceWildcard, ...]

    @property
    def discovery_intent(self) -> bool:
        return bool(self.namespace_wildcards)


def _namespace_wildcard_from_parts(prefix: str, raw: str) -> NamespaceWildcard:
    segments = tuple(part.casefold() for part in prefix.split(".") if part)
    if not segments:
        raise ValueError("namespace wildcard requires a prefix")
    canonical = ".".join(segments)
    forms = (
        f"{prefix}/*",
        f"{prefix} / *",
        f"{prefix.casefold()}/*",
        canonical,
    )
    return NamespaceWildcard(segments, canonical, tuple(dict.fromkeys((raw.strip(), *forms))))


def parse_namespace_wildcard(value: str) -> NamespaceWildcard:
    """Parse ``prefix/*`` without turning the prefix into an FTS token."""

    raw = value.strip().strip("`[](){}<>").rstrip(".,:;!?\u3002\uff1f\uff01")
    match = _NAMESPACE_WILDCARD.fullmatch(raw)
    if not match:
        raise ValueError(f"invalid namespace wildcard: {value!r}")
    return _namespace_wildcard_from_parts(match.group("prefix"), raw)


def extract_namespace_wildcards(text: str) -> list[NamespaceWildcard]:
    """Extract wildcard discovery intents while preserving query order."""

    values: list[NamespaceWildcard] = []
    seen: set[str] = set()
    for match in _NAMESPACE_WILDCARD.finditer(text):
        wildcard = _namespace_wildcard_from_parts(match.group("prefix"), match.group(0))
        if wildcard.canonical_prefix not in seen:
            seen.add(wildcard.canonical_prefix)
            values.append(wildcard)
    return values


def is_safe_compact_qualified_identifier(value: str) -> bool:
    """Return whether a complete token can use the compact alias form.

    Compact namespace identifiers start with an uppercase letter; lowercase
    words must remain intact rather than being split into a namespace prefix.
    """

    candidate = value.strip()
    return re.fullmatch(r"[A-Z][a-z][a-z0-9_]*", candidate) is not None


def plan_query(text: str) -> LexicalQueryPlan:
    """Build separated Latin/CJK and qualified/discovery query signals."""

    lowered = text.casefold()
    latin_terms = tuple(value for value in _LATIN_OR_CODE.findall(lowered) if value not in _STOPWORDS)
    cjk_terms: list[str] = []
    for run in _CJK_RUN.findall(lowered):
        cjk_terms.extend(run if len(run) == 1 else (run[index : index + 2] for index in range(len(run) - 1)))
    return LexicalQueryPlan(
        latin_terms=latin_terms,
        cjk_terms=tuple(cjk_terms),
        qualified_identifiers=tuple(extract_qualified_identifiers(text)),
        namespace_wildcards=tuple(extract_namespace_wildcards(text)),
    )


def _qualified_identifier_from_parts(prefix: str, name: str, raw: str) -> QualifiedIdentifier:
    prefix_segments = tuple(part.casefold() for part in prefix.split(".") if part)
    name_segments = tuple(part.casefold() for part in name.split("/") if part)
    if not prefix_segments or not name_segments:
        raise ValueError("qualified identifier requires a prefix and a name")
    normalized_prefix = ".".join(prefix_segments)
    normalized_name = "/".join(name_segments)
    canonical_id = f"{normalized_prefix}/{normalized_name}"
    display_prefix = ".".join(part for part in prefix.split(".") if part)
    display_name = "/".join(part for part in name.split("/") if part)
    boundary_forms = (
        f"{display_prefix}/{display_name}",
        f"{display_prefix} {display_name}",
        f"{display_prefix}{display_name}",
        f"{display_prefix}-{display_name}",
        f"{display_prefix}_{display_name}",
    )
    aliases: list[str] = []
    for value in (raw.strip(), *boundary_forms, *(item.casefold() for item in boundary_forms), canonical_id):
        if value and value not in aliases:
            aliases.append(value)
    return QualifiedIdentifier(prefix_segments, name_segments, canonical_id, tuple(aliases), tuple(aliases))


def parse_qualified_identifier(value: str) -> QualifiedIdentifier:
    """Parse one qualified identifier and normalize only its boundary.

    Explicit slash, whitespace, hyphen, and underscore forms are losslessly
    parsed.  A compact form uses a camel-case boundary when present, otherwise
    the first character is the namespace boundary (the ``Nauth`` form).
    """

    raw = value.strip().strip("`*_[](){}<>").rstrip(".,:;!?\u3002\uff1f\uff01")
    match = next(
        (
            matched
            for pattern in _QUALIFIED_IDENTIFIER_PATTERNS
            if (matched := pattern.fullmatch(raw)) is not None
        ),
        None,
    )
    if match:
        return _qualified_identifier_from_parts(match.group("prefix"), match.group("name"), raw)
    if not raw or any(character.isspace() for character in raw) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", raw):
        raise ValueError(f"invalid qualified identifier: {value!r}")
    boundary = next((match.start() for match in re.finditer(r"(?<=[a-z0-9])(?=[A-Z])", raw)), None)
    if boundary is None:
        if len(raw) < 3:
            raise ValueError(f"invalid compact qualified identifier: {value!r}")
        boundary = 1
    return _qualified_identifier_from_parts(raw[:boundary], raw[boundary:], raw)


def extract_qualified_identifiers(text: str) -> list[QualifiedIdentifier]:
    """Extract deterministic qualified identifiers from a query or passage."""

    values: list[QualifiedIdentifier] = []
    seen: set[str] = set()
    matches = sorted(
        (
            match
            for pattern in _QUALIFIED_IDENTIFIER_PATTERNS
            for match in pattern.finditer(text)
        ),
        key=lambda match: (match.start(), match.end()),
    )
    for match in matches:
        if (match.group("separator").isspace()
                and (len(match.group("prefix")) != 1 or match.group("prefix").casefold() in _STOPWORDS)):
            continue
        try:
            identifier = _qualified_identifier_from_parts(match.group("prefix"), match.group("name"), match.group(0))
        except ValueError:
            continue
        if identifier.canonical_id not in seen:
            seen.add(identifier.canonical_id)
            values.append(identifier)
    # Once an explicit boundary form exists in a passage, ordinary title-case
    # words such as ``Authentication`` must not be split as ``a/uthentication``.
    # A compact alias is accepted only when it is the complete query/fragment;
    # doing this for every CamelCase or title-case word inside prose would make
    # ``Suitelet script`` and similar natural-language questions look like
    # qualified-code queries.
    stripped = text.strip()
    if not re.search(r"[A-Za-z0-9]/[A-Za-z0-9]|[A-Za-z0-9][-_][A-Za-z0-9]", text) and _COMPACT_QUALIFIED_IDENTIFIER.fullmatch(stripped):
        try:
            compact_identifier = parse_qualified_identifier(stripped)
        except ValueError:
            compact_identifier = None
        if compact_identifier is not None and compact_identifier.canonical_id not in seen:
            seen.add(compact_identifier.canonical_id)
            values.append(compact_identifier)
    return values


def qualified_identifier_aliases(value: str | QualifiedIdentifier) -> tuple[str, ...]:
    """Return query-time aliases for one qualified identifier."""

    return value.aliases if isinstance(value, QualifiedIdentifier) else parse_qualified_identifier(value).aliases


def qualified_identifier_fts_query(value: str | QualifiedIdentifier) -> str:
    """Build an OR query for one identifier's boundary and compact aliases."""

    identifier = value if isinstance(value, QualifiedIdentifier) else parse_qualified_identifier(value)
    segments = [*identifier.prefix_segments, *identifier.name_segments]
    segment_query = _fts_expression(segments, "AND")
    phrase_query = f'"{" ".join(segments)}"'
    compact = "".join(segments).replace(chr(34), chr(34) * 2)
    return f'({segment_query} OR {phrase_query} OR "{compact}")'


def edit_distance(left: str, right: str) -> int:
    if len(left) < len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for index, left_char in enumerate(left, 1):
        current = [index]
        for inner, right_char in enumerate(right, 1):
            current.append(
                min(
                    previous[inner] + 1,
                    current[inner - 1] + 1,
                    previous[inner - 1] + (left_char != right_char),
                )
            )
        previous = current
    return previous[-1]


def code_tokens(text: str) -> list[str]:
    """Return identifiers and their stable code-name components."""
    lowered = _NAMESPACE_WILDCARD.sub(" ", text)
    values: list[str] = []
    for identifier in re.findall(r"[A-Za-z0-9]+(?:[_./-][A-Za-z0-9]+)*", lowered):
        values.append(identifier.casefold())
        parts = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])", " ", identifier)
        atoms = [part.casefold() for part in re.split(r"[_./-]+|\s+", parts) if part]
        values.extend(atoms)
        values.extend(part.casefold() for part in re.findall(r"[A-Za-z]+|[0-9]+", identifier))
        if "/" in identifier:
            segments = [part.casefold() for part in identifier.split("/") if part]
            values.extend(("/".join(segments), "".join(segments)))
            if len(segments) > 2 and len(segments[0]) == 1:
                values.append("/".join(segments[1:]))
    return list(dict.fromkeys(value for value in values if value not in _STOPWORDS))


def cjk_tokens(text: str) -> list[str]:
    """Use optional jieba terms plus deterministic CJK bigrams."""
    if not _CJK_RUN.search(text):
        return []
    values: list[str] = []
    module = _get_jieba()
    if module is not None:
        values.extend(
            token.casefold()
            for token in module.cut_for_search(text)
            if isinstance(token, str) and _CJK_RUN.fullmatch(token)
        )
    for run in _CJK_RUN.findall(text.casefold()):
        values.extend([run] if len(run) == 1 else [run[index : index + 2] for index in range(len(run) - 1)])
    return list(dict.fromkeys(values))


def tokens(text: str) -> list[str]:
    """Return stable code and CJK tokens for SQLite's portable FTS index."""
    return list(dict.fromkeys((*code_tokens(text), *cjk_tokens(text))))


def _redundant_content_terms(text: str) -> set[str]:
    redundant: set[str] = set()
    for identifier in re.findall(r"[A-Za-z0-9]+(?:[_./-][A-Za-z0-9]+)*", text):
        separated = re.sub(
            r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])",
            " ", identifier,
        )
        atoms = [part.casefold() for part in re.split(r"[_./-]+|\s+", separated) if part]
        segmented = bool(re.search(r"[_./-]|\d", identifier) or len(
            re.findall(r"(?<=[a-z0-9])[A-Z]|[A-Z]{2,}[A-Z](?=[a-z])", identifier)
        ) >= 2)
        if len(atoms) > 1 and segmented:
            redundant.add(identifier.casefold())
    for identifier in extract_qualified_identifiers(text):
        components = {part.casefold() for part in (*identifier.prefix_segments, *identifier.name_segments)}
        redundant.update(alias.casefold() for alias in identifier.aliases if alias.casefold() not in components)
    return redundant


def _short_camel_fragments(text: str) -> set[str]:
    fragments: set[str] = set()
    for identifier in re.findall(r"[A-Za-z][A-Za-z0-9]*", text):
        if re.fullmatch(r"[A-Z]{3,}[a-z]+", identifier):
            fragments.update(part for part in code_tokens(identifier) if part != identifier.casefold())
        if not re.search(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", identifier):
            continue
        separated = re.sub(
            r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", identifier,
        )
        fragments.update(
            part.casefold() for part in separated.split()
            if len(part) <= 2 and part.isalpha()
        )
    return fragments


def content_tokens(text: str) -> list[str]:
    """Return tokens used for coverage, excluding common CN/EN query words."""
    redundant = _redundant_content_terms(text)
    short_fragments = _short_camel_fragments(text)
    has_cjk = bool(_CJK_RUN.search(text))
    if not has_cjk:
        latin = code_tokens(text)
        selected = [token for token in latin if token not in redundant and token not in short_fragments]
        return selected or tokens(text)
    module = _get_jieba()
    if module is not None:
        cjk = [token.casefold() for token in module.cut(text) if isinstance(token, str)
               and _CJK_RUN.fullmatch(token) and len(token) > 1 and token not in _CJK_STOPWORDS]
        cjk.extend(token.casefold() for token in module.cut_for_search(text) if isinstance(token, str)
                   and _CJK_RUN.fullmatch(token) and len(token) > 1 and token not in _CJK_STOPWORDS)
        latin = code_tokens(re.sub(r"[\u4e00-\u9fff]+", " ", text))
        values = list(dict.fromkeys((*latin, *cjk)))
        selected = [token for token in values if token not in redundant and token not in short_fragments]
        return selected or tokens(text)
    content = _CJK_STOPWORD_PHRASES.sub(" ", text.casefold())
    content = _CJK_STOPWORD_SINGLE.sub(" ", content)
    content = re.sub(r"\b(?:" + "|".join(sorted(_STOPWORDS, key=len, reverse=True)) + r")\b", " ", content)
    fallback = []
    for run in _CJK_RUN.findall(content):
        fallback.extend([run] if len(run) == 1 else [run[index:index + 2] for index in range(len(run) - 1)])
    fallback = [token for token in fallback if len(token) > 1]
    values = list(dict.fromkeys((*code_tokens(re.sub(r"[\u4e00-\u9fff]+", " ", text)), *fallback)))
    selected = [token for token in values if token not in redundant and token not in short_fragments]
    return selected or tokens(text)


def normalize(text: str | Iterable[str]) -> str:
    values = tokens(text) if isinstance(text, str) else [part for value in text for part in tokens(value)]
    return " ".join(values)


def _fts_expression(values: Iterable[str], operator: str) -> str:
    return f" {operator} ".join(f'"{value.replace(chr(34), chr(34) * 2)}"' for value in values)


def fts_query(text: str) -> str:
    """Produce a safe, precise AND query for the pre-tokenised FTS column."""

    return _fts_expression(tokens(text), "AND")


def relaxed_fts_query(text: str) -> str:
    """Produce a bounded OR recovery query after a natural-language miss."""

    return _fts_expression(tokens(text), "OR")


def raw_prefix_fts_query(text: str) -> str:
    """Produce a bounded prefix query for raw-source recovery.

    Raw fallback is allowed one extra lexical recovery pass for English and
    code tokens.  Prefix matching is intentionally anchored at the beginning
    of a token; arbitrary-substring wildcards (for example ``*term*``) would
    make common fragments recall unrelated source passages.  CJK tokens keep
    their exact pre-tokenised form and short Latin tokens are exact-only.
    """

    values = tokens(text)
    clauses: list[str] = []
    for value in values:
        escaped = value.replace(chr(34), chr(34) * 2)
        if re.fullmatch(r"[a-z0-9_]+", value) and len(value) >= _RAW_PREFIX_MIN_LENGTH:
            clauses.append(f'"{escaped}"*')
        else:
            # Short Latin tokens and CJK tokens remain exact.  Dropping a
            # short token would silently turn the bounded AND recovery pass
            # into a much broader query than the caller asked for.
            clauses.append(f'"{escaped}"')
    return " AND ".join(clauses)


def expanded_relaxed_fts_query(text: str, extra_terms: Iterable[str]) -> str:
    """OR query including query-expansion terms (abbreviations, near-miss
    variants) so a relaxed recovery can reach documents whose vocabulary
    differs from the user's phrasing."""

    values = tokens(text)
    for term in extra_terms:
        if term not in values:
            values.append(term)
    return _fts_expression(values, "OR")


def expanded_identifier_phrase_fts_query(
    text: str,
    term_variants: dict[str, list[str]],
) -> str:
    """AND query whose clauses are OR-groups per original term.

    ``identifier_phrase`` normally ANDs the strict phrase tokens, which misses
    documents that spell a concept differently (``chatbox`` vs ``ChatBot``) or
    abbreviate it (``sl`` vs ``Suitelet``).  Each original token becomes an
    OR-group of itself plus its variants, so the phrase keeps its precision
    while each component may match a variant spelling.
    """

    base = identifier_phrase_tokens(text)
    if not base:
        return ""
    clauses = []
    for token in base:
        group = [token, *[v for v in term_variants.get(token, ()) if v != token]]
        clauses.append("(" + _fts_expression(group, "OR") + ")")
    return " AND ".join(clauses)


def qualified_code_fts_query(text: str) -> str:
    """Extract qualified identifiers and union one precise query per entity."""

    identifiers = extract_qualified_identifiers(text)
    if not identifiers and is_safe_compact_qualified_identifier(text):
        try:
            identifiers = [parse_qualified_identifier(text)]
        except ValueError:
            identifiers = []
    return " OR ".join(qualified_identifier_fts_query(identifier) for identifier in identifiers)


def has_qualified_identifier(text: str) -> bool:
    """Return whether a query contains a supported qualified-id spelling."""

    if extract_qualified_identifiers(text):
        return True
    return is_safe_compact_qualified_identifier(text)


def identifier_phrases(text: str) -> list[str]:
    """Return space-separated English runs such as ``ai connector``.

    A genuine multi-word English run signals a product or feature name (for
    example ``Visual Studio Code``).  Slash-qualified identifiers such as
    ``List/Record`` and ``N/record`` do not form a run and keep their own
    dedicated handling.
    """

    return [match.casefold() for match in _MULTIWORD_RUN.findall(text)]


def identifier_phrase_tokens(text: str) -> list[str]:
    """Return Latin content tokens only when the text has a multi-word run.

    Without a run the Latin words are incidental vocabulary mixed into a
    Chinese question; with a run they name a precise identifier and deserve a
    strict AND lookup instead of being diluted by relaxed bigram noise.
    Single-letter tokens (for example the ``N`` in ``N/record``) are dropped
    because they carry no identifier signal of their own.
    """

    if not _MULTIWORD_RUN.search(text):
        return []
    values = [value for value in code_tokens(text) if re.fullmatch(r"[a-z0-9_]+", value) and len(value) > 1]
    compact = {"".join((*identifier.prefix_segments, *identifier.name_segments))
               for identifier in extract_qualified_identifiers(text)}
    return [value for value in values if value not in compact]


def identifier_phrase_fts_query(text: str) -> str:
    """Produce a precise AND query over the identifier phrase's Latin tokens."""

    values = identifier_phrase_tokens(text)
    return _fts_expression(values, "AND") if len(values) >= 2 else ""
