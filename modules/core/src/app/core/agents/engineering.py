"""The Lead Systems Engineer agent: turns a directive into a milestone plan."""

import asyncio
import logging
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Dict, List, Tuple

import httpx

import app.core.llm_factory as llm_factory
from app.core.config_loader import get_default_gemini_model
from app.core.state import GraphState
from app.core.utils import resolve_blueprints_dir, strip_markdown_fences

logger = logging.getLogger(__name__)

_PROVIDER = "google"
# One ceiling for reasoning and content together on thinking models.
_MAX_OUTPUT_TOKENS = 65536
_LSE_PERSONA_FILENAME = "LEAD_SYSTEMS_ENGINEER.md"
_PLANNING_FORMAT_OVERRIDE = (
    "For this planning step ONLY, output a brief numbered list. "
    "Do NOT generate full milestone specifications."
)
_PLAN_ORDINAL_RE = re.compile(r"^(\d+)\.\s+(.*)$")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
# Underscore only: a hyphenated one-off such as SD-DOCS is not SD-class.
_SD_CLASS_RE = re.compile(r"^SD_\d+")
_PRECEDENCE_RULE = (
    "Precedence Rule: When Plan Context and Contract disagree on a prescription, "
    "follow the Contract."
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
    "- Acceptance-criteria lists (\N{SECTION SIGN}7.1): carry the contract's "
    "acceptance criteria; do NOT rewrite them into new per-milestone criteria.\n"
    "- Numbered case-ladders: render every path; do NOT merge branches whose outcomes "
    "coincide.\n"
    '- Test-coverage enumerations: an N-case "Tests must cover" list reaches the '
    "milestone as N cases; do NOT compress it to a sentence.\n"
    "- Tables and file inventories: a markdown TABLE is an enumeration; reproduce EVERY "
    "ROW, even when only VERIFYING the listed items.\n"
)
# Each tag literal is split in two so that the strip cannot cut it out of a text
# that quotes this source.
_WRAPPED_PRODUCES_TAG_RE = re.compile(
    r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?"
)
_PRODUCES_TAG_RE = re.compile(r"`?@" r"produces:\s*[^\s`]+`?[ \t]?")
_PARENTHESIZED_TAGS_RE = re.compile(
    r"[ \t]*\((?:[ \t]*`?@" r"produces:\s*[^\s`]+`?,?)+[ \t]*\)"
)
_EMPTY_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)?\s*$")
# Code grammar: "~~~" is not a fence, and backticks never pair across lines.
_FENCE_RE = re.compile(r"^\s*`{3,}")
_INLINE_CODE_RE = re.compile(r"(`+)([^`]*)\1")
# A marker with no payload is no coverage map, so the payload must not be optional.
_COVERAGE_MAP_RE = re.compile(r"\(Covers Contract\s+([^)]+)\)")
_GOLDEN_BULLET_RE = re.compile(r"^(\d+)\.\s")
_GLOBAL_SECTIONS_RE = re.compile(
    r"^\*\*Global sections:\*\*[ \t]*(\S.*)$", re.MULTILINE
)
_RANGE_DASH_RE = re.compile("[-\N{EN DASH}\N{EM DASH}]")
_SECTION_SEPARATOR_RE = re.compile(r"[+,]")
_SECTION_TOKEN_RE = re.compile("\N{SECTION SIGN}?\\d+(?:\\.\\d+)*")
_SECTION_ID_RE = re.compile(r"\d+(?:\.\d+)*")
# Without MULTILINE, finditer over a contract sees only a heading on its first line.
_CONTRACT_HEADING_RE = re.compile(r"^(#{2,4})\s+(\d+(?:\.\d+)*)", re.MULTILINE)
# Use with fullmatch: "$" alone also accepts a name that ends in a newline.
_MILESTONE_FILE_RE = re.compile(r"^MILESTONE_(\d+)\.md$")
_MILESTONE_GEN_ATTEMPTS = 3
# What a finished line ends in; "|" lets a trailing table row pass.
_COMPLETE_LINE_ENDINGS = (
    ".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|",
)  # fmt: skip
_MILESTONE_TRUNCATION_REMEDY = (
    "re-roll; if it truncates again the section is over-capacity and must be split"
)
# httpx.TransportError covers RemoteProtocolError, the timeouts and ConnectError.
_TRANSPORT_ERRORS = (httpx.TransportError, ConnectionError, TimeoutError)

# Strip-survival sweep.
_REGEX_LITERAL_RE = re.compile(r"""re\.compile\(\s*r?(?:"[^"\n]*"|'[^'\n]*')""")
_CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")

# Absence, placeholder-pin and scoped-absence detectors.
_ABSENCE_AC_RE = re.compile(r"(?i)(?:\bcontains?\s+no\b[^\n]{0,40}\b(?:stubs?|declarations?)\b|\bdoes\s+not\s+(?:declare|define)\b[^\n]{0,20}`|\bno\b[^\n]{0,40}\b(?:method|stub)\b[^\n]{0,30}\b(?:is|are)\s+declared\b|\bdoes\s+not\s+contain\b[^\n]{0,40}\bstubs?\b)")  # fmt: skip  # noqa: E501
_NO_STUB_CLAUSE_RE = re.compile(r"(?i)\b(?:do\s+not|must\s+not)\b[^\n]{0,40}?\b(?:declare|stub)\b[^\n]{0,80}?`(?:_[A-Za-z]\w*|execute)(?:\(\))?`")  # fmt: skip  # noqa: E501
_ABSENCE_GUARD_RE = re.compile(r"(?i)inspection-only|no test asserts absence|do not assert (?:the )?absence|verified by (?:code |review )?inspection|\bdo\s+not\b[^\n]{0,40}\bassert\w*\b[^\n]{0,100}\bare\s+absent\b")  # fmt: skip  # noqa: E501
_PLACEHOLDER_PIN_RE = re.compile(r"(?i)\b(?:asserts?|pytest\.raises)\b[^\n]{0,120}\bNotImplementedError\b")  # fmt: skip  # noqa: E501
_PLACEHOLDER_SCAN_GUARD_RE = re.compile(r"(?i)\bno\b[^\n]{0,80}\bplaceholder\b|no_placeholder")  # fmt: skip  # noqa: E501
_SCOPED_ABSENCE_RE = re.compile(r"(?i)\bverify\s+no\b[^\n]{0,160}\bfor\s+\w")
_BEHAVIOURAL_GUARD_RE = re.compile(r"(?i)\bbehaviou?ral(?:ly)?\b|\bdecoy\b")

# Negated-phrase check.
_NEGATION_MARK_RE = re.compile(r"(?:\bNOT\b|\bNEVER\b|\(not\b)[ \t]+")
_PHRASE_END_RE = re.compile(
    r"[.,;:()\[\]" "\N{EM DASH}\N{EN DASH}" r"!?]|\s-\s|$"
)
_NEGATED_BEFORE_RE = re.compile(r"(?i)(?:\bnot\b|\bnever\b|\bno\b|n't\b|\bwithout\b|\brather than\b|\binstead of\b|\bnor\b)[^.;:!?]*$")  # fmt: skip  # noqa: E501
_NEGATED_PHRASE_WORDS = 3

# Contradicted-signature check.
_SIGNATURE_NAME_RE = re.compile(r"(?<![\w.])(?:def\s+)?([A-Za-z_]\w*)\(")
_ARROW_RE = re.compile(r"\s*->\s*")
_UNION_BAR_RE = re.compile(r"\s*\|\s*(?=[A-Za-z_])")
_SIGNATURE_SPAN = 600
_TYPING_ALIASES = {"Dict": "dict", "List": "list", "Tuple": "tuple", "Set": "set", "FrozenSet": "frozenset", "Type": "type"}  # fmt: skip  # noqa: E501
_BUILTIN_TYPES = frozenset({"dict", "list", "tuple", "set", "frozenset", "str", "int", "float", "bool", "bytes", "None", "object", "type", "complex", "bytearray"})  # fmt: skip  # noqa: E501

