"""Lead Systems Engineer agent: LLM configuration, persona loading and plan methods."""
import asyncio
import logging
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

import app.core.llm_factory as llm_factory
from app.core.config_loader import get_default_gemini_model
from app.core.llm_factory import LLMResult
from app.core.state import GraphState
from app.core.utils import resolve_blueprints_dir, strip_markdown_fences

logger = logging.getLogger(__name__)

_PROVIDER = "google"
_MAX_OUTPUT_TOKENS = 65536
_MILESTONE_GEN_ATTEMPTS: int = 3
_MILESTONE_TRUNCATION_REMEDY: str = (
    "re-roll; if it truncates again the section is over-capacity and must be split"
)
_COMPLETE_LINE_ENDINGS: tuple[str, ...] = (
    ".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|",
)
_TRANSPORT_ERRORS: tuple[type[BaseException], ...] = (
    httpx.TransportError,
    ConnectionError,
    TimeoutError,
)
_LSE_PERSONA_FILENAME = "LEAD_SYSTEMS_ENGINEER.md"
_PLANNING_FORMAT_OVERRIDE = (
    "For this planning step ONLY, output a brief numbered list. "
    "Do NOT generate full milestone specifications."
)
_PLAN_ORDINAL_RE = re.compile(r"^(\d+)\.\s+(.*)$")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_SECTION_ID_RE = re.compile(r"\d+(?:\.\d+)*")
_FENCE_RE = re.compile(r"^\s*`{3,}")
_INLINE_CODE_RE = re.compile(r"(`+)([^`]*)\1")
_GOLDEN_BULLET_RE = re.compile(r"^(\d+)\.\s")
_COVERAGE_MAP_RE = re.compile(r"\(Covers Contract\s+([^)]+)\)")
_GLOBAL_SECTIONS_RE = re.compile(r"^\*\*Global sections:\*\*[ \t]*(\S.*)$", re.MULTILINE)
_SECTION_SEPARATOR_RE = re.compile(r"[+,]")
_SECTION_TOKEN_RE = re.compile(r"§?\d+(?:\.\d+)*")
_RANGE_DASH_RE = re.compile(r"[-–—]")  # ASCII hyphen, en-dash, em-dash
_CONTRACT_HEADING_RE = re.compile(r"^(#{2,4})\s+(\d+(?:\.\d+)*)", re.MULTILINE)
_MILESTONE_FILENAME_RE = re.compile(r"^MILESTONE_(\d+)\.md$")
_GATE_SECTIONS_RE = re.compile(r"^\*\*Gate sections:\*\*[ \t]*(\S.*)$", re.MULTILINE)
_INDEX_ROW_RE = re.compile(r"^\| (\d+) \|")
_MANIFEST_HEADING_RE = re.compile(r"^#{2,4}\s+(\d+(?:\.\d+)*[a-z]?)", re.MULTILINE)
_GENERATED_HEADING_RE = re.compile(r"^###\s+Milestone\b[^\n:]*:?", re.MULTILINE)
_LOCAL_LABEL_LEAD_RE = re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+(?=\S)")
_LOCAL_LABEL_TAIL_RE = re.compile(r"(?<=\S)[ \t]*\(M\d+\)[ \t]*$")
_WARNINGS_FILENAME = "WARNINGS.md"
_INDEX_HEADER = (
    "| N | title | model | prompt bytes | excerpt bytes | sections in slice |\n"
    "|---|---|---|---|---|---|"
)

_PRECEDENCE_RULE = (
    "Precedence Rule: When Plan Context and Contract disagree on a prescription, follow the Contract."
)

_PROMPT_CONTRACT = (
    "## VERBATIM FIDELITY (CRITICAL)\n\n"
    "Reproduce EVERY prescriptive token exactly as the source states it: function and "
    "method signatures, string and numeric literals, regex patterns, filenames, table "
    "cells, and exception class names. Do NOT paraphrase, re-name, re-format, or "
    '"improve" a token.\n\n'
    "## AMENDMENT-BLOCK PRESERVATION (CRITICAL)\n\n"
    "Preserve EVERY surface that carries amendment provenance (any "
    "`(cde-NN-N amendment #M)` marker) verbatim, together with the provenance marker "
    "itself. Dropping, merging, or summarizing one silently re-opens the defect it was "
    "written to close.\n\n"
    "## BINARY PROHIBITION SURFACES (CRITICAL)\n\n"
    "Reproduce EVERY rejected alternative verbatim. Where the source states both what "
    "to do AND what NOT to do, carry BOTH halves. The proscription is the load-bearing "
    "half: without it the reader cannot tell which reading was already ruled out.\n\n"
    "## ENUMERATION-ARITY PRESERVATION (CRITICAL)\n\n"
    "Every enumeration reaches the milestone at its full arity. The surfaces below are "
    "the authoritative list:\n"
    "- Acceptance-criteria lists (§7.1): carry the contract's acceptance criteria; do "
    "NOT rewrite them into new per-milestone criteria.\n"
    "- Numbered case-ladders: render every path; do NOT merge branches whose outcomes "
    "coincide.\n"
    '- Test-coverage enumerations: an N-case "Tests must cover" list reaches the '
    "milestone as N cases; do NOT compress it to a sentence.\n"
    "- Tables and file inventories: a markdown TABLE is an enumeration; reproduce EVERY "
    "ROW, even when only VERIFYING the listed items.\n"
)

# The tag literals below are split on purpose so the strip cannot cut them.
_WRAPPED_PRODUCES_TAG_RE = re.compile(r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?")
_PRODUCES_TAG_RE = re.compile(r"`?@" r"produces:\s*[^\s`]+`?[ \t]?")
_PARENTHESIZED_TAGS_RE = re.compile(r"[ \t]*\((?:[ \t]*`?@" r"produces:\s*[^\s`]+`?,?)+[ \t]*\)")
_EMPTY_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)?\s*$")
_SD_CLASS_RE = re.compile(r"^SD_\d+")
_TAG_MARKER = "@" "produces"

# Step 6c: strip-survival sweep.
_REGEX_LITERAL_RE = re.compile(r"""re\.compile\(\s*r?(?:"[^"\n]*"|'[^'\n]*')""")
_CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")

# Step 9a: absence prescriptions and placeholder pins.
_ABSENCE_AC_RE = re.compile(r"(?i)(?:\bcontains?\s+no\b[^\n]{0,40}\b(?:stubs?|declarations?)\b|\bdoes\s+not\s+(?:declare|define)\b[^\n]{0,20}`|\bno\b[^\n]{0,40}\b(?:method|stub)\b[^\n]{0,30}\b(?:is|are)\s+declared\b|\bdoes\s+not\s+contain\b[^\n]{0,40}\bstubs?\b)")
_NO_STUB_CLAUSE_RE = re.compile(r"(?i)\b(?:do\s+not|must\s+not)\b[^\n]{0,40}?\b(?:declare|stub)\b[^\n]{0,80}?`(?:_[A-Za-z]\w*|execute)(?:\(\))?`")
_ABSENCE_GUARD_RE = re.compile(r"(?i)inspection-only|no test asserts absence|do not assert (?:the )?absence|verified by (?:code |review )?inspection|\bdo\s+not\b[^\n]{0,40}\bassert\w*\b[^\n]{0,100}\bare\s+absent\b")
_PLACEHOLDER_PIN_RE = re.compile(r"(?i)\b(?:asserts?|pytest\.raises)\b[^\n]{0,120}\bNotImplementedError\b")
_PLACEHOLDER_SCAN_GUARD_RE = re.compile(r"(?i)\bno\b[^\n]{0,80}\bplaceholder\b|no_placeholder")
_SCOPED_ABSENCE_RE = re.compile(r"(?i)\bverify\s+no\b[^\n]{0,160}\bfor\s+\w")
_BEHAVIOURAL_GUARD_RE = re.compile(r"(?i)\bbehaviou?ral(?:ly)?\b|\bdecoy\b")

# Step 9e: negated-phrase check.
_NEGATION_MARK_RE = re.compile(r"(?:\bNOT\b|\bNEVER\b|\(not\b)[ \t]+")
_PHRASE_END_RE = re.compile(r"[.,;:()\[\]—–!?]|\s-\s|$")
_NEGATED_BEFORE_RE = re.compile(r"(?i)(?:\bnot\b|\bnever\b|\bno\b|n't\b|\bwithout\b|\brather than\b|\binstead of\b|\bnor\b)[^.;:!?]*$")
_NEGATED_PHRASE_WORDS = 3

# Step 9f: contradicted return-type signatures.
_SIGNATURE_NAME_RE = re.compile(r"(?<![\w.])(?:def\s+)?([A-Za-z_]\w*)\(")
_ARROW_RE = re.compile(r"\s*->\s*")
_UNION_BAR_RE = re.compile(r"\s*\|\s*(?=[A-Za-z_])")
_SIGNATURE_SPAN = 600
_TYPING_ALIASES = {
    "Dict": "dict",
    "List": "list",
    "Tuple": "tuple",
    "Set": "set",
    "FrozenSet": "frozenset",
    "Type": "type",
}
_BUILTIN_TYPES = frozenset(
    {
        "dict", "list", "tuple", "set", "frozenset", "str", "int", "float",
        "bool", "bytes", "None", "object", "type", "complex", "bytearray",
    }
)
_TYPE_TERM_RE = re.compile(r"[A-Za-z_][\w.]*")
_IDENTIFIER_RE = re.compile(r"[A-Za-z_]\w*")

# Steps 6d and 9c: the directive's own text, carried verbatim.
_CARRY_HEADING = "## Carried from the directive"
_CARRY_PREAMBLE = (
    "The text below is the directive's own, copied verbatim. Where it and the "
    "specification above differ, the text below governs. Each numbered case below is "
    "a test of every clause it states; a line above that names a case by number "
    "points to it and does not restate it."
)
_CARRY_LINE_RE = re.compile(r"^[ \t]*\*Carry:\*[ \t]*(.+?)[ \t]*$")
_CARRY_REF_RE = re.compile(r"^§(\d+(?:\.\d+)*)(?:\s+\[([^\]]+)\])?\s+(\S.*)$")
_CARRY_ITEM_RE = re.compile(r"^(\()?(\d+)(?(1)\))$")
_ITEM_MARKER_RE = re.compile(r"^([ \t]*)(?:(\d+)\.|\((\d+)\))[ \t]")
_GROUP_LEAD_RE = re.compile(r"^[-*][ \t]+\*\*(.+?)\*\*")
_LIST_BREAK_RE = re.compile(r"^[ \t]*(?:#|[-*+][ \t]|\d+\.[ \t]|\(\d+\)[ \t])")
_HISTORY_LABEL_RE = re.compile(r"[ \t]*\((?i:amendments?) #[^()\n]*\)")
_CARRIED_FROM_PREFIX = "*From the contract: "


def _load_lse_persona() -> str:
    """Read the LSE persona file; raise RuntimeError naming the path when it is absent."""
    persona_path = resolve_blueprints_dir() / "personas" / _LSE_PERSONA_FILENAME
    if not persona_path.is_file():
        raise RuntimeError(
            f"LSE persona file not found: {persona_path} — the persona is a protected "
            "runtime asset; its absence means a broken install."
        )
    return persona_path.read_text(encoding="utf-8")


def _normalize_section_id(token: str) -> str:
    """Strip every leading ``§`` and surrounding whitespace from a section token."""
    return token.strip().lstrip("§").strip()


def _blank(text: str) -> str:
    """Replace every character except a carriage return with a space."""
    return re.sub(r"[^\r]", " ", text)


def _mask_code(text: str) -> str:
    """Return ``text`` with fenced blocks and inline code spans blanked, length preserved."""
    masked: List[str] = []
    in_fence = False
    for line in text.split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            masked.append(_blank(line))
        elif in_fence:
            masked.append(_blank(line))
        else:
            masked.append(
                _INLINE_CODE_RE.sub(lambda match: " " * len(match.group(0)), line)
            )
    return "\n".join(masked)


def _tokenize_section_list(payload: str) -> List[str]:
    """Split a section-list payload on ``[+,]`` and expand dash ranges into section ids."""
    sections: List[str] = []
    for raw_chunk in _SECTION_SEPARATOR_RE.split(payload):
        chunk = raw_chunk.strip()
        if not chunk:
            continue
        if _RANGE_DASH_RE.search(chunk) is None:
            sections.extend(
                _normalize_section_id(token) for token in _SECTION_TOKEN_RE.findall(chunk)
            )
            continue
        parts = [part for part in _RANGE_DASH_RE.split(chunk) if part.strip()]
        if len(parts) != 2:
            sections.extend(_normalize_section_id(part) for part in parts)
            continue
        start = _normalize_section_id(parts[0])
        end = _normalize_section_id(parts[1])
        if _SECTION_ID_RE.fullmatch(start) is None or _SECTION_ID_RE.fullmatch(end) is None:
            sections.extend([start, end])
            continue
        start_parts = start.split(".")
        start_head = ".".join(start_parts[:-1])
        start_tail = start_parts[-1]
        end_parts = end.split(".")
        end_head = ".".join(end_parts[:-1])
        end_tail = end_parts[-1]
        if end_head and end_head != start_head:
            sections.extend([start, end])
            continue
        if not (start_tail.isdigit() and end_tail.isdigit()) or int(end_tail) < int(start_tail):
            sections.extend([start, end])
            continue
        for number in range(int(start_tail), int(end_tail) + 1):
            sections.append(f"{start_head}.{number}" if start_head else str(number))
    return sections


def _extract_golden_path(directive_text: str) -> str | None:
    """Return the Golden Path body of the Distilled Wisdom section, or None."""
    wisdom = re.search(r"## Distilled Wisdom[^\n]*\n", directive_text)
    if wisdom is None:
        return None
    section = directive_text[wisdom.end() - 1:]
    next_section = re.search(r"\n## ", section)
    if next_section is not None:
        section = section[:next_section.start()]
    golden = re.search(r"### Golden Path[^\n]*\n", section)
    if golden is None:
        return None
    body = section[golden.end() - 1:]
    boundary = re.search(r"\n#{1,3} ", body)
    if boundary is not None:
        body = body[:boundary.start()]
    return body.strip() or None


def _parse_plan(plan_text: str) -> List[Tuple[int, str, str]]:
    """Parse a numbered milestone plan into ``(ordinal, title, scope)`` tuples."""
    entries: List[Tuple[int, str, str]] = []
    for line in plan_text.splitlines():
        if line[:1] in (" ", "\t"):
            continue
        line = re.sub(r"^[-*]\s+", "", line)
        match = _PLAN_ORDINAL_RE.match(line)
        if match is None:
            continue
        rest = _BOLD_RE.sub(r"\1", match.group(2))
        parts = re.split(r"(?:[—–]|:\s)", rest, maxsplit=1)
        if len(parts) == 2:
            entries.append((int(match.group(1)), parts[0].strip(), parts[1].strip()))
        else:
            entries.append((int(match.group(1)), rest.strip(), ""))
    return entries