# The directive's carried text.
_CARRY_HEADING = "## Carried from the directive"
_CARRY_PREAMBLE = (
    "The text below is the directive's own, copied verbatim. Where it and the "
    "specification above differ, the text below governs. Each numbered case below "
    "is a test of every clause it states; a line above that names a case by number "
    "points to it and does not restate it."
)
_CARRIED_FROM_PREFIX = "*From the contract: "
_CARRY_LINE_RE = re.compile(r"^[ \t]*\*Carry:\*[ \t]*(.+?)[ \t]*$")
_CARRY_REF_RE = re.compile(
    "^\N{SECTION SIGN}" r"(\d+(?:\.\d+)*)(?:\s+\[([^\]]+)\])?\s+(\S.*)$"
)
_CARRY_ITEM_RE = re.compile(r"^(\()?(\d+)(?(1)\))$")
_ITEM_MARKER_RE = re.compile(r"^([ \t]*)(?:(\d+)\.|\((\d+)\))[ \t]")
_GROUP_LEAD_RE = re.compile(r"^[-*][ \t]+\*\*(.+?)\*\*")
_LIST_BREAK_RE = re.compile(r"^[ \t]*(?:#|[-*+][ \t]|\d+\.[ \t]|\(\d+\)[ \t])")
_HISTORY_LABEL_RE = re.compile(r"[ \t]*\((?i:amendments?) #[^()\n]*\)")

# Run warnings record.
_WARNINGS_FILENAME = "WARNINGS.md"

# Coverage-completeness sweep.
_GATE_SECTIONS_RE = re.compile(r"^\*\*Gate sections:\*\*[ \t]*(\S.*)$", re.MULTILINE)

# Synthesis archive. The manifest pattern keeps a letter suffix such as "5.3b".
_INDEX_HEADER = (
    "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"
)
_INDEX_SEPARATOR = "|---|---|---|---|---|---|"
_INDEX_ROW_RE = re.compile(r"^\| (\d+) \|")
_MANIFEST_HEADING_RE = re.compile(r"^#{2,4}\s+(\d+(?:\.\d+)*[a-z]?)", re.MULTILINE)

# Milestone writer: the heading stamp and the title's local-label strip.
_GENERATED_HEADING_RE = re.compile(r"^###\s+Milestone\b[^\n:]*:?", re.MULTILINE)
_LOCAL_LABEL_LEAD_RE = re.compile(
    r"^[ \t]*M\d+(?:[ \t]+[-" "\N{EN DASH}\N{EM DASH}" r"]|:)[ \t]+(?=\S)"
)
_LOCAL_LABEL_TAIL_RE = re.compile(r"(?<=\S)[ \t]*\(M\d+\)[ \t]*$")


def _load_lse_persona() -> str:
    """Return the persona text; a missing file is a broken install and raises."""
    persona_path = resolve_blueprints_dir() / "personas" / _LSE_PERSONA_FILENAME
    if not persona_path.is_file():
        raise RuntimeError(
            f"LSE persona file not found: {persona_path}. "
            "Planning cannot run without it."
        )
    return persona_path.read_text(encoding="utf-8")


def _normalize_section_id(token: str) -> str:
    """Return ``token`` without surrounding whitespace or leading section signs."""
    return re.sub("^[\\s\N{SECTION SIGN}]+", "", token.strip())


def _mask_code(text: str) -> str:
    """Return ``text`` with fenced blocks and inline code spans turned to spaces.

    Length, offsets and line breaks are kept. A fence that is never closed
    masks through the end of the text.
    """
    masked = []
    in_fence = False
    for line in text.splitlines(keepends=True):
        body = line.splitlines()[0]
        if _FENCE_RE.match(body):
            in_fence = not in_fence
            code = " " * len(body)
        elif in_fence:
            code = " " * len(body)
        else:
            code = _INLINE_CODE_RE.sub(lambda span: " " * len(span.group()), body)
        masked.append(code + line[len(body) :])
    return "".join(masked)


def _expand_dash_chunk(chunk: str) -> List[str]:
    """Return the ids of a chunk that holds a dash.

    A well-formed range is expanded over its last component. Anything else
    keeps every part, normalised.
    """
    # Blank is judged before normalising: a bare section sign stays as "".
    parts = [
        _normalize_section_id(part)
        for part in _RANGE_DASH_RE.split(chunk)
        if part.strip()
    ]
    if len(parts) != 2 or not all(_SECTION_ID_RE.fullmatch(part) for part in parts):
        return parts
    start_head, _, start_tail = parts[0].rpartition(".")
    end_head, _, end_tail = parts[1].rpartition(".")
    # An end without a head inherits the start's whole head.
    if end_head and end_head != start_head:
        return parts
    first, last = int(start_tail), int(end_tail)
    if last < first:
        return parts
    prefix = f"{start_head}." if start_head else ""
    return [f"{prefix}{number}" for number in range(first, last + 1)]


def _tokenize_section_list(payload: str) -> List[str]:
    """Return the section ids of ``payload`` in declaration order, repeats kept."""
    section_ids: List[str] = []
    for chunk in _SECTION_SEPARATOR_RE.split(payload):
        chunk = chunk.strip()
        if not chunk:
            continue
        if _RANGE_DASH_RE.search(chunk):
            section_ids.extend(_expand_dash_chunk(chunk))
        else:
            section_ids.extend(
                _normalize_section_id(token)
                for token in _SECTION_TOKEN_RE.findall(chunk)
            )
    return section_ids


def _extract_golden_path(directive_text: str) -> str | None:
    """Return the Golden Path body under Distilled Wisdom, or ``None`` if unusable."""
    wisdom = re.search(r"## Distilled Wisdom[^\n]*\n", directive_text)
    if wisdom is None:
        return None
    # Each slice keeps its heading's newline, so a heading on the very next
    # line still reads as a boundary.
    section = directive_text[wisdom.end() - 1 :].split("\n## ", 1)[0]
    golden = re.search(r"### Golden Path[^\n]*\n", section)
    if golden is None:
        return None
    body = re.split(r"\n#{1,3} ", section[golden.end() - 1 :], maxsplit=1)[0]
    return body.strip() or None


def _parse_plan(plan_text: str) -> List[Tuple[int, str, str]]:
    """Return ``(ordinal, title, scope)`` for each unindented numbered entry."""
    entries = []
    for line in plan_text.splitlines():
        # An indented "N." line is a sub-list item, not a milestone.
        if line.startswith((" ", "\t")):
            continue
        line = re.sub(r"^[-*]\s+", "", line)
        match = _PLAN_ORDINAL_RE.match(line)
        if match is None:
            continue
        # Bold goes first: it may wrap the title-scope separator.
        rest = _BOLD_RE.sub(r"\1", match.group(2))
        # No bare hyphen: titles contain hyphens.
        title, *scope = re.split(
            "(?:[\N{EM DASH}\N{EN DASH}]|:\\s)", rest, maxsplit=1
        )
        entries.append((int(match.group(1)), title.strip(), "".join(scope).strip()))
    return entries


def _strip_produces_tags(text: str) -> str:
    """Return ``text`` without its produces annotations; untagged lines are kept."""
    marker = "@" "produces"
    if marker not in text:
        return text
    # A wrapped tag spans two lines, so it must go before the text is split.
    unwrapped = _WRAPPED_PRODUCES_TAG_RE.sub("\n", text)
    kept = []
    for line in unwrapped.splitlines(keepends=True):
        if marker not in line:
            kept.append(line)
            continue
        body = line.splitlines()[0]
        ending = line[len(body) :]
        stripped = _PRODUCES_TAG_RE.sub("", _PARENTHESIZED_TAGS_RE.sub("", body))
        if stripped == body:
            # The line only mentions the marker: it held no tag.
            kept.append(line)
            continue
        stripped = stripped.rstrip()
        if not _EMPTY_LIST_ITEM_RE.match(stripped):
            kept.append(stripped + ending)
    return "".join(kept)


def _strip_casualties(text: str) -> List[str]:
    """Return the regex literals of ``text`` that the produces strip would alter."""
    if "@" "produces" not in text:
        return []
    stripped = _strip_produces_tags(text)
    return [
        match.group(0)
        for match in _REGEX_LITERAL_RE.finditer(text)
        if match.group(0) not in stripped
    ]


def _span_casualties(text: str) -> List[str]:
    """Return the stripped lines whose code spans hold a tag among other text."""
    marker = "@" "produces"
    if marker not in text:
        return []
    return [
        line.strip()
        for line in text.splitlines()
        if marker in line
        and any(
            not _PRODUCES_TAG_RE.fullmatch(span.group(0))
            and _PRODUCES_TAG_RE.search(span.group(2))
            for span in _CODE_SPAN_RE.finditer(line)
        )
    ]


def _scan_absence_prescriptions(text: str) -> List[str]:
    """Return the lines of ``text`` that prescribe an unmarked absence.

    A no-stub clause counts only when no line of ``text`` carries the guard,
    and then only the first one.
    """
    lines = text.splitlines()
    hits = [
        line
        for line in lines
        if _ABSENCE_AC_RE.search(line) and not _ABSENCE_GUARD_RE.search(line)
    ]
    if not _ABSENCE_GUARD_RE.search(text):
        for line in lines:
            if _NO_STUB_CLAUSE_RE.search(line):
                hits.append(line)
                break
    return hits


def _scan_placeholder_pins(text: str) -> List[str]:
    """Return the lines that pin a placeholder body to ``NotImplementedError``."""
    return [
        line
        for line in text.splitlines()
        if _PLACEHOLDER_PIN_RE.search(line)
        and not _PLACEHOLDER_SCAN_GUARD_RE.search(line)
    ]


def _scan_scoped_absences(text: str) -> List[str]:
    """Return the lines that verify a scoped absence other than behaviourally."""
    return [
        line
        for line in text.splitlines()
        if _SCOPED_ABSENCE_RE.search(line) and not _BEHAVIOURAL_GUARD_RE.search(line)
    ]


def _negated_phrases(text: str) -> List[str]:
    """Return the first words of each run that follows a negation mark."""
    phrases: Dict[str, str] = {}
    for line in text.split("\n"):
        for mark in _NEGATION_MARK_RE.finditer(line):
            rest = line[mark.end() :]
            words = rest[: _PHRASE_END_RE.search(rest).start()].split()
            if len(words) < _NEGATED_PHRASE_WORDS:
                continue
            phrase = " ".join(words[:_NEGATED_PHRASE_WORDS])
            phrases.setdefault(phrase.casefold(), phrase)
    return list(phrases.values())


def _phrase_re(phrase: str) -> re.Pattern:
    """Return the pattern that finds ``phrase`` outside a word or a code span."""
    words = r"\s+".join(re.escape(word) for word in phrase.split())
    return re.compile(rf"(?i)(?<![\w`]){words}(?![\w`])")


def _unnegated_lines(text: str, pattern: re.Pattern) -> List[int]:
    """Return the numbers of the lines that hold a match with no negation before it."""
    return [
        number
        for number, line in enumerate(text.split("\n"), start=1)
        if any(
            not _NEGATED_BEFORE_RE.search(line[: match.start()])
            for match in pattern.finditer(line)
        )
    ]


def _unnegated_phrases(text: str, excerpt: str) -> List[Tuple[int, str]]:
    """Return ``(line, phrase)`` where the plan drops a carried text's negation.

    A phrase that the carried text or ``excerpt`` also states un-negated is
    skipped. A ``text`` with no carried section has no hits.
    """
    synthesized, heading, carried = text.partition(f"\n{_CARRY_HEADING}\n")
    if not heading:
        return []
    hits: List[Tuple[int, str]] = []
    for phrase in _negated_phrases(carried):
        pattern = _phrase_re(phrase)
        if _unnegated_lines(carried, pattern) or _unnegated_lines(excerpt, pattern):
            continue
        hits.extend(
            (line, phrase) for line in _unnegated_lines(synthesized, pattern)
        )
    return sorted(hits, key=lambda hit: hit[0])


def _close_paren(text: str, start: int) -> int:
    """Return the index of the ``)`` that closes the ``(`` at ``start``, or -1."""
    depth = 0
    for index in range(start, min(len(text), start + _SIGNATURE_SPAN)):
        character = text[index]
        if character == "`":
            return -1
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return index
    return -1


def _return_type(text: str, pos: int) -> str | None:
    """Return the annotation after an arrow at ``pos``, or ``None``."""
    arrow = _ARROW_RE.match(text, pos)
    if arrow is None:
        return None
    index = arrow.end()
    depth = 0
    while index < len(text):
        character = text[index]
        if depth:
            if character in "`\n":
                return None
            depth += {"[": 1, "]": -1}.get(character, 0)
            index += 1
        elif character.isalnum() or character in "_.":
            index += 1
        elif character == "[":
            depth = 1
            index += 1
        else:
            bar = _UNION_BAR_RE.match(text, index)
            if bar is None:
                break
            index = bar.end()
    if depth:
        return None
    return text[arrow.end() : index].rstrip(".") or None


def _signatures(text: str) -> List[Tuple[int, str, str]]:
    """Return ``(line, name, return_type)`` for each signature, in text order."""
    signatures = []
    for match in _SIGNATURE_NAME_RE.finditer(text):
        # The match ends just past the opening parenthesis.
        close = _close_paren(text, match.end() - 1)
        if close == -1:
            continue
        returned = _return_type(text, close + 1)
        if returned is None:
            continue
        line = text.count("\n", 0, match.start(1)) + 1
        signatures.append((line, match.group(1), returned))
    return signatures


def _split_top(text: str, sep: str) -> List[str]:
    """Split ``text`` at each ``sep`` that no bracket or parenthesis encloses."""
    parts: List[str] = []
    depth = 0
    start = 0
    for index, character in enumerate(text):
        if character in "[(":
            depth += 1
        elif character in "])":
            depth -= 1
        elif character == sep and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def _type_origins(annotation: str) -> frozenset | None:
    """Return the outer types of ``annotation``, or ``None`` if one is no type."""
    compact = re.sub(r"\s+", "", annotation).replace("typing.", "")
    origins: set = set()
    for member in _split_top(compact, "|"):
        head, bracket, inner = member.partition("[")
        head = head.rsplit(".", 1)[-1]
        if bracket and head in ("Optional", "Union"):
            for argument in _split_top(inner.removesuffix("]"), ","):
                found = _type_origins(argument)
                if found is None:
                    return None
                origins |= found
            if head == "Optional":
                origins.add("None")
            continue
        head = _TYPING_ALIASES.get(head, head)
        if head not in _BUILTIN_TYPES:
            # A lone letter is a type variable; a lower-case name is a variable.
            bare = head.lstrip("_")
            if len(bare) < 2 or not bare[0].isupper():
                return None
        origins.add(head)
    return frozenset(origins)