def _strip_produces_tags(text: str) -> str:
    """Remove planner-directed produces tags; every untagged line is kept byte for byte."""
    if "@" "produces" not in text:
        return text
    text = _WRAPPED_PRODUCES_TAG_RE.sub("\n", text)
    kept: List[str] = []
    for line in text.splitlines(keepends=True):
        if "@" "produces" not in line:
            kept.append(line)
            continue
        line = _PARENTHESIZED_TAGS_RE.sub("", line)
        line = _PRODUCES_TAG_RE.sub("", line)
        body = line.rstrip("\r\n")
        newline = line[len(body):]
        body = body.rstrip()
        if _EMPTY_LIST_ITEM_RE.match(body):
            continue
        kept.append(body + newline)
    return "".join(kept)


def _synthesized_part(text: str) -> str:
    """Return the milestone text before the carried-directive heading."""
    return text.split(f"\n{_CARRY_HEADING}\n", 1)[0]


def _split_carried(text: str) -> Tuple[str, str] | None:
    """Split a milestone file into (synthesized, carried) parts, or None without the heading."""
    marker = f"\n{_CARRY_HEADING}\n"
    index = text.find(marker)
    if index >= 0:
        return text[:index], text[index + len(marker):]
    index = text.find(_CARRY_HEADING)
    if index < 0:
        return None
    return text[:index], text[index + len(_CARRY_HEADING):]


def _read_for_sweep(path: Path) -> str | None:
    """Read a milestone's synthesized part for a sweep; None (and a warning) when unreadable."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        logger.warning("Could not read %s for the warning sweep: %s", path, exc)
        return None
    return _synthesized_part(text)


def _read_whole_for_sweep(path: Path) -> str | None:
    """Read a whole milestone file for a sweep; None (and a warning) when unreadable."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        logger.warning("Could not read %s for the warning sweep: %s", path, exc)
        return None


def _path_exists(path: Path) -> bool:
    try:
        return path.exists()
    except (OSError, ValueError):
        return False


def _strip_casualties(text: str) -> List[str]:
    """Return each regex literal the produces-tag strip would alter."""
    if _TAG_MARKER not in text:
        return []
    stripped = _strip_produces_tags(text)
    return [
        match.group(0)
        for match in _REGEX_LITERAL_RE.finditer(text)
        if match.group(0) not in stripped
    ]


def _span_casualties(text: str) -> List[str]:
    """Return each line whose code span holds a produces tag beside other text."""
    if _TAG_MARKER not in text:
        return []
    casualties: List[str] = []
    for line in text.splitlines():
        if _TAG_MARKER not in line:
            continue
        for match in _CODE_SPAN_RE.finditer(line):
            if _PRODUCES_TAG_RE.fullmatch(match.group(0)) is not None:
                continue
            if _PRODUCES_TAG_RE.search(match.group(2)) is not None:
                casualties.append(line.strip())
                break
    return casualties


def _scan_absence_prescriptions(text: str) -> List[str]:
    """Return lines prescribing an absence without an inspection-only guard."""
    lines = text.splitlines()
    hits = [
        line
        for line in lines
        if _ABSENCE_AC_RE.search(line) is not None
        and _ABSENCE_GUARD_RE.search(line) is None
    ]
    if _ABSENCE_GUARD_RE.search(text) is None:
        for line in lines:
            if _NO_STUB_CLAUSE_RE.search(line) is not None:
                hits.append(line)
                break
    return hits


def _scan_placeholder_pins(text: str) -> List[str]:
    """Return lines pinning a placeholder body to ``NotImplementedError``."""
    return [
        line
        for line in text.splitlines()
        if _PLACEHOLDER_PIN_RE.search(line) is not None
        and _PLACEHOLDER_SCAN_GUARD_RE.search(line) is None
    ]


def _scan_scoped_absences(text: str) -> List[str]:
    """Return lines verifying a scoped absence without a behavioural guard."""
    return [
        line
        for line in text.splitlines()
        if _SCOPED_ABSENCE_RE.search(line) is not None
        and _BEHAVIOURAL_GUARD_RE.search(line) is None
    ]


def _negated_phrases(text: str) -> List[str]:
    """Return the first three words after each NOT / NEVER / (not mark, first-seen order."""
    phrases: List[str] = []
    seen: set[str] = set()
    for mark in _NEGATION_MARK_RE.finditer(text):
        line_end = text.find("\n", mark.end())
        if line_end < 0:
            line_end = len(text)
        tail = text[mark.end():line_end]
        end = _PHRASE_END_RE.search(tail)
        run = tail[: end.start()] if end is not None else tail
        words = run.split()
        if len(words) < _NEGATED_PHRASE_WORDS:
            continue
        phrase = " ".join(words[:_NEGATED_PHRASE_WORDS])
        key = phrase.casefold()
        if key in seen:
            continue
        seen.add(key)
        phrases.append(phrase)
    return phrases


def _phrase_re(phrase: str) -> re.Pattern:
    """Compile a whole-phrase pattern: whitespace-flexible, case-insensitive, word-bounded."""
    words = r"\s+".join(re.escape(word) for word in phrase.split())
    return re.compile(rf"(?i)(?<![\w`]){words}(?![\w`])")


def _unnegated_lines(text: str, pattern: re.Pattern) -> List[int]:
    """Return 1-based numbers of lines where ``pattern`` matches outside a negation."""
    numbers: List[int] = []
    for number, line in enumerate(text.split("\n"), start=1):
        for match in pattern.finditer(line):
            if _NEGATED_BEFORE_RE.search(line[: match.start()]) is None:
                numbers.append(number)
                break
    return numbers


def _unnegated_phrases(text: str, excerpt: str) -> List[Tuple[int, str]]:
    """Return (line, phrase) for phrases the carried text states only negated, stated plain."""
    parts = _split_carried(text)
    if parts is None:
        return []
    synthesized, carried = parts
    hits: List[Tuple[int, str]] = []
    for phrase in _negated_phrases(carried):
        pattern = _phrase_re(phrase)
        if _unnegated_lines(carried, pattern) or _unnegated_lines(excerpt, pattern):
            continue
        hits.extend((line, phrase) for line in _unnegated_lines(synthesized, pattern))
    hits.sort(key=lambda hit: hit[0])
    return hits


def _close_paren(text: str, start: int) -> int:
    """Return the index of the ``)`` matching the ``(`` at ``start``, or -1."""
    depth = 0
    for index in range(start, min(len(text), start + _SIGNATURE_SPAN)):
        char = text[index]
        if char == "`":
            return -1
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
    return -1


def _return_type(text: str, pos: int) -> str | None:
    """Parse the return annotation after the arrow at ``pos``; None when it is not a type."""
    arrow = _ARROW_RE.match(text, pos)
    if arrow is None:
        return None
    start = index = arrow.end()
    end = start
    while True:
        term = _TYPE_TERM_RE.match(text, index)
        if term is None:
            break
        end = term.end()
        if text[end:end + 1] == "[":
            depth = 0
            cursor = end
            while True:
                if cursor >= len(text):
                    return None
                char = text[cursor]
                if char in "`\n":
                    return None
                if char == "[":
                    depth += 1
                elif char == "]":
                    depth -= 1
                cursor += 1
                if depth == 0:
                    break
            end = cursor
        union = _UNION_BAR_RE.match(text, end)
        if union is None:
            break
        index = union.end()
    annotation = text[start:end].rstrip(".")
    return annotation or None


def _signatures(text: str) -> List[Tuple[int, str, str]]:
    """Return (line, name, return type) for each ``name(...) -> T`` signature in ``text``."""
    found: List[Tuple[int, str, str]] = []
    for match in _SIGNATURE_NAME_RE.finditer(text):
        close = _close_paren(text, match.end() - 1)
        if close < 0:
            continue
        annotation = _return_type(text, close + 1)
        if annotation is None:
            continue
        found.append((text.count("\n", 0, match.start()) + 1, match.group(1), annotation))
    return found


def _split_top(text: str, sep: str) -> List[str]:
    """Split ``text`` on ``sep`` outside brackets and parentheses."""
    parts: List[str] = []
    current: List[str] = []
    depth = 0
    for char in text:
        if char in "[(":
            depth += 1
        elif char in "])":
            depth -= 1
        if char == sep and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def _member_origins(member: str) -> frozenset | None:
    head, bracket, rest = member.partition("[")
    head = head.strip().rsplit(".", 1)[-1]
    if bracket and head in ("Optional", "Union") and rest.endswith("]"):
        origins: set[str] = set()
        for inner in _split_top(rest[:-1], ","):
            inner_origins = _type_origins(inner)
            if inner_origins is None:
                return None
            origins |= inner_origins
        if head == "Optional":
            origins.add("None")
        return frozenset(origins)
    head = _TYPING_ALIASES.get(head, head)
    if head in _BUILTIN_TYPES:
        return frozenset({head})
    if _IDENTIFIER_RE.fullmatch(head) is None:
        return None
    bare = head.lstrip("_")
    if len(bare) < 2 or not bare[0].isupper():
        return None
    return frozenset({head})


def _type_origins(annotation: str) -> frozenset | None:
    """Return the set of outer type names an annotation states, or None when it is no type."""
    text = annotation.strip().replace("typing.", "")
    origins: set[str] = set()
    for part in _split_top(text, "|"):
        member = _member_origins(part.strip())
        if member is None:
            return None
        origins |= member
    return frozenset(origins) if origins else None


def _contradicted_signatures(
    text: str, contract_text: str
) -> List[Tuple[int, str, str, List[str]]]:
    """Return (line, name, annotation, stated) for synthesized return types the directive never states."""
    parts = _split_carried(text)
    if parts is None:
        return []
    synthesized, carried = parts
    stated: Dict[str, Dict[frozenset, str]] = {}
    for _, name, annotation in _signatures(contract_text) + _signatures(carried):
        origins = _type_origins(annotation)
        if origins is None:
            continue
        stated.setdefault(name, {}).setdefault(origins, annotation)
    hits: List[Tuple[int, str, str, List[str]]] = []
    for line, name, annotation in _signatures(synthesized):
        origins = _type_origins(annotation)
        if origins is None or name not in stated or origins in stated[name]:
            continue
        hits.append((line, name, annotation, sorted(stated[name].values())))
    return hits


def _golden_bullets(golden_text: str) -> Dict[int, str]:
    """Map each unindented numbered golden bullet to its text, indented bodies included."""
    bullets: Dict[int, str] = {}
    ordinal: int | None = None
    lines: List[str] = []

    def flush() -> None:
        if ordinal is None:
            return
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        bullets.setdefault(ordinal, "\n".join(lines))

    for line in golden_text.split("\n"):
        opening = _GOLDEN_BULLET_RE.match(line)
        if opening is not None:
            flush()
            ordinal = int(opening.group(1))
            lines = [line]
        elif line.startswith("#") or line.startswith("**["):
            flush()
            ordinal = None
            lines = []
        elif ordinal is not None:
            lines.append(line)
    flush()
    return bullets


def _contract_section(contract_text: str, section: str) -> str | None:
    """Return the body of the first contract heading numbered ``section``, or None."""
    masked = _mask_code(contract_text)
    headings = list(_CONTRACT_HEADING_RE.finditer(masked))
    for position, heading in enumerate(headings):
        if heading.group(2) != section:
            continue
        level = len(heading.group(1))
        newline = contract_text.find("\n", heading.end())
        body_start = len(contract_text) if newline < 0 else newline + 1
        body_end = len(contract_text)
        for later in headings[position + 1:]:
            if len(later.group(1)) <= level:
                body_end = later.start()
                break
        return contract_text[body_start:max(body_start, body_end)]
    return None


def _contract_group(section_text: str, label: str) -> List[str]:
    """Return the lines of the one bold-led group whose label starts with ``label``."""
    label_re = re.compile(rf"{re.escape(label)}(?![\w-])")
    lines = section_text.split("\n")
    leads = []
    for index, line in enumerate(lines):
        lead = _GROUP_LEAD_RE.match(line)
        if lead is not None and label_re.match(lead.group(1)) is not None:
            leads.append(index)
    if len(leads) != 1:
        raise ValueError(f"{len(leads)} groups led by [{label}], not one")
    group = [lines[leads[0]]]
    for line in lines[leads[0] + 1:]:
        if line.strip() and line[:1] not in (" ", "\t"):
            break
        group.append(line)
    while len(group) > 1 and not group[-1].strip():
        group.pop()
    return group


def _parse_carry_items(spec: str) -> Tuple[List[int], bool]:
    """Parse ``3, 1-3`` or ``(2)-(3)`` into item numbers and whether they are parenthesized."""
    numbers: List[int] = []
    styles: set[bool] = set()
    for raw in spec.split(","):
        part = raw.strip()
        ends = [end.strip() for end in _RANGE_DASH_RE.split(part)]
        matches = [_CARRY_ITEM_RE.match(end) for end in ends]
        if len(ends) > 2 or any(match is None for match in matches):
            raise ValueError(f"{part!r} is not an item number or range")
        styles.update(match.group(1) is not None for match in matches)
        bounds = [int(match.group(2)) for match in matches]
        if len(bounds) == 2 and bounds[1] < bounds[0]:
            if len(styles) > 1:
                raise ValueError("it mixes (n) and n items")
            raise ValueError(f"{part!r} runs backwards")
        numbers.extend(range(bounds[0], bounds[-1] + 1))
    if len(styles) > 1:
        raise ValueError("it mixes (n) and n items")
    return numbers, styles == {True}


def _carry_items(
    block: str, parenthesized: bool
) -> Tuple[List[str], Dict[int, str], set[int]]:
    """Split ``block`` into its lead lines, numbered items and the set of lazy item numbers."""
    lines = block.split("\n")
    markers: Dict[int, Tuple[int, int]] = {}
    for index, line in enumerate(lines):
        match = _ITEM_MARKER_RE.match(line)
        if match is None:
            continue
        number = match.group(3) if parenthesized else match.group(2)
        if number is not None:
            markers[index] = (len(match.group(1)), int(number))
    if not markers:
        return lines, {}, set()
    depth = min(indent for indent, _ in markers.values())
    first = min(index for index, (indent, _) in markers.items() if indent == depth)
    items: Dict[int, str] = {}
    lazy: set[int] = set()
    index = first
    while index < len(lines):
        marker = markers.get(index)
        if marker is None or marker[0] != depth:
            index += 1
            continue
        end = index + 1
        while end < len(lines) and (
            not lines[end].strip()
            or len(lines[end]) - len(lines[end].lstrip(" \t")) > depth
        ):
            end += 1
        number = marker[1]
        if number not in items:
            items[number] = "\n".join(lines[index:end]).rstrip()
            if (
                end < len(lines)
                and lines[end - 1].strip()
                and _LIST_BREAK_RE.match(lines[end]) is None
            ):
                lazy.add(number)
        index = end
    return lines[:first], items, lazy