def _contradicted_signatures(
    text: str, contract_text: str
) -> List[Tuple[int, str, str, List[str]]]:
    """Return ``(line, name, annotation, stated)`` for each unstated return type.

    The contract and the carried text state the types; the part above the
    carried heading is checked against them.
    """
    synthesized, heading, carried = text.partition(f"\n{_CARRY_HEADING}\n")
    if not heading:
        return []
    stated: Dict[str, Dict[frozenset, str]] = {}
    for source in (contract_text, carried):
        for _, name, annotation in _signatures(source):
            origins = _type_origins(annotation)
            if origins is not None:
                stated.setdefault(name, {}).setdefault(origins, annotation)
    hits = []
    for line, name, annotation in _signatures(synthesized):
        origins = _type_origins(annotation)
        if origins is None or name not in stated or origins in stated[name]:
            continue
        hits.append((line, name, annotation, sorted(stated[name].values())))
    return hits


def _synthesized_part(text: str) -> str:
    """Return ``text`` up to the carried section, or all of it if there is none."""
    return text.split(f"\n{_CARRY_HEADING}\n", 1)[0]


def _read_whole_for_sweep(path: Path) -> str | None:
    """Return the file's text, or log why it cannot be read and return ``None``."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        logger.warning("Could not read %s for the warning sweep: %s", path, exc)
        return None


def _read_for_sweep(path: Path) -> str | None:
    """As ``_read_whole_for_sweep``, without the carried section."""
    text = _read_whole_for_sweep(path)
    return None if text is None else _synthesized_part(text)


def _golden_bullets(golden_text: str) -> Dict[int, str]:
    """Return each numbered bullet of the golden path, keyed by its ordinal."""
    bullets: Dict[int, List[str]] = {}
    current: List[str] | None = None
    # Masking keeps line breaks, so the two line lists align.
    lines = zip(golden_text.split("\n"), _mask_code(golden_text).split("\n"))
    for raw, masked in lines:
        opening = _GOLDEN_BULLET_RE.match(masked)
        if opening:
            current = bullets[int(opening.group(1))] = [raw]
        elif raw.startswith(("#", "**[")):
            current = None
        elif current is not None:
            current.append(raw)
    for body in bullets.values():
        while not body[-1].strip():
            body.pop()
    return {ordinal: "\n".join(body) for ordinal, body in bullets.items()}


def _contract_section(contract_text: str, section: str) -> str | None:
    """Return the body of the numbered section ``section``, or ``None``."""
    headings = list(_CONTRACT_HEADING_RE.finditer(_mask_code(contract_text)))
    for position, heading in enumerate(headings):
        if heading.group(2) != section:
            continue
        level = len(heading.group(1))
        end = next(
            (
                later.start()
                for later in headings[position + 1 :]
                if len(later.group(1)) <= level
            ),
            len(contract_text),
        )
        newline = contract_text.find("\n", heading.end())
        start = len(contract_text) if newline == -1 else newline + 1
        return contract_text[start:end]
    return None


def _contract_group(section_text: str, label: str) -> List[str]:
    """Return the lines of the one group whose bold lead starts with ``label``."""
    label_re = re.compile(rf"{re.escape(label)}(?![\w-])")
    lines = section_text.split("\n")
    starts = [
        index
        for index, line in enumerate(lines)
        if (lead := _GROUP_LEAD_RE.match(line)) and label_re.match(lead.group(1))
    ]
    if len(starts) != 1:
        raise ValueError(f"{len(starts)} groups led by [{label}], not one")
    group = [lines[starts[0]]]
    for line in lines[starts[0] + 1 :]:
        if line.strip() and not line.startswith((" ", "\t")):
            break
        group.append(line)
    return group


def _parse_carry_items(spec: str) -> Tuple[List[int], bool]:
    """Return the item numbers of ``spec`` as written, and whether they are ``(n)``."""
    numbers: List[int] = []
    styles: set = set()
    for part in spec.split(","):
        part = part.strip()
        bounds = [
            _CARRY_ITEM_RE.fullmatch(bound.strip())
            for bound in _RANGE_DASH_RE.split(part)
        ]
        if len(bounds) > 2 or not all(bounds):
            raise ValueError(f"{part!r} is not an item number or range")
        styles.update(bound.group(1) is not None for bound in bounds)
        first, last = int(bounds[0].group(2)), int(bounds[-1].group(2))
        if last < first:
            raise ValueError(f"{part!r} runs backwards")
        numbers.extend(range(first, last + 1))
    if len(styles) > 1:
        raise ValueError("it mixes (n) and n items")
    return numbers, True in styles


def _carry_items(
    block: str, parenthesized: bool
) -> Tuple[List[str], Dict[int, str], set[int]]:
    """Return ``(lead_lines, items, lazy_numbers)`` for the items of ``block``.

    An item is lazy when an unindented continuation line may have been cut
    from it.
    """
    lines = block.split("\n")
    style = 3 if parenthesized else 2
    markers = {
        index: marker
        for index, line in enumerate(lines)
        if (marker := _ITEM_MARKER_RE.match(line)) and marker.group(style)
    }
    if not markers:
        return lines, {}, set()
    depth = min(len(marker.group(1)) for marker in markers.values())
    starts = [index for index, m in markers.items() if len(m.group(1)) == depth]
    items: Dict[int, str] = {}
    lazy: set[int] = set()
    for start in starts:
        end = start + 1
        while end < len(lines) and (
            not lines[end].strip()
            or len(lines[end]) - len(lines[end].lstrip(" \t")) > depth
        ):
            end += 1
        number = int(markers[start].group(style))
        if number in items:
            continue
        items[number] = "\n".join(lines[start:end]).rstrip()
        if (
            end < len(lines)
            and lines[end - 1].strip()
            and not _LIST_BREAK_RE.match(lines[end])
        ):
            lazy.add(number)
    return lines[: starts[0]], items, lazy


def _resolve_carry_ref(
    ref: str, contract_text: str
) -> Tuple[str, List[Tuple[int, int, bool]]]:
    """Return one reference's contract text and ``(number, line_count, lazy)`` list.

    Raises ``ValueError`` when the reference does not resolve in full.
    """
    parsed = _CARRY_REF_RE.fullmatch(ref)
    if parsed is None:
        raise ValueError(
            "it is not of the form \N{SECTION SIGN}<section> [<group>] <items>"
        )
    section, label, spec = parsed.groups()
    numbers, parenthesized = _parse_carry_items(spec)
    body = _contract_section(contract_text, section)
    if body is None:
        raise ValueError(f"the contract has no \N{SECTION SIGN}{section}")
    block = body if label is None else "\n".join(_contract_group(body, label))
    lead, items, lazy = _carry_items(block, parenthesized)
    wanted = list(dict.fromkeys(numbers))
    missing = [str(number) for number in wanted if number not in items]
    if missing:
        raise ValueError(f"no item {', '.join(missing)} there")
    parts = [f"{_CARRIED_FROM_PREFIX}{ref}*"]
    group_lead = "\n".join(lead).rstrip()
    if label is not None and group_lead:
        parts.append(group_lead)
    parts.append("\n".join(items[number] for number in wanted))
    triples = [
        (number, items[number].count("\n") + 1, number in lazy) for number in wanted
    ]
    return "\n\n".join(parts), triples


def _carry_resolutions(
    golden_text: str, contract_text: str
) -> Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]]:
    """Return each bullet's ``(ref, text, items)`` list, empty if it routes nothing.

    An unresolvable reference raises ``RuntimeError``.
    """
    resolutions: Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]] = {}
    for ordinal, bullet in _golden_bullets(golden_text).items():
        resolved = resolutions[ordinal] = []
        for line in bullet.split("\n"):
            carry = _CARRY_LINE_RE.match(line)
            if carry is None:
                continue
            for ref in carry.group(1).split(";"):
                ref = ref.strip()
                if not ref:
                    continue
                try:
                    text, items = _resolve_carry_ref(ref, contract_text)
                except ValueError as exc:
                    raise RuntimeError(
                        f"Golden bullet {ordinal} carries an unresolvable reference "
                        f"{ref!r}: {exc}."
                    ) from exc
                resolved.append((ref, text, items))
    return resolutions


def _carry_appendices(golden_text: str, contract_text: str) -> Dict[int, str]:
    """Return each bullet with its routed contract text, cleaned of annotations."""
    bullets = _golden_bullets(golden_text)
    appendices = {}
    for ordinal, resolved in _carry_resolutions(golden_text, contract_text).items():
        joined = "\n\n".join([bullets[ordinal], *(text for _, text, _ in resolved)])
        appendices[ordinal] = _HISTORY_LABEL_RE.sub("", _strip_produces_tags(joined))
    return appendices


def _assert_unique_ordinals(plan_entries: List[Tuple[int, str, str]]) -> None:
    """Raise ``RuntimeError`` on the first ordinal that two entries share.

    Only meaningful before the plan is renumbered, which makes every ordinal
    unique.
    """
    seen: set = set()
    for entry in plan_entries:
        ordinal = entry[0]
        if ordinal in seen:
            raise RuntimeError(
                f"Duplicate milestone ordinal {ordinal} in the parsed plan. "
                "Give every plan entry its own number."
            )
        seen.add(ordinal)


def _warn_dark_sections(
    scope_map: Dict[int, List[str]], contract_text: str, golden_text: str
) -> None:
    """Warn of the contract sections that no milestone slice holds.

    A heading is covered when a scoped id is the heading itself, an ancestor or
    a descendant of it. A gate section and its descendants are not reported.
    An empty scope map means no scoping, so nothing is reported.
    """
    if not scope_map:
        return
    covered = {
        _normalize_section_id(token)
        for tokens in scope_map.values()
        for token in tokens
    }
    gate_line = _GATE_SECTIONS_RE.search(_mask_code(golden_text))
    gates = (
        [
            _normalize_section_id(token)
            for token in _tokenize_section_list(gate_line.group(1))
        ]
        if gate_line
        else []
    )
    dark_sections: set = set()
    for heading in _CONTRACT_HEADING_RE.finditer(_mask_code(contract_text)):
        section = heading.group(2)
        if any(
            section == scoped
            or section.startswith(f"{scoped}.")
            or scoped.startswith(f"{section}.")
            for scoped in covered
        ):
            continue
        if any(section == gate or section.startswith(f"{gate}.") for gate in gates):
            continue
        dark_sections.add(section)
    if dark_sections:
        logger.warning(
            "contract sections in no milestone slice: %s \N{EM DASH} prescription "
            "the LSE will never see",
            sorted(dark_sections),
        )


def _strip_local_label(content: str) -> str:
    """Return ``content`` without the plan-local label in its first heading title.

    Only the rest of the first milestone heading's line changes. A title that
    would be left blank keeps the content as it is.
    """
    heading = _GENERATED_HEADING_RE.search(content)
    if heading is None:
        return content
    end = content.find("\n", heading.end())
    if end == -1:
        end = len(content)
    title = _LOCAL_LABEL_LEAD_RE.sub(" ", content[heading.end() : end], count=1)
    title = _LOCAL_LABEL_TAIL_RE.sub("", title, count=1)
    if not title.strip():
        return content
    return content[: heading.end()] + title + content[end:]


def _remove_files(paths: List[Path]) -> None:
    """Remove each path that exists; a failed removal never stops the others."""
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


class _WarningsRecord(logging.Filter):
    """Copies one run's warnings into ``.ai/synthesis/WARNINGS.md``.

    A filter, not a handler: a handler on this logger would end Python's
    last-resort output, which is the terminal's only copy. A failed write is
    passed over, so the record never changes a run's outcome.
    """

    def __init__(self, project_context: str, directive_name: str):
        super().__init__()
        self._path = Path(project_context) / ".ai" / "synthesis" / _WARNINGS_FILENAME
        self._count = 0
        self._append(f"## {directive_name}\n\n")

    def filter(self, record: logging.LogRecord) -> bool:
        """Record a warning or worse, and let every record through."""
        if record.levelno >= logging.WARNING:
            try:
                message = record.getMessage()
            except Exception:
                message = str(record.msg)
            message = message.replace("\n", "\n  ")
            self._append(f"- {message}\n")
            self._count += 1
        return True

    def close(self, error: BaseException | None) -> None:
        """Write the run's closing line; ``error`` is what stopped the run."""
        closing = f"{self._count} warning(s)."
        if error is not None:
            closing = f"Stopped by {type(error).__name__} after {closing}"
        gap = "\n" if self._count else ""
        self._append(f"{gap}{closing}\n\n")

    def _append(self, text: str) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(text)
        # ValueError covers text that UTF-8 cannot encode.
        except (OSError, ValueError):
            pass