def _resolve_carry_ref(
    ref: str, contract_text: str
) -> Tuple[str, List[Tuple[int, int, bool]]]:
    """Resolve one ``§section [group] items`` reference into its contract block."""
    parsed = _CARRY_REF_RE.match(ref)
    if parsed is None:
        raise ValueError("it is not of the form §<section> [<group>] <items>")
    section, label, spec = parsed.group(1), parsed.group(2), parsed.group(3)
    section_text = _contract_section(contract_text, section)
    if section_text is None:
        raise ValueError(f"the contract has no §{section}")
    numbers, parenthesized = _parse_carry_items(spec)
    if label is not None:
        block = "\n".join(_contract_group(section_text, label))
    else:
        block = section_text
    lead, items, lazy = _carry_items(block, parenthesized)
    wanted = list(dict.fromkeys(numbers))
    missing = [number for number in wanted if number not in items]
    if missing:
        raise ValueError(f"no item {', '.join(str(number) for number in missing)} there")
    parts = [f"{_CARRIED_FROM_PREFIX}{ref}*"]
    if label is not None:
        lead_text = "\n".join(lead).rstrip()
        if lead_text:
            parts.append(lead_text)
    parts.append("\n".join(items[number] for number in wanted))
    triples = [
        (number, items[number].count("\n") + 1, number in lazy) for number in wanted
    ]
    return "\n\n".join(parts), triples


def _carry_resolutions(
    golden_text: str, contract_text: str
) -> Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]]:
    """Resolve every ``*Carry:*`` line of every golden bullet; raise RuntimeError on a bad ref."""
    resolutions: Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]] = {}
    for ordinal, bullet in _golden_bullets(golden_text).items():
        found: List[Tuple[str, str, List[Tuple[int, int, bool]]]] = []
        for line in bullet.split("\n"):
            carry = _CARRY_LINE_RE.match(line)
            if carry is None:
                continue
            for raw in carry.group(1).split(";"):
                ref = raw.strip()
                if not ref:
                    continue
                try:
                    text, items = _resolve_carry_ref(ref, contract_text)
                except ValueError as exc:
                    raise RuntimeError(
                        f"Golden bullet {ordinal} carries an unresolvable reference "
                        f"{ref!r}: {exc}."
                    ) from exc
                found.append((ref, text, items))
        resolutions[ordinal] = found
    return resolutions


def _carry_appendices(golden_text: str, contract_text: str) -> Dict[int, str]:
    """Build each bullet's appendix: the bullet, then its resolved contract blocks, if any."""
    bullets = _golden_bullets(golden_text)
    appendices: Dict[int, str] = {}
    for ordinal, resolved in _carry_resolutions(golden_text, contract_text).items():
        joined = "\n\n".join([bullets[ordinal]] + [text for _, text, _ in resolved])
        appendices[ordinal] = _HISTORY_LABEL_RE.sub("", _strip_produces_tags(joined))
    return appendices


def _strip_local_label(content: str) -> str:
    """Drop a local ``M<k>`` label from the first milestone heading's title; else return as is."""
    heading = _GENERATED_HEADING_RE.search(content)
    if heading is None:
        return content
    line_end = content.find("\n", heading.end())
    if line_end == -1:
        line_end = len(content)
    title = content[heading.end():line_end]
    new_title = _LOCAL_LABEL_LEAD_RE.sub(" ", title, count=1)
    new_title = _LOCAL_LABEL_TAIL_RE.sub("", new_title, count=1)
    if not new_title.strip():
        return content
    return content[:heading.end()] + new_title + content[line_end:]


def _dark_contract_sections(
    scope_map: Dict[int, List[str]], contract_text: str, golden_text: str
) -> List[str]:
    """Return the sorted contract heading ids no scope token covers and no gate exempts."""
    covered_tokens = {
        _normalize_section_id(token) for tokens in scope_map.values() for token in tokens
    }
    gate_match = _GATE_SECTIONS_RE.search(_mask_code(golden_text))
    gates = (
        [_normalize_section_id(g) for g in _tokenize_section_list(gate_match.group(1))]
        if gate_match is not None
        else []
    )
    dark: set[str] = set()
    for heading in _CONTRACT_HEADING_RE.finditer(_mask_code(contract_text)):
        section_id = heading.group(2)
        if any(
            s == section_id
            or section_id.startswith(s + ".")
            or s.startswith(section_id + ".")
            for s in covered_tokens
        ):
            continue
        if any(section_id == g or section_id.startswith(g + ".") for g in gates):
            continue
        dark.add(section_id)
    return sorted(dark)


class _WarningsRecord(logging.Filter):
    """A filter that copies each WARNING-or-above record into the run's WARNINGS.md."""

    def __init__(self, project_context: str | Path, directive_filename: str):
        super().__init__()
        self.target_path = Path(project_context) / ".ai" / "synthesis" / _WARNINGS_FILENAME
        self._count = 0
        self._write(f"## {directive_filename}\n\n")

    def _write(self, text: str) -> None:
        try:
            self.target_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.target_path, "a", encoding="utf-8") as handle:
                handle.write(text)
        except (OSError, ValueError):
            pass

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            self._count += 1
            try:
                message = record.getMessage()
            except Exception:
                message = str(record.msg)
            self._write("- " + message.replace("\n", "\n  ") + "\n")
        return True

    def close(self, error: BaseException | None = None) -> None:
        lead = "\n" if self._count > 0 else ""
        if error is None:
            self._write(f"{lead}{self._count} warning(s).\n\n")
        else:
            self._write(
                f"{lead}Stopped by {type(error).__name__} after {self._count} warning(s).\n\n"
            )


class _NoRetryError(RuntimeError):
    pass