class _NoRetryError(RuntimeError):
    """A generation failure that another attempt would only repeat."""


class LSEAgent:
    """Plans the milestones of one directive with a single LLM client."""

    def __init__(self, llm_config: Dict[str, Any] | None = None):
        """Resolve the model, build the client and load the persona, or raise.

        ``llm_config`` is reserved for a future override and is not used.
        """
        self._model = get_default_gemini_model()
        self._llm = llm_factory.create_llm_client(
            provider=_PROVIDER,
            model=self._model,
            max_output_tokens=_MAX_OUTPUT_TOKENS,
        )
        self._persona = _load_lse_persona()

    def _directive_path(self, state: GraphState) -> Path:
        """Return the directive file's path from the state metadata."""
        return Path(state["metadata"]["directive_path"])

    def _sidecar(self, directive_path: Path, suffix: str) -> Path:
        """Return the file beside the directive named by its stem plus ``suffix``."""
        return directive_path.parent / (directive_path.stem + suffix)

    async def _generate_plan(self, state: GraphState) -> str:
        """Return the model's numbered milestone list for the directive, unchanged."""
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

    def _render_milestone_prompt(
        self,
        milestone_num: int,
        title: str,
        description: str,
        plan_text: str,
        contract_excerpt: str = "",
    ) -> Tuple[str, str]:
        """Return ``(system, human_content)`` for one milestone, with no I/O."""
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
                "In-scope Contract Excerpt \N{EM DASH} the authoritative source for "
                "every prescription below:\n\n"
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

    async def _derive_stage65_sidecars(
        self, state: GraphState
    ) -> Tuple[str, str, str]:
        """Return ``(contract_text, golden_text, plan_text)`` for the directive.

        The plan comes from the first tier that applies: the golden path sidecar
        (3), the Golden Path embedded in the directive (4), or the model (5).
        ``golden_text`` is empty on tiers 4 and 5. An SD-class directive with no
        golden path sidecar raises ``RuntimeError``.
        """
        # Read before anything else, so that a missing key raises on every tier.
        directive = state["directive"]
        # An absent or empty path has no name, so ``with_suffix`` raises ValueError.
        directive_path = Path(state.get("metadata", {}).get("directive_path", ""))
        golden_path_file = directive_path.with_suffix(".golden.md")
        contract_path = directive_path.with_suffix(".contract.md")

        contract_text = ""
        if contract_path.exists():
            contract_text = contract_path.read_text(encoding="utf-8")
            logger.info("Stage 6.5: loaded contract sidecar %s.", contract_path)

        if _SD_CLASS_RE.match(directive_path.stem) and not golden_path_file.exists():
            raise RuntimeError(
                f"SD-class directive {directive_path.name} has no "
                f"{golden_path_file.name}. Add it through a Framework Architect "
                "close packet."
            )

        if golden_path_file.exists():
            golden_text = golden_path_file.read_text(encoding="utf-8")
            logger.info(
                "Stage 6.5 Tier 3: routing on golden path sidecar %s.",
                golden_path_file,
            )
            return contract_text, golden_text, golden_text

        embedded = _extract_golden_path(directive)
        if embedded is not None:
            logger.info(
                "Stage 6.5 Tier 4: routing on the embedded Golden Path in %s.",
                directive_path.name,
            )
            return contract_text, "", embedded

        logger.info(
            "Stage 6.5 Tier 5: no golden path for %s; generating a plan.",
            directive_path.name,
        )
        return contract_text, "", await self._generate_plan(state)

    def _compute_scope_map(
        self,
        plan_entries: List[Tuple[int, str, str]] | None,
        contract_text: str,
        golden_text: str,
    ) -> Dict[int, List[str]]:
        """Return the in-scope section ids of each mapped golden bullet.

        Keys are the golden path's own bullet ordinals. Each list holds the
        global sections, then the bullet's own, without repeats. The map is
        empty when there is no contract or no coverage map. Coverage maps
        without a ``**Global sections:**`` header raise ``RuntimeError``.
        ``plan_entries`` only feeds the log of uncovered ordinals.
        """
        if not contract_text.strip():
            return {}
        # Anything inside code is an example, not structure.
        golden = _mask_code(golden_text)
        if _COVERAGE_MAP_RE.search(golden) is None:
            logger.warning(
                "Stage 6.5: a contract is present but the golden path carries no "
                "'(Covers Contract ...)' coverage maps; falling back to the "
                "pre-Stage-6.5 shape and injecting no contract excerpt. An unscoped "
                "whole-contract blob is not a substitute for a scoped one "
                "\N{EM DASH} add coverage maps to the golden path to enable scoping."
            )
            return {}

        header = _GLOBAL_SECTIONS_RE.search(golden)
        if header is None:
            raise RuntimeError(
                "Stage 6.5: the golden path carries coverage maps but no "
                "'**Global sections:**' header. Add the header, with its section "
                "list on the same line and outside code."
            )
        global_sections = _tokenize_section_list(header.group(1))

        covered: Dict[int, List[str]] = {}
        ordinal = None
        # Line by line, so that a map wrapped across lines contributes nothing.
        for line in golden.splitlines():
            bullet = _GOLDEN_BULLET_RE.match(line)
            if bullet:
                ordinal = int(bullet.group(1))
            if ordinal is None:
                continue
            for coverage in _COVERAGE_MAP_RE.finditer(line):
                covered.setdefault(ordinal, []).extend(
                    _tokenize_section_list(coverage.group(1))
                )
        scope_map = {
            number: list(dict.fromkeys(global_sections + section_ids))
            for number, section_ids in covered.items()
        }
        logger.info(
            "Stage 6.5: computed a scope map for %d milestone(s) over %d global "
            "section(s).",
            len(scope_map),
            len(global_sections),
        )

        uncovered = [
            entry[0]
            for entry in plan_entries or []
            if isinstance(entry, Sequence)
            and entry
            and isinstance(entry[0], int)
            and entry[0] not in scope_map
        ]
        if uncovered:
            logger.debug(
                "Stage 6.5: plan entries %s carry no coverage map and are generated "
                "from plan context alone.",
                uncovered,
            )
        return scope_map

    def _slice_to_excerpts(
        self, scope_map: Dict[int, List[str]], contract_text: str
    ) -> Dict[int, str]:
        """Return each ordinal's excerpt: its sections of the contract and no others.

        A listed section keeps its deeper headings. Each unlisted ancestor adds
        only its intro, up to the next numbered heading. A token that names no
        contract heading raises ``RuntimeError``.
        """
        # Masking keeps offsets, so spans found here cut the original text.
        headings = list(_CONTRACT_HEADING_RE.finditer(_mask_code(contract_text)))
        # Per section id, one (full span, intro span) pair for each of its headings.
        index: Dict[str, List[Tuple[Tuple[int, int], Tuple[int, int]]]] = {}
        for position, heading in enumerate(headings):
            later = headings[position + 1 :]
            level = len(heading.group(1))
            full_end = next(
                (m.start() for m in later if len(m.group(1)) <= level),
                len(contract_text),
            )
            intro_end = later[0].start() if later else len(contract_text)
            run = ((heading.start(), full_end), (heading.start(), intro_end))
            index.setdefault(heading.group(2), []).append(run)

        excerpts: Dict[int, str] = {}
        for ordinal, tokens in scope_map.items():
            spans: List[Tuple[int, int]] = []
            for token in tokens:
                section_id = _normalize_section_id(token)
                if section_id not in index:
                    raise RuntimeError(
                        f"Stage 6.5: scope-map token {token!r} of milestone {ordinal} "
                        "resolves to no contract heading."
                    )
                spans.extend(full for full, _ in index[section_id])
                parts = section_id.split(".")
                for depth in range(1, len(parts)):
                    ancestor = ".".join(parts[:depth])
                    spans.extend(intro for _, intro in index.get(ancestor, []))
            merged: List[Tuple[int, int]] = []
            for start, end in sorted(spans):
                if merged and start <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], end))
                else:
                    merged.append((start, end))
            excerpts[ordinal] = "\n\n".join(
                contract_text[start:end].strip("\n") for start, end in merged
            )
        logger.info(
            "Stage 6.5: sliced %d scoped contract excerpt(s) from a %d-heading "
            "contract.",
            len(excerpts),
            len(headings),
        )
        return excerpts

    def _finalize_plan(
        self,
        plan_entries: List[Tuple[int, str, str]],
        plan_text: str,
        project_context: str | Path,
        directive_path: str | Path,
    ) -> int:
        """Renumber ``plan_entries`` in place, write the plan file, return the start.

        Numbering continues after the highest ``MILESTONE_{N}.md`` in
        ``<project_context>/.ai/milestones/``. The plan file keeps ``plan_text``
        as given. An empty plan raises ``RuntimeError`` and writes nothing.
        """
        if not plan_entries:
            raise RuntimeError(
                "Milestone plan parsing produced zero entries. Plan text may not "
                f"match expected format. Raw plan text: {plan_text[:500]}"
            )
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        milestones_dir.mkdir(parents=True, exist_ok=True)
        # By name alone: a directory or a dangling symlink also takes its number.
        existing_nums = [
            int(match.group(1))
            for path in milestones_dir.glob("MILESTONE_*.md")
            if (match := _MILESTONE_FILE_RE.fullmatch(path.name))
        ]
        starting_number = max(existing_nums, default=0) + 1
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

    def _raise_if_milestone_incomplete(self, milestone_num: int, content: str) -> None:
        """Raise ``RuntimeError`` naming every structural problem of ``content``."""
        problems: List[str] = []
        # Loose on heading form, exact on case.
        if "Acceptance Criteria" not in content:
            problems.append("no 'Acceptance Criteria' section")
        if "Verification" not in content:
            problems.append("no 'Verification' section")
        lines = [line.rstrip() for line in content.splitlines() if line.strip()]
        last_line = lines[-1] if lines else ""
        if not last_line or not last_line.endswith(_COMPLETE_LINE_ENDINGS):
            problems.append(f"last line ends mid-line: {last_line[-60:]!r}")
        # A container's repr can pass all three checks above.
        if len(lines) == 1:
            problems.append("entire body is a single line (a container repr?)")
        if problems:
            raise RuntimeError(
                f"Milestone {milestone_num} generation is structurally incomplete "
                f"({'; '.join(problems)}). Remedy: {_MILESTONE_TRUNCATION_REMEDY}."
            )

    def _raise_if_output_budget_exhausted(
        self, milestone_num: int, result: llm_factory.LLMResult
    ) -> None:
        """Raise ``_NoRetryError`` if the response stopped at the output ceiling."""
        if result.finish_reason is None:
            return
        finish_reason = result.finish_reason.upper()
        if finish_reason not in ("MAX_TOKENS", "LENGTH"):
            return
        out = result.output_tokens
        reasoning = result.reasoning_tokens
        raise _NoRetryError(
            f"Milestone {milestone_num} generation exhausted the output budget "
            f"(finish_reason={finish_reason}): {out} output tokens = {reasoning} "
            f"reasoning + {out - reasoning} content, against "
            f"max_output_tokens={_MAX_OUTPUT_TOKENS}"
        )

    async def _generate_with_retry(
        self, prompt: Tuple[str, str], milestone_num: int
    ) -> str:
        """Return one milestone's validated text for ``(system, human_content)``.

        An incomplete response, a provider ``RuntimeError`` or ``ValueError``
        and a transport failure are retried. Hitting the output ceiling raises
        ``_NoRetryError`` at once, and any other exception propagates. When
        every attempt fails, ``RuntimeError`` names the last error.
        """
        last_error: Exception | None = None
        for attempt in range(1, _MILESTONE_GEN_ATTEMPTS + 1):
            try:
                result = await self._llm.generate(*prompt)
                content = strip_markdown_fences(result.text)
                # Before the structural check, so that the real cause is named.
                self._raise_if_output_budget_exhausted(milestone_num, result)
                self._raise_if_milestone_incomplete(milestone_num, content)
                return content
            except _NoRetryError:
                raise
            except (RuntimeError, ValueError, *_TRANSPORT_ERRORS) as exc:
                last_error = exc
                logger.warning(
                    "Milestone %d generation attempt %d of %d failed: %s",
                    milestone_num,
                    attempt,
                    _MILESTONE_GEN_ATTEMPTS,
                    exc,
                )
        raise RuntimeError(
            f"Milestone {milestone_num} generation failed on all "
            f"{_MILESTONE_GEN_ATTEMPTS} attempts. Last error: {last_error}"
        )

    def _run_milestone_paths(
        self,
        plan_entries: list,
        starting_number: int,
        project_context: str,
    ) -> List[Path]:
        """Return the paths of this run's milestone window, existing or not."""
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        return [
            milestones_dir / f"MILESTONE_{starting_number + i}.md"
            for i in range(len(plan_entries))
        ]

    def _warn_strip_casualties(self, plan_text: str, contract_text: str) -> None:
        """Warn of each literal or code span that the produces strip would alter."""
        seen_literals: set = set()
        seen_lines: set = set()
        for text in (plan_text, contract_text):
            for literal in _strip_casualties(text):
                if literal not in seen_literals:
                    seen_literals.add(literal)
                    logger.warning(
                        "The @produces strip alters a regex literal before the "
                        "planner sees it (write it as two adjacent literals): %s",
                        literal,
                    )
            for line in _span_casualties(text):
                if line not in seen_lines:
                    seen_lines.add(line)
                    logger.warning(
                        "The @produces strip alters a code span before the planner "
                        "sees it (keep the tag outside the span, or split the marker "
                        "into two adjacent literals): %s",
                        line,
                    )

    def _warn_absence_prescriptions(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> None:
        """Warn of each line that prescribes a test a later milestone would break."""
        paths = self._run_milestone_paths(
            plan_entries, starting_number, project_context
        )
        for i, path in enumerate(paths):
            # Unlike Path.exists, this never raises.
            if not os.path.exists(path):
                continue
            text = _read_for_sweep(path)
            if text is None:
                continue
            number = starting_number + i
            for line in _scan_placeholder_pins(text):
                logger.warning(
                    "Milestone %d pins a placeholder body to NotImplementedError "
                    "(the milestone that fills it in will break the test): %s",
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
                    "Milestone %d verifies a scoped absence (test it behaviourally; "
                    "a source grep breaks when a later milestone uses the name for "
                    "another purpose): %s",
                    number,
                    line,
                )

    def _warn_negated_phrases(
        self,
        plan_entries: list,
        starting_number: int,
        project_context: str,
        excerpts: Dict[int, str],
    ) -> Dict[int, List[int]]:
        """Warn of dropped negations; return each flagged position's line numbers."""
        flagged: Dict[int, List[int]] = {}
        paths = self._run_milestone_paths(
            plan_entries, starting_number, project_context
        )
        for i, path in enumerate(paths):
            if not os.path.exists(path):
                continue
            text = _read_whole_for_sweep(path)
            if text is None:
                continue
            for line, phrase in _unnegated_phrases(text, excerpts.get(i, "")):
                logger.warning(
                    "Milestone %d states un-negated a phrase its directive text "
                    "states only after NOT, NEVER or (not (check the line keeps the "
                    "directive's polarity): line %d: %s",
                    starting_number + i,
                    line,
                    phrase,
                )
                flagged.setdefault(i, []).append(line)
        return flagged

    def _warn_contradicted_signatures(
        self,
        plan_entries: list,
        starting_number: int,
        project_context: str,
        contract_text: str,
    ) -> Dict[int, List[int]]:
        """Warn of unstated return types; return each flagged position's lines."""
        flagged: Dict[int, List[int]] = {}
        paths = self._run_milestone_paths(
            plan_entries, starting_number, project_context
        )
        for i, path in enumerate(paths):
            if not os.path.exists(path):
                continue
            text = _read_whole_for_sweep(path)
            if text is None:
                continue
            hits = _contradicted_signatures(text, contract_text)
            for line, name, annotation, stated in hits:
                logger.warning(
                    "Milestone %d gives %s a return type the directive text never "
                    "states for it (it states %s): line %d: -> %s",
                    starting_number + i,
                    name,
                    " or ".join(stated),
                    line,
                    annotation,
                )
                flagged.setdefault(i, []).append(line)
        return flagged

    def _append_carries(
        self,
        carried: Dict[int, str],
        plan_entries: list,
        starting_number: int,
        project_context: str,
    ) -> int:
        """Append each position's directive text to its file; return the count.

        A carried heading that the planner wrote is cut first, with all that
        follows it. Any failure removes the whole window and re-raises.
        """
        paths = self._run_milestone_paths(
            plan_entries, starting_number, project_context
        )
        appended = 0
        try:
            for i, path in enumerate(paths):
                if not path.exists():
                    continue
                content = path.read_text(encoding="utf-8").rstrip("\n")
                # A heading quoted in code is masked, so it does not match.
                masked = _mask_code(content).split("\n")
                cut = _CARRY_HEADING in masked
                if cut:
                    index = masked.index(_CARRY_HEADING)
                    lines = content.split("\n")
                    logger.warning(
                        "Milestone %d: the planner's output holds the heading '%s' "
                        "at line %d; the %d line(s) from there on were dropped (only "
                        "the engine writes that heading).",
                        starting_number + i,
                        _CARRY_HEADING,
                        index + 1,
                        len(lines) - index,
                    )
                    content = "\n".join(lines[:index]).rstrip("\n")
                if carried.get(i):
                    path.write_text(
                        f"{content}\n\n{_CARRY_HEADING}\n\n{_CARRY_PREAMBLE}\n\n"
                        f"{carried[i]}\n",
                        encoding="utf-8",
                    )
                    appended += 1
                elif cut:
                    path.write_text(f"{content}\n", encoding="utf-8")
        except BaseException:
            for path in paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        if appended:
            logger.info(
                "Appended the directive's own text to %d milestone file(s) under '%s'.",
                appended,
                _CARRY_HEADING,
            )
        return appended

    async def _generate_milestone(
        self,
        milestone_num: int,
        title: str,
        description: str,
        plan_text: str,
        contract_excerpt: str = "",
    ) -> Tuple[int, str]:
        """Return ``(milestone_num, content)`` for one milestone."""
        prompt = self._render_milestone_prompt(
            milestone_num,
            title,
            description,
            plan_text,
            contract_excerpt=contract_excerpt,
        )
        content = await self._generate_with_retry(prompt, milestone_num)
        return (milestone_num, content)

    def _archive_lse_inputs(
        self,
        plan_entries: List[Tuple[int, str, str]],
        plan_text: str,
        excerpts: Dict[int, str],
        starting_number: int,
        project_context: str,
    ) -> None:
        """Write what the model is about to receive under ``.ai/synthesis/``.

        ``INDEX.md`` accumulates across runs; a replanned number replaces its row.
        """
        archive_dir = Path(project_context) / ".ai" / "synthesis"
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "SYSTEM.md").write_text(self._persona, encoding="utf-8")

        index_path = archive_dir / "INDEX.md"
        rows: Dict[int, str] = {}
        if index_path.exists():
            for line in index_path.read_text(encoding="utf-8").splitlines():
                row = _INDEX_ROW_RE.match(line)
                if row:
                    rows[int(row.group(1))] = line

        for index, (_, title, description) in enumerate(plan_entries):
            number = starting_number + index
            excerpt = excerpts.get(index, "")
            _, human = self._render_milestone_prompt(
                number, title, description, plan_text, contract_excerpt=excerpt
            )
            prompt_path = archive_dir / f"MILESTONE_{number}.prompt.md"
            prompt_path.write_text(human, encoding="utf-8")
            section_ids = _MANIFEST_HEADING_RE.findall(_mask_code(excerpt))
            sections = ", ".join(dict.fromkeys(section_ids)) or "\N{EM DASH}"
            rows[number] = (
                f"| {number} | {title} | {self._model} "
                f"| {len(human.encode('utf-8')):,} "
                f"| {len(excerpt.encode('utf-8')):,} | {sections} |"
            )

        table = [_INDEX_HEADER, _INDEX_SEPARATOR, *(rows[n] for n in sorted(rows))]
        index_path.write_text("\n".join(table) + "\n", encoding="utf-8")
        logger.info(
            "LSE synthesis inputs archived: %d prompts \N{RIGHTWARDS ARROW} %s",
            len(plan_entries),
            archive_dir,
        )

    async def _run_phase2_generation(
        self,
        plan_entries: List[Tuple[int, str, str]],
        plan_text: str,
        excerpts: Dict[int, str],
        starting_number: int,
        project_context: str,
    ) -> List[Tuple[int, str]]:
        """Generate every milestone in parallel and write them, all or none."""
        self._archive_lse_inputs(
            plan_entries, plan_text, excerpts, starting_number, project_context
        )
        tasks = [
            self._generate_milestone(
                starting_number + index,
                title,
                description,
                plan_text,
                contract_excerpt=excerpts.get(index, ""),
            )
            for index, (_, title, description) in enumerate(plan_entries)
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        try:
            missing_list: List[int] = []
            errors: List[str] = []
            for index, result in enumerate(results):
                # A cancelled task is a BaseException, not an Exception.
                if isinstance(result, tuple) and len(result) == 2:
                    continue
                missing_list.append(starting_number + index)
                if isinstance(result, BaseException):
                    errors.append(f"{type(result).__name__}: {result}")
                else:
                    errors.append(f"invalid result shape: {result!r}")
            if errors:
                succeeded = len(plan_entries) - len(errors)
                raise RuntimeError(
                    f"Incomplete milestone generation: {succeeded}/"
                    f"{len(plan_entries)} succeeded. Missing milestones: "
                    f"{missing_list}. Errors: {errors}"
                )
            for index, (_, content) in enumerate(results):
                self._write_milestone(starting_number + index, content, project_context)
        except BaseException:
            _remove_files(
                self._run_milestone_paths(
                    plan_entries, starting_number, project_context
                )
            )
            raise
        return results

    def _write_milestone(self, num: int, content: str, project_context: str) -> Path:
        """Write ``MILESTONE_{num}.md`` with its heading stamped; return the path."""
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        milestones_dir.mkdir(parents=True, exist_ok=True)
        path = milestones_dir / f"MILESTONE_{num}.md"
        stamped, count = _GENERATED_HEADING_RE.subn(
            f"### Milestone {num}:", content, count=1
        )
        if count == 0:
            logger.warning(
                "No '### Milestone' heading found to normalize in milestone %d", num
            )
        else:
            stamped = _strip_local_label(stamped)
        path.write_text(stamped, encoding="utf-8")
        return path

    def _check_phase2_results(
        self,
        results: List[Tuple[int, str]],
        plan_entries: List[Tuple[int, str, str]],
        starting_number: int,
        project_context: str,
    ) -> None:
        """Raise, and remove the window, if a planned file is not on disk.

        ``results`` was already validated by the gather and is not read.
        """
        expected_numbers = {starting_number + i for i in range(len(plan_entries))}
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        realized_numbers = {
            int(match.group(1))
            for path in milestones_dir.glob("MILESTONE_*.md")
            if (match := _MILESTONE_FILE_RE.fullmatch(path.name))
        } & expected_numbers
        missing = expected_numbers - realized_numbers
        if missing:
            _remove_files(
                self._run_milestone_paths(
                    plan_entries, starting_number, project_context
                )
            )
            raise RuntimeError(f"Missing expected milestone files: {missing}")

    async def execute(self, state: GraphState) -> Dict[str, Any]:
        """Plan the directive's milestones and write them; return their paths.

        ``state`` needs ``directive``, ``project_context`` and
        ``metadata["directive_path"]``, and is not changed. The run's warnings
        are also recorded in ``.ai/synthesis/WARNINGS.md``.
        """
        for key in ("directive", "project_context"):
            if not state.get(key):
                raise ValueError(
                    f"LSEAgent.execute requires state['{key}'] to be non-empty."
                )
        directive_path = self._directive_path(state)
        project_context = state["project_context"]

        record = _WarningsRecord(project_context, directive_path.name)
        logger.addFilter(record)
        try:
            contract_text, golden_text, plan_text = (
                await self._derive_stage65_sidecars(state)
            )
            plan_entries = _parse_plan(plan_text)
            _assert_unique_ordinals(plan_entries)
            scope_map = self._compute_scope_map(
                plan_entries, contract_text, golden_text
            )
            excerpts = self._slice_to_excerpts(scope_map, contract_text)
            # From golden ordinal to plan position, while both are still known.
            excerpts = {
                index: excerpts.get(entry[0], "")
                for index, entry in enumerate(plan_entries)
            }
            _warn_dark_sections(scope_map, contract_text, golden_text)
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
            self._check_phase2_results(
                results, plan_entries, starting_number, project_context
            )
            self._append_carries(
                carried, plan_entries, starting_number, project_context
            )
            self._warn_absence_prescriptions(
                plan_entries, starting_number, project_context
            )
            self._warn_negated_phrases(
                plan_entries, starting_number, project_context, excerpts
            )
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
                str(path.resolve())
                for path in self._run_milestone_paths(
                    plan_entries, starting_number, project_context
                )
            ],
        }