class LSEAgent:
    """Lead Systems Engineer agent."""

    def __init__(self, llm_config: Dict[str, Any] | None = None):
        # llm_config is reserved for a future override and is ignored.
        self._model = get_default_gemini_model()
        self._llm = llm_factory.create_llm_client(
            provider=_PROVIDER,
            model=self._model,
            max_output_tokens=_MAX_OUTPUT_TOKENS,
        )
        self._persona = _load_lse_persona()

    def _directive_path(self, state: GraphState) -> Path:
        return Path(state["metadata"]["directive_path"])

    def _sidecar(self, directive_path: Path, suffix: str) -> Path:
        return directive_path.parent / (directive_path.stem + suffix)

    def _render_milestone_prompt(
        self,
        milestone_num: int,
        title: str,
        description: str,
        plan_text: str,
        contract_excerpt: str = "",
    ) -> Tuple[str, str]:
        plan_text = _strip_produces_tags(plan_text)
        contract_excerpt = _strip_produces_tags(contract_excerpt)
        context = (
            f"Milestone Number: {milestone_num}\n"
            f"Milestone Title: {title}\n"
            f"Milestone Description: {description}\n"
        )
        if contract_excerpt:
            context += (
                "\n## Contract\n\n"
                "In-scope Contract Excerpt — the authoritative source for every "
                "prescription below:\n\n"
                "```markdown\n"
                f"{contract_excerpt}\n"
                "```\n\n"
                f"{_PRECEDENCE_RULE}\n"
            )
        human_content = (
            "# Directive Content\n\n"
            f"{plan_text}\n\n"
            "# Supplementary Context\n\n"
            f"{context}\n"
            "# Output Instructions\n\n"
            f"Generate the complete technical specification for Milestone "
            f"{milestone_num} ({title}).\n\n"
            f"{_PROMPT_CONTRACT}"
        )
        return self._persona, human_content

    async def _generate_plan(self, state: GraphState) -> str:
        human_content = (
            "# Directive Content\n\n"
            f"{state['directive']}\n\n"
            "# Supplementary Context\n\n"
            f"{_PLANNING_FORMAT_OVERRIDE}\n\n"
            "# Output Instructions\n\n"
            "List each milestone as: N. **MN - Title**: Brief description of scope."
        )
        logger.info("Generating milestone plan in planning mode.")
        result = await self._llm.generate(self._persona, human_content)
        return result.text

    async def _derive_stage65_sidecars(self, state: dict) -> tuple[str, str, str]:
        """Resolve sidecars and the planning tier; return ``(contract, golden, plan)``."""
        directive_text = state["directive"]
        raw_path = state.get("metadata", {}).get("directive_path", "")
        directive_path = Path(raw_path)
        golden_path_file = directive_path.with_suffix(".golden.md")
        contract_path = directive_path.with_suffix(".contract.md")

        contract_text = ""
        if contract_path.exists():
            logger.info("Stage 6.5: loaded contract sidecar %s.", contract_path)
            contract_text = contract_path.read_text(encoding="utf-8")

        if _SD_CLASS_RE.match(directive_path.stem) and not golden_path_file.exists():
            raise RuntimeError(
                f"D3 fail-loud: SD-class directive {directive_path.name} has no "
                f"{directive_path.stem}.golden.md sidecar. The golden sidecar is a "
                "Framework Architect close packet artifact; refusing to plan without it."
            )

        if golden_path_file.exists():
            logger.info(
                "Stage 6.5 Tier 3: routing on golden path sidecar %s.", golden_path_file
            )
            golden_text = golden_path_file.read_text(encoding="utf-8")
            return contract_text, golden_text, golden_text

        embedded_path = _extract_golden_path(directive_text)
        if embedded_path:
            logger.info(
                "Stage 6.5 Tier 4: routing on the embedded Golden Path in %s.",
                directive_path.name,
            )
            return contract_text, "", embedded_path

        logger.info(
            "Stage 6.5 Tier 5: no golden path for %s; generating a plan.",
            directive_path.name,
        )
        plan_text = await self._generate_plan(state)
        return contract_text, "", plan_text

    def _compute_scope_map(
        self, plan_entries: Any, contract_text: str, golden_text: str
    ) -> Dict[int, List[str]]:
        """Map each golden bullet ordinal to its in-scope contract section ids."""
        if not contract_text.strip():
            return {}
        golden = _mask_code(golden_text)
        if _COVERAGE_MAP_RE.search(golden) is None:
            logger.warning(
                "Stage 6.5: a contract is present but the golden path carries no "
                "'(Covers Contract ...)' coverage maps; falling back to the "
                "pre-Stage-6.5 shape and injecting no contract excerpt. An unscoped "
                "whole-contract blob is not a substitute for a scoped one — add "
                "coverage maps to the golden path to enable scoping."
            )
            return {}
        globals_match = _GLOBAL_SECTIONS_RE.search(golden)
        if globals_match is None:
            raise RuntimeError(
                "Stage 6.5 scoping error: golden path contains coverage maps but no "
                "'**Global sections:**' header."
            )
        global_sections = list(
            dict.fromkeys(_tokenize_section_list(globals_match.group(1)))
        )

        current_ordinal: Optional[int] = None
        coverage_maps: Dict[int, List[str]] = {}
        for line in golden.split("\n"):
            bullet = _GOLDEN_BULLET_RE.match(line)
            if bullet is not None:
                current_ordinal = int(bullet.group(1))
            for marker in _COVERAGE_MAP_RE.finditer(line):
                if current_ordinal is None:
                    continue
                coverage_maps.setdefault(current_ordinal, []).extend(
                    _tokenize_section_list(marker.group(1))
                )

        scope_map: Dict[int, List[str]] = {
            ordinal: list(dict.fromkeys(global_sections + covered))
            for ordinal, covered in coverage_maps.items()
        }

        uncovered: List[int] = []
        if isinstance(plan_entries, Sequence) and not isinstance(plan_entries, (str, bytes)):
            for entry in plan_entries:
                if not isinstance(entry, Sequence) or isinstance(entry, (str, bytes)):
                    continue
                try:
                    ordinal = int(entry[0])
                except (IndexError, TypeError, ValueError, OverflowError):
                    continue
                if ordinal not in scope_map:
                    uncovered.append(ordinal)
        if uncovered:
            logger.debug(
                "Stage 6.5: plan entries %s carry no coverage map and are generated "
                "from plan context alone.",
                uncovered,
            )
        logger.info(
            "Stage 6.5: computed a scope map for %d milestone(s) over %d global section(s).",
            len(scope_map),
            len(global_sections),
        )
        return scope_map

    def _slice_to_excerpts(
        self,
        scope_map: Dict[int, List[str]],
        contract_text: str,
    ) -> Dict[int, str]:
        """Slice the contract into one scoped excerpt per milestone ordinal in ``scope_map``."""
        # Heading detection runs on the masked text (same length as the original), so a
        # ``#`` inside a fence or backtick span is never a heading; slices come from the
        # original text at the same offsets.
        masked = _mask_code(contract_text)
        headings: List[Tuple[int, int, str]] = [
            (match.start(), len(match.group(1)), match.group(2))
            for match in _CONTRACT_HEADING_RE.finditer(masked)
        ]
        index: Dict[str, List[int]] = {}
        for position, (_, _, section_id) in enumerate(headings):
            index.setdefault(section_id, []).append(position)

        def span_end(position: int, any_level: bool) -> int:
            level = headings[position][1]
            for later in range(position + 1, len(headings)):
                if any_level or headings[later][1] <= level:
                    return headings[later][0]
            return len(contract_text)

        excerpts: Dict[int, str] = {}
        for ordinal, tokens in scope_map.items():
            listed: List[str] = []
            for token in tokens:
                section_id = _normalize_section_id(token)
                if not section_id or section_id not in index:
                    raise RuntimeError(
                        f"Stage 6.5 slicing error: milestone {ordinal} lists contract "
                        f"section {token!r}, which resolves to no contract heading."
                    )
                listed.append(section_id)
            listed_set = set(listed)

            spans: List[Tuple[int, int]] = []
            for section_id in listed:
                for position in index[section_id]:
                    spans.append((headings[position][0], span_end(position, False)))
                parts = section_id.split(".")
                for depth in range(1, len(parts)):
                    ancestor = ".".join(parts[:depth])
                    if ancestor in listed_set:
                        continue
                    for position in index.get(ancestor, []):
                        spans.append((headings[position][0], span_end(position, True)))

            merged: List[List[int]] = []
            for start, end in sorted(spans):
                if merged and start <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], end)
                else:
                    merged.append([start, end])
            excerpts[ordinal] = "\n\n".join(
                contract_text[start:end].strip("\n") for start, end in merged
            )

        logger.info(
            "Stage 6.5: sliced %d scoped contract excerpt(s) from a %d-heading contract.",
            len(excerpts),
            len(headings),
        )
        return excerpts

    def _finalize_plan(
        self,
        plan_entries,
        plan_text,
        project_context,
        directive_path,
    ) -> int:
        """Renumber ``plan_entries`` in place, persist the plan, and return ``starting_number``."""
        if not plan_entries:
            raise RuntimeError(
                "Milestone plan parsing produced zero entries. "
                f"Plan text may not match expected format. Raw plan text: {plan_text[:500]}"
            )

        milestones_dir = Path(project_context) / ".ai" / "milestones"
        milestones_dir.mkdir(parents=True, exist_ok=True)

        # Match on the name only: a directory or dangling symlink named like a
        # milestone still counts, so no ``is_file()`` filter.
        existing_nums: List[int] = []
        for entry in milestones_dir.iterdir():
            match = _MILESTONE_FILENAME_RE.match(entry.name)
            if match:
                existing_nums.append(int(match.group(1)))
        starting_number = max(existing_nums) + 1 if existing_nums else 1

        for index, entry in enumerate(plan_entries):
            plan_entries[index] = (starting_number + index, *tuple(entry)[1:])

        plan_file = milestones_dir / f"MILESTONE_PLAN_{Path(directive_path).stem}.md"
        plan_file.write_text(plan_text, encoding="utf-8")

        logger.info(
            "Finalized a %d-milestone plan renumbered from %d; wrote the plan to %s.",
            len(plan_entries),
            starting_number,
            plan_file,
        )
        return starting_number

    def _raise_if_output_budget_exhausted(self, milestone_num: int, result: LLMResult) -> None:
        """Raise ``_NoRetryError`` when the response hit the output-token ceiling."""
        if result.finish_reason is None:
            return None
        finish_reason = result.finish_reason.upper()
        if finish_reason not in ("MAX_TOKENS", "LENGTH"):
            return None
        out = result.output_tokens
        reasoning = result.reasoning_tokens
        raise _NoRetryError(
            f"Milestone {milestone_num} generation exhausted the output budget "
            f"(finish_reason={finish_reason}): {out} output tokens = {reasoning} reasoning "
            f"+ {out - reasoning} content, against max_output_tokens={_MAX_OUTPUT_TOKENS}"
        )

    def _raise_if_milestone_incomplete(self, milestone_num: int, content: str) -> None:
        """Raise ``RuntimeError`` naming every structural problem found in ``content``."""
        problems: List[str] = []
        if "Acceptance Criteria" not in content:
            problems.append("no 'Acceptance Criteria' section")
        if "Verification" not in content:
            problems.append("no 'Verification' section")
        lines = [line.rstrip() for line in content.splitlines() if line.strip()]
        if not lines:
            problems.append(f"last line ends mid-line: {''!r}")
        elif not lines[-1].endswith(_COMPLETE_LINE_ENDINGS):
            problems.append(f"last line ends mid-line: {lines[-1][-60:]!r}")
        if len(lines) == 1:
            problems.append("entire body is a single line (a container repr?)")
        if problems:
            raise RuntimeError(
                f"Milestone {milestone_num} generation is structurally incomplete "
                f"({'; '.join(problems)}). Remedy: {_MILESTONE_TRUNCATION_REMEDY}."
            )

    async def _generate_with_retry(self, prompt: tuple[str, str], milestone_num: int) -> str:
        """Generate one milestone's text, validating each attempt; return the content."""
        last_error: BaseException | None = None
        for attempt in range(1, _MILESTONE_GEN_ATTEMPTS + 1):
            try:
                result = await self._llm.generate(*prompt)
                content = strip_markdown_fences(result.text)
                self._raise_if_output_budget_exhausted(milestone_num, result)
                self._raise_if_milestone_incomplete(milestone_num, content)
                return content
            except _NoRetryError:
                raise
            except (RuntimeError, ValueError, *_TRANSPORT_ERRORS) as exc:
                logger.warning(
                    "Milestone %d generation attempt %d of %d failed: %s",
                    milestone_num,
                    attempt,
                    _MILESTONE_GEN_ATTEMPTS,
                    exc,
                )
                last_error = exc
                if attempt == _MILESTONE_GEN_ATTEMPTS:
                    break
        raise RuntimeError(
            f"Milestone {milestone_num} generation failed on all "
            f"{_MILESTONE_GEN_ATTEMPTS} attempts. Last error: {last_error}"
        )

    def _run_milestone_paths(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> List[Path]:
        """Return the unresolved milestone file path of each plan position in the run's window."""
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        return [
            milestones_dir / f"MILESTONE_{starting_number + index}.md"
            for index in range(len(plan_entries))
        ]

    def _warn_strip_casualties(self, plan_text: str, contract_text: str) -> None:
        """Warn once per distinct regex literal or code span the produces strip would alter."""
        seen_literals: set[str] = set()
        seen_lines: set[str] = set()
        for text in (plan_text, contract_text):
            for literal in _strip_casualties(text):
                if literal in seen_literals:
                    continue
                seen_literals.add(literal)
                logger.warning(
                    "The %s strip alters a regex literal before the planner sees it "
                    "(write it as two adjacent literals): %s",
                    _TAG_MARKER,
                    literal,
                )
            for line in _span_casualties(text):
                if line in seen_lines:
                    continue
                seen_lines.add(line)
                logger.warning(
                    "The %s strip alters a code span before the planner sees it "
                    "(keep the tag outside the span, or split the marker into two "
                    "adjacent literals): %s",
                    _TAG_MARKER,
                    line,
                )

    def _warn_absence_prescriptions(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> None:
        """Warn about absence prescriptions, placeholder pins and scoped absences; never raise."""
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for index, path in enumerate(paths):
            if not _path_exists(path):
                continue
            text = _read_for_sweep(path)
            if text is None:
                continue
            number = starting_number + index
            for line in _scan_placeholder_pins(text):
                logger.warning(
                    "Milestone %d pins a placeholder body to NotImplementedError (the "
                    "milestone that fills it in will break the test): %s",
                    number,
                    line,
                )
            for line in _scan_absence_prescriptions(text):
                logger.warning(
                    "Milestone %d prescribes an absence without the inspection-only "
                    "marker (a test may assert a later method is absent): %s",
                    number,
                    line,
                )
            for line in _scan_scoped_absences(text):
                logger.warning(
                    "Milestone %d verifies a scoped absence (test it behaviourally; a "
                    "source grep breaks when a later milestone uses the name for another "
                    "purpose): %s",
                    number,
                    line,
                )

    def _warn_negated_phrases(
        self,
        plan_entries: list,
        starting_number: int,
        project_context: str,
        excerpts: dict,
    ) -> Dict[int, List[int]]:
        """Warn where a milestone states plain a phrase its directive text states only negated."""
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        flagged: Dict[int, List[int]] = {}
        for index, path in enumerate(paths):
            if not _path_exists(path):
                continue
            text = _read_whole_for_sweep(path)
            if text is None:
                continue
            for line, phrase in _unnegated_phrases(text, excerpts.get(index, "")):
                logger.warning(
                    "Milestone %d states un-negated a phrase its directive text states "
                    "only after NOT, NEVER or (not (check the line keeps the directive's "
                    "polarity): line %d: %s",
                    starting_number + index,
                    line,
                    phrase,
                )
                flagged.setdefault(index, []).append(line)
        return flagged

    def _warn_contradicted_signatures(
        self,
        plan_entries: list,
        starting_number: int,
        project_context: str,
        contract_text: str,
    ) -> Dict[int, List[int]]:
        """Warn where a milestone gives a function a return type the directive never states."""
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        flagged: Dict[int, List[int]] = {}
        for index, path in enumerate(paths):
            if not _path_exists(path):
                continue
            text = _read_whole_for_sweep(path)
            if text is None:
                continue
            for line, name, annotation, stated in _contradicted_signatures(
                text, contract_text
            ):
                logger.warning(
                    "Milestone %d gives %s a return type the directive text never "
                    "states for it (it states %s): line %d: -> %s",
                    starting_number + index,
                    name,
                    " or ".join(stated),
                    line,
                    annotation,
                )
                flagged.setdefault(index, []).append(line)
        return flagged

    def _append_carries(
        self,
        carried: dict,
        plan_entries: list,
        starting_number: int,
        project_context: str,
    ) -> int:
        """Append each position's carried text to its milestone file; clean the window on failure."""
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        count = 0
        try:
            for index, path in enumerate(paths):
                text = carried.get(index)
                if not text or not path.exists():
                    continue
                content = path.read_text(encoding="utf-8").rstrip("\n")
                path.write_text(
                    f"{content}\n\n{_CARRY_HEADING}\n\n{_CARRY_PREAMBLE}\n\n{text}\n",
                    encoding="utf-8",
                )
                count += 1
        except BaseException:
            for path in paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        if count:
            logger.info(
                "Appended the directive's own text to %d milestone file(s) under '%s'.",
                count,
                _CARRY_HEADING,
            )
        return count

    async def execute(self, state: GraphState) -> Dict[str, Any]:
        """Plan, generate and deliver every milestone file; return the two-key state update."""
        for key in ("directive", "project_context"):
            if not state.get(key):
                raise ValueError(f"LSEAgent.execute requires state['{key}']")
        project_context = state["project_context"]
        directive_path = self._directive_path(state)

        record = _WarningsRecord(project_context, directive_path.name)
        logger.addFilter(record)
        try:
            contract_text, golden_text, plan_text = await self._derive_stage65_sidecars(state)

            plan_entries = _parse_plan(plan_text)
            seen_ordinals: set[int] = set()
            for entry in plan_entries:
                ordinal = entry[0]
                if ordinal in seen_ordinals:
                    raise RuntimeError(
                        f"Duplicate milestone ordinal {ordinal} in the parsed plan. "
                        "Each plan entry must carry its own golden ordinal."
                    )
                seen_ordinals.add(ordinal)

            scope_map = self._compute_scope_map(plan_entries, contract_text, golden_text)
            excerpts = self._slice_to_excerpts(scope_map, contract_text)
            excerpts = {
                index: excerpts.get(entry[0], "") for index, entry in enumerate(plan_entries)
            }

            if scope_map:
                dark_sections = _dark_contract_sections(scope_map, contract_text, golden_text)
                if dark_sections:
                    logger.warning(
                        f"contract sections in no milestone slice: {dark_sections} "
                        "— prescription the LSE will never see"
                    )
            self._warn_strip_casualties(plan_text, contract_text)
            appendices = _carry_appendices(golden_text, contract_text)
            carried = {
                i: appendices.get(entry[0], "") for i, entry in enumerate(plan_entries)
            }

            starting_number = self._finalize_plan(
                plan_entries, plan_text, project_context, str(directive_path)
            )

            results = await self._run_phase2_generation(
                plan_entries, plan_text, excerpts, starting_number, project_context
            )
            self._check_phase2_results(results, plan_entries, starting_number, project_context)

            self._append_carries(carried, plan_entries, starting_number, project_context)
            self._warn_absence_prescriptions(plan_entries, starting_number, project_context)
            self._warn_negated_phrases(plan_entries, starting_number, project_context, excerpts)
            self._warn_contradicted_signatures(
                plan_entries, starting_number, project_context, contract_text
            )
            logger.info(
                "LSE wrote %d milestone file(s) starting at MILESTONE_%d.md.",
                len(plan_entries),
                starting_number,
            )
        except BaseException as exc:
            record.close(exc)
            raise
        finally:
            logger.removeFilter(record)
        record.close(None)

        return {
            "agent_name": "lead_systems_engineer",
            "milestones_content": [
                str(p.resolve())
                for p in self._run_milestone_paths(plan_entries, starting_number, project_context)
            ],
        }

    async def _generate_milestone(
        self,
        milestone_num: int,
        title: str,
        description: str,
        plan_text: str,
        contract_excerpt: str = "",
    ) -> Tuple[int, str]:
        """Render one milestone's prompt, generate it and return ``(milestone_num, content)``."""
        prompt = self._render_milestone_prompt(
            milestone_num, title, description, plan_text, contract_excerpt=contract_excerpt
        )
        content = await self._generate_with_retry(prompt, milestone_num)
        return (milestone_num, content)

    def _archive_lse_inputs(
        self,
        plan_entries: list,
        plan_text: str,
        excerpts: dict,
        starting_number: int,
        project_context: str | Path,
    ) -> None:
        """Write SYSTEM.md, one prompt file per milestone and the merged INDEX.md."""
        archive_dir = Path(project_context) / ".ai" / "synthesis"
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "SYSTEM.md").write_text(self._persona, encoding="utf-8")

        index_path = archive_dir / "INDEX.md"
        rows: Dict[int, str] = {}
        if index_path.exists():
            for line in index_path.read_text(encoding="utf-8").splitlines():
                match = _INDEX_ROW_RE.match(line)
                if match is not None:
                    rows[int(match.group(1))] = line

        for index, entry in enumerate(plan_entries):
            milestone_num = starting_number + index
            excerpt = excerpts.get(index, "")
            _system, human_content = self._render_milestone_prompt(
                milestone_num, entry[1], entry[2], plan_text, contract_excerpt=excerpt
            )
            (archive_dir / f"MILESTONE_{milestone_num}.prompt.md").write_text(
                human_content, encoding="utf-8"
            )
            found = _MANIFEST_HEADING_RE.findall(_mask_code(excerpt))
            sections = ", ".join(dict.fromkeys(found)) or "—"
            rows[milestone_num] = (
                f"| {milestone_num} | {entry[1]} | {self._model} | {len(human_content):,} "
                f"| {len(excerpt):,} | {sections} |"
            )

        body = "\n".join(rows[number] for number in sorted(rows))
        index_path.write_text(
            _INDEX_HEADER + "\n" + (body + "\n" if body else ""), encoding="utf-8"
        )
        logger.info(
            "LSE synthesis inputs archived: %d prompts → %s", len(plan_entries), archive_dir
        )

    async def _run_phase2_generation(
        self,
        plan_entries: list,
        plan_text: str,
        excerpts: dict,
        starting_number: int,
        project_context: str | Path,
    ) -> list:
        """Generate every milestone concurrently and deliver all of them or none."""
        self._archive_lse_inputs(
            plan_entries, plan_text, excerpts, starting_number, project_context
        )
        tasks = [
            self._generate_milestone(
                starting_number + i,
                entry[1],
                entry[2],
                plan_text,
                contract_excerpt=excerpts.get(i, ""),
            )
            for i, entry in enumerate(plan_entries)
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        try:
            succeeded = 0
            missing: List[int] = []
            errors: List[str] = []
            for i, result in enumerate(results):
                if isinstance(result, tuple) and len(result) == 2:
                    succeeded += 1
                    continue
                missing.append(starting_number + i)
                if isinstance(result, BaseException):
                    errors.append(f"{type(result).__name__}: {result}")
                else:
                    errors.append(f"invalid result shape: {result!r}")
            if missing:
                raise RuntimeError(
                    f"Incomplete milestone generation: {succeeded}/{len(plan_entries)} "
                    f"succeeded. Missing milestones: {missing}. Errors: {errors}"
                )
            for i, (_num, content) in enumerate(results):
                self._write_milestone(starting_number + i, content, project_context)
        except BaseException:
            for path in self._run_milestone_paths(plan_entries, starting_number, project_context):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        return results

    def _write_milestone(self, num: int, content: str, project_context: str | Path) -> Path:
        """Stamp the first milestone heading with ``num``, clean its title and write the file."""
        new_content, count = _GENERATED_HEADING_RE.subn(
            f"### Milestone {num}:", content, count=1
        )
        if count == 0:
            logger.warning(f"No '### Milestone' heading found to normalize in milestone {num}")
        else:
            content = _strip_local_label(new_content)
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        milestones_dir.mkdir(parents=True, exist_ok=True)
        path = milestones_dir / f"MILESTONE_{num}.md"
        path.write_text(content, encoding="utf-8")
        return path

    def _check_phase2_results(
        self,
        results: list,
        plan_entries: list,
        starting_number: int,
        project_context: str | Path,
    ) -> None:
        """Re-glob the milestone directory; clean the window and raise when a file is missing."""
        expected_numbers = {starting_number + i for i in range(len(plan_entries))}
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        globbed_numbers: List[int] = []
        for path in milestones_dir.glob("MILESTONE_*.md"):
            match = _MILESTONE_FILENAME_RE.match(path.name)
            if match is not None:
                globbed_numbers.append(int(match.group(1)))
        realized_numbers = {n for n in globbed_numbers if n in expected_numbers}
        if expected_numbers != realized_numbers:
            for path in self._run_milestone_paths(plan_entries, starting_number, project_context):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise RuntimeError(
                f"Missing expected milestone files: {expected_numbers - realized_numbers}"
            )
