"""Lead Systems Engineer agent: LLM configuration, persona loading and plan methods."""
import asyncio
import logging
import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Tuple

import httpx

from app.core.config_loader import get_default_gemini_model
from app.core.state import GraphState
from app.core.utils import resolve_blueprints_dir, strip_markdown_fences

if TYPE_CHECKING:
    from app.core.llm_factory import LLMResult

logger = logging.getLogger(__name__)


class _NoRetryError(RuntimeError):
    """Raised on output-budget exhaustion; the retry loop never retries it."""


_MILESTONE_GEN_ATTEMPTS = 3
_COMPLETE_LINE_ENDINGS = (".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|")
_MILESTONE_TRUNCATION_REMEDY = (
    "re-roll; if it truncates again the section is over-capacity and must be split"
)
_TRANSPORT_ERRORS = (httpx.TransportError, ConnectionError, TimeoutError)

_PROVIDER = "google"
_MAX_OUTPUT_TOKENS = 65536
_LSE_PERSONA_FILENAME = "LEAD_SYSTEMS_ENGINEER.md"
_PLANNING_FORMAT_OVERRIDE = (
    "For this planning step ONLY, output a brief numbered list. "
    "Do NOT generate full milestone specifications."
)

_SD_CLASS_RE = re.compile(r"^SD_\d+")

_PLAN_ORDINAL_RE = re.compile(r"^(\d+)\.\s+(.*)$")
_BOLD_RE = re.compile(r'\*\*(.+?)\*\*')
_TITLE_SCOPE_SEPARATOR_RE = re.compile(r"(?:[—–]|:\s)")

_PRECEDENCE_RULE = (
    "Precedence Rule: When Plan Context and Contract disagree on a prescription, "
    "follow the Contract."
)

# Each tag pattern is written as two adjacent string literals on purpose, so the
# directive-level tag strip cannot alter the pattern definition itself.
_PRODUCES_TAG_RE = re.compile(r"`?@" r"produces:\s*[^\s`]+`?[ \t]?")
_PARENTHESIZED_TAGS_RE = re.compile(
    r"[ \t]*\((?:[ \t]*`?@" r"produces:\s*[^\s`]+`?,?)+[ \t]*\)"
)
_WRAPPED_PRODUCES_TAG_RE = re.compile(
    r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?"
)
_EMPTY_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)?\s*$")
_FENCE_RE = re.compile(r"^\s*`{3,}")
_INLINE_CODE_RE = re.compile(r"(`+)([^`]*)\1")
_RANGE_DASH_RE = re.compile(r"[-–—]")
_SECTION_SEPARATOR_RE = re.compile(r"[+,]")
_SECTION_TOKEN_RE = re.compile(r"§?\d+(?:\.\d+)*")
_SECTION_ID_RE = re.compile(r"\d+(?:\.\d+)*")
_GLOBAL_SECTIONS_RE = re.compile(r"^\*\*Global sections:\*\*[ \t]*(\S.*)$", re.MULTILINE)
_GOLDEN_BULLET_RE = re.compile(r"^(\d+)\.\s")
_MILESTONE_FILE_RE = re.compile(r"^MILESTONE_(\d+)\.md$")
_COVERAGE_MAP_RE = re.compile(r"\(Covers Contract\s+([^)]+)\)")
_CONTRACT_HEADING_RE = re.compile(r"^(#{2,4})\s+(\d+(?:\.\d+)*)", re.MULTILINE)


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


def _normalize_section_id(token: str) -> str:
    """Strip surrounding whitespace and any leading section sign from a section token."""
    return re.sub(r"^§\s*", "", token.strip())


def _blank(text: str) -> str:
    """Replace every character of a single line with a space."""
    return " " * len(text)


def _mask_code(text: str) -> str:
    """Return a length- and offset-preserving copy of text with code blanked.

    Fenced blocks (fence lines included) and inline code spans become spaces; newlines stay.
    """
    masked: List[str] = []
    in_fence = False
    for line in text.split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            masked.append(_blank(line))
        elif in_fence:
            masked.append(_blank(line))
        else:
            masked.append(_INLINE_CODE_RE.sub(lambda m: _blank(m.group(0)), line))
    return "\n".join(masked)


def _expand_range(start: str, end: str) -> List[str] | None:
    """Expand a candidate range of normalised ids, or None when it is malformed."""
    if not (_SECTION_ID_RE.fullmatch(start) and _SECTION_ID_RE.fullmatch(end)):
        return None
    start_parts = start.split(".")
    end_parts = end.split(".")
    head = start_parts[:-1]
    if len(end_parts) > 1 and end_parts[:-1] != head:
        return None
    low, high = int(start_parts[-1]), int(end_parts[-1])
    if high < low:
        return None
    return [".".join(head + [str(n)]) for n in range(low, high + 1)]


def _tokenize_section_list(payload: str) -> List[str]:
    """Split a section-list payload into normalised section ids, expanding ranges."""
    sections: List[str] = []
    for chunk in _SECTION_SEPARATOR_RE.split(payload):
        chunk = chunk.strip()
        if not chunk:
            continue
        if _RANGE_DASH_RE.search(chunk):
            parts = [p for p in _RANGE_DASH_RE.split(chunk) if p.strip()]
            normalized = [_normalize_section_id(p) for p in parts]
            if len(parts) == 2:
                expanded = _expand_range(normalized[0], normalized[1])
                if expanded is not None:
                    sections.extend(expanded)
                    continue
            sections.extend(normalized)
        else:
            sections.extend(_normalize_section_id(t) for t in _SECTION_TOKEN_RE.findall(chunk))
    return sections


def _strip_produces_tags(text: str) -> str:
    """Remove produces-tag identifiers from text, touching only lines that held a tag."""
    if "@" "produces" not in text:
        return text
    text = _WRAPPED_PRODUCES_TAG_RE.sub("\n", text)
    kept: List[str] = []
    for line in text.split("\n"):
        if "@" "produces" in line:
            line = _PARENTHESIZED_TAGS_RE.sub("", line)
            line = _PRODUCES_TAG_RE.sub("", line)
            line = line.rstrip()
            if _EMPTY_LIST_ITEM_RE.match(line):
                continue
        kept.append(line)
    return "\n".join(kept)


def _load_lse_persona() -> str:
    """Read the Lead Systems Engineer persona; a missing file is a broken install."""
    persona_path = resolve_blueprints_dir() / "personas" / _LSE_PERSONA_FILENAME
    if not persona_path.is_file():
        raise RuntimeError(
            f"LSE persona file not found: {persona_path} — the persona is a protected "
            "runtime asset; restore it or check DELTA_BLUEPRINTS_DIR."
        )
    return persona_path.read_text(encoding="utf-8")


def _extract_golden_path(directive_text: str) -> str | None:
    """Return the Golden Path body inside the Distilled Wisdom section, or None."""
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
    next_heading = re.search(r"\n#{1,3} ", body)
    if next_heading is not None:
        body = body[:next_heading.start()]
    return body.strip() or None


def _parse_plan(plan_text: str) -> List[Tuple[int, str, str]]:
    """Parse a numbered milestone plan into (ordinal, title, scope) tuples."""
    entries: List[Tuple[int, str, str]] = []
    for line in plan_text.splitlines():
        if line[:1] in (" ", "\t"):
            continue
        line = re.sub(r"^[-*]\s+", "", line)
        match = _PLAN_ORDINAL_RE.match(line)
        if match is None:
            continue
        ordinal = int(match.group(1))
        rest = _BOLD_RE.sub(r'\1', match.group(2))
        parts = _TITLE_SCOPE_SEPARATOR_RE.split(rest, maxsplit=1)
        if len(parts) == 2:
            entries.append((ordinal, parts[0].strip(), parts[1].strip()))
        else:
            entries.append((ordinal, rest.strip(), ""))
    return entries



# ---------------------------------------------------------------------------
# Run-level warning sweeps and the carried directive text (Milestone 17)
# ---------------------------------------------------------------------------

# (amendment #250 — cde-42-8 AR Mode-1 F-1; owner and literals by amendment #252 —
# cde-42-9 AR Mode-1 F-1/F-2)
_REGEX_LITERAL_RE = re.compile(r"""re\.compile\(\s*r?(?:"[^"\n]*"|'[^'\n]*')""")
# (amendment #466)
_CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")

# (amendment #246 — the no-stub detector; literals quoted and calibrated by amendment #250 —
# cde-42-8 AR Mode-1 F-2/F-3/F-4, Mode-2 B-1; amendments #256, #258)
_ABSENCE_AC_RE = re.compile(r"(?i)(?:\bcontains?\s+no\b[^\n]{0,40}\b(?:stubs?|declarations?)\b|\bdoes\s+not\s+(?:declare|define)\b[^\n]{0,20}`|\bno\b[^\n]{0,40}\b(?:method|stub)\b[^\n]{0,30}\b(?:is|are)\s+declared\b|\bdoes\s+not\s+contain\b[^\n]{0,40}\bstubs?\b)")
_NO_STUB_CLAUSE_RE = re.compile(r"(?i)\b(?:do\s+not|must\s+not)\b[^\n]{0,40}?\b(?:declare|stub)\b[^\n]{0,80}?`(?:_[A-Za-z]\w*|execute)(?:\(\))?`")
_ABSENCE_GUARD_RE = re.compile(r"(?i)inspection-only|no test asserts absence|do not assert (?:the )?absence|verified by (?:code |review )?inspection|\bdo\s+not\b[^\n]{0,40}\bassert\w*\b[^\n]{0,100}\bare\s+absent\b")
_PLACEHOLDER_PIN_RE = re.compile(r"(?i)\b(?:asserts?|pytest\.raises)\b[^\n]{0,120}\bNotImplementedError\b")
_PLACEHOLDER_SCAN_GUARD_RE = re.compile(r"(?i)\bno\b[^\n]{0,80}\bplaceholder\b|no_placeholder")
_SCOPED_ABSENCE_RE = re.compile(r"(?i)\bverify\s+no\b[^\n]{0,160}\bfor\s+\w")
_BEHAVIOURAL_GUARD_RE = re.compile(r"(?i)\bbehaviou?ral(?:ly)?\b|\bdecoy\b")

# (amendment #464; amendments #431, #512, #542, #555, #558, #559, #570, #584, #585)
_CARRY_HEADING = "## Carried from the directive"
_CARRY_PREAMBLE = "The text below is the directive's own, copied verbatim. Where it and the specification above differ, the text below governs. Each numbered case below is a test of every clause it states; a line above that names a case by number points to it and does not restate it."
_CARRY_LINE_RE = re.compile(r"^[ \t]*\*Carry:\*[ \t]*(.+?)[ \t]*$")
_CARRY_REF_RE = re.compile(r"^§(\d+(?:\.\d+)*)(?:\s+\[([^\]]+)\])?\s+(\S.*)$")
_CARRY_ITEM_RE = re.compile(r"^(\()?(\d+)(?(1)\))$")
_ITEM_MARKER_RE = re.compile(r"^([ \t]*)(?:(\d+)\.|\((\d+)\))[ \t]")
_GROUP_LEAD_RE = re.compile(r"^[-*][ \t]+\*\*(.+?)\*\*")
_LIST_BREAK_RE = re.compile(r"^[ \t]*(?:#|[-*+][ \t]|\d+\.[ \t]|\(\d+\)[ \t])")
_HISTORY_LABEL_RE = re.compile(r"[ \t]*\((?i:amendments?) #[^()\n]*\)")
_CARRIED_FROM_PREFIX = "*From the contract: "

# (amendments #530, #547, #552, #557, #569, #593, #603)
_CARRY_CLAIM_RE = re.compile(r"(?i)\bcarried section\b|\bcarried\s+§|\bas carried\b|\bcarried from the directive\b|\bcarried\s+log[- ]line\s+register\b")
_CITED_SECTION_RE = re.compile(r"§(\d+(?:\.\d+)*)(?:\s*\[([^\]\n]+)\])?")
_COVERS_HEADER_RE = re.compile(r"\(Covers Contract[^)\n]*\)")
_CONTRACT_CITE_RE = re.compile(r"(?i)\b(?:(?:prescribed|specified|cited|defined|given|listed|stated|pinned|quoted|written)\s+in|from|per|the\s+(?:exact\s+)?(?:literal|text|values?|list|register|string)\s+in)\s+(?:[^\n.;:§]{1,60}?\s(?:and|or)\s+|(?:[\w'-]+\s+){1,4}?)?Contract\s+§(\d+(?:\.\d+)*)")
_CARRY_VALUE_REF_RE = re.compile(r"(?i)\b(?:literal|regex(?:es)?|pattern|warning|log[- ]line|message|string)s?(?:\s+lines?)?\s+(?:(?:prescribed|specified|stated|given|listed|quoted|written|defined)\s+)?(?:in|from)\s+the\s+(?:(?:log[- ]line\s+register\s+in\s+the\s+)?carried section|carried\s+log[- ]line\s+register)\b")
_EXACT_VALUE_RE = re.compile(r"(?i)\bwith\s+(?:the\s+)?exact\s+(?:wording|messages?|text|strings?)\b")
_VALUE_FOLLOWS_RE = re.compile(r"\s*[:(]?\s*(?:\w+:\s*)?`")
_VALUE_LEAD_RE = re.compile(r"(?:[ \t]+[\w-]+){0,2}")
_SENTENCE_BREAK_RE = re.compile(r"[.;](?=\s)")
_LIST_ITEM_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+\.|\(\d+\))[ \t]")
_HANDOFF_ITEM_RE = re.compile(r"(?i)\b(?:REQUIRED|cases?|items?)\s+\(?(\d+)\)?")
_HANDOFF_REF_ITEM_RE = re.compile(r"(?i)[ \t]*(?:\[[^\]\n]+\][ \t]*)?(?:(?:tests?|items?|cases?)[ \t]+)?\(?(\d+)\)?")
_HANDOFF_LIST_RE = re.compile(r"(?i)\b(?:tests?|propert(?:y|ies)|behaviou?rs?|REQUIRED|cases?|criteri(?:on|a))\b")
_HANDOFF_LIST_WINDOW = 40
_HANDOFF_VALUE_RE = re.compile(r"(?i)\b(?:exact(?:ly)?|byte[- ]for[- ]byte|verbatim|literal|template|format\w*|message|wording|string|text|signature|DDL|commands?|actions?)\b")

# (amendment #586; amendment #593)
_NEGATION_MARK_RE = re.compile(r"(?:\bNOT\b|\bNEVER\b|\(not\b)[ \t]+")
_PHRASE_END_RE = re.compile(r"[.,;:()\[\]—–!?]|\s-\s|$")
_NEGATED_BEFORE_RE = re.compile(r"(?i)(?:\bnot\b|\bnever\b|\bno\b|n't\b|\bwithout\b|\brather than\b|\binstead of\b|\bnor\b)[^.;:!?]*$")
_NEGATED_PHRASE_WORDS = 3

# (amendment #587; amendments #599, #573)
_SIGNATURE_NAME_RE = re.compile(r"(?<![\w.])(?:def\s+)?([A-Za-z_]\w*)\(")
_ARROW_RE = re.compile(r"\s*->\s*")
_UNION_BAR_RE = re.compile(r"\s*\|\s*(?=[A-Za-z_])")
_SIGNATURE_SPAN = 600
_TYPING_ALIASES = {"Dict": "dict", "List": "list", "Tuple": "tuple", "Set": "set", "FrozenSet": "frozenset", "Type": "type"}
_BUILTIN_TYPES = frozenset({"dict", "list", "tuple", "set", "frozenset", "str", "int", "float", "bool", "bytes", "None", "object", "type", "complex", "bytearray"})
_TYPE_NAME_RE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")


def _read_whole_for_sweep(path: Path) -> str | None:
    """Read a milestone file whole for a sweep; None when missing or unreadable."""
    if not path.exists():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        logger.warning("Could not read %s for the warning sweep: %s", path, exc)
        return None


def _read_for_sweep(path: Path) -> str | None:
    """Read a milestone file for a sweep, keeping only the part the planner wrote."""
    text = _read_whole_for_sweep(path)
    if text is None:
        return None
    return _synthesized_part(text)


def _synthesized_part(text: str) -> str:
    """Return the planner's own text: everything before the carried-directive heading."""
    return text.split(f"\n{_CARRY_HEADING}\n", 1)[0]


def _carried_part(text: str) -> str | None:
    """Return the text after the carried-directive heading, or None without one."""
    parts = text.split(f"\n{_CARRY_HEADING}\n", 1)
    return parts[1] if len(parts) == 2 else None


def _strip_casualties(text: str) -> List[str]:
    """Return each regex literal the produces-tag strip would alter."""
    if "@" "produces" not in text:
        return []
    stripped = _strip_produces_tags(text)
    return [m.group(0) for m in _REGEX_LITERAL_RE.finditer(text) if m.group(0) not in stripped]


def _span_casualties(text: str) -> List[str]:
    """Return each marker line holding a code span the produces-tag strip would alter."""
    if "@" "produces" not in text:
        return []
    casualties: List[str] = []
    for line in text.split("\n"):
        if "@" "produces" not in line:
            continue
        for match in _CODE_SPAN_RE.finditer(line):
            if _PRODUCES_TAG_RE.fullmatch(match.group(0)):
                continue
            if _PRODUCES_TAG_RE.search(match.group(2)):
                casualties.append(line.strip())
                break
    return casualties


def _scan_absence_prescriptions(text: str) -> List[str]:
    """Return every unguarded absence line, then the first no-stub clause when unguarded."""
    lines = text.split("\n")
    hits = [
        line for line in lines
        if _ABSENCE_AC_RE.search(line) and not _ABSENCE_GUARD_RE.search(line)
    ]
    if _ABSENCE_GUARD_RE.search(text) is None:
        for line in lines:
            if _NO_STUB_CLAUSE_RE.search(line):
                hits.append(line)
                break
    return hits


def _scan_placeholder_pins(text: str) -> List[str]:
    """Return every line pinning a placeholder body to NotImplementedError."""
    return [
        line for line in text.split("\n")
        if _PLACEHOLDER_PIN_RE.search(line) and not _PLACEHOLDER_SCAN_GUARD_RE.search(line)
    ]


def _scan_scoped_absences(text: str) -> List[str]:
    """Return every line verifying a scoped absence without a behavioural test."""
    return [
        line for line in text.split("\n")
        if _SCOPED_ABSENCE_RE.search(line) and not _BEHAVIOURAL_GUARD_RE.search(line)
    ]


def _golden_bullets(golden_text: str) -> Dict[int, str]:
    """Map each unindented golden bullet ordinal to the text it runs over."""
    bullets: Dict[int, str] = {}
    active: int | None = None
    lines: List[str] = []

    def flush() -> None:
        if active is None:
            return
        while lines and not lines[-1].strip():
            lines.pop()
        bullets[active] = "\n".join(lines)

    for line in golden_text.split("\n"):
        opening = _GOLDEN_BULLET_RE.match(line)
        if opening is not None:
            flush()
            active = int(opening.group(1))
            lines = [line]
        elif line.startswith("#") or line.startswith("**["):
            flush()
            active = None
            lines = []
        elif active is not None:
            lines.append(line)
    flush()
    return bullets


def _contract_section(contract_text: str, section: str) -> str | None:
    """Return a numbered section's body, or None when the contract has no such heading."""
    headings = list(_CONTRACT_HEADING_RE.finditer(_mask_code(contract_text)))
    for position, heading in enumerate(headings):
        if heading.group(2) != section:
            continue
        level = len(heading.group(1))
        eol = contract_text.find("\n", heading.end())
        start = len(contract_text) if eol == -1 else eol + 1
        end = len(contract_text)
        for later in headings[position + 1:]:
            if len(later.group(1)) <= level:
                end = later.start()
                break
        return contract_text[start:max(start, end)]
    return None


def _indent_of(line: str) -> int:
    """Return the width of a line's leading blanks."""
    return len(line) - len(line.lstrip(" \t"))


def _contract_group(section_text: str, label: str) -> List[str]:
    """Return the lines of the one bold-led group whose lead starts with label."""
    lines = section_text.split("\n")
    label_re = re.compile(rf"{re.escape(label)}(?![\w-])")
    leads = []
    for index, line in enumerate(lines):
        lead = _GROUP_LEAD_RE.match(line)
        if lead is not None and label_re.match(lead.group(1)):
            leads.append(index)
    if len(leads) != 1:
        raise ValueError(f"{len(leads)} groups led by [{label}], not one")
    group = [lines[leads[0]]]
    for line in lines[leads[0] + 1:]:
        if line.strip() == "" or line[0] in " \t":
            group.append(line)
        else:
            break
    return group


def _parse_carry_items(spec: str) -> Tuple[List[int], bool]:
    """Parse a carry item spec into (numbers in written order, parenthesized)."""
    numbers: List[int] = []
    style: bool | None = None

    def number_of(token: str) -> Tuple[int, bool] | None:
        match = _CARRY_ITEM_RE.match(token.strip())
        if match is None:
            return None
        return int(match.group(2)), match.group(1) is not None

    for raw in spec.split(","):
        part = raw.strip()
        ends = _RANGE_DASH_RE.split(part)
        if len(ends) > 2:
            raise ValueError(f"{part!r} is not an item number or range")
        parsed = [number_of(end) for end in ends]
        if any(item is None for item in parsed):
            raise ValueError(f"{part!r} is not an item number or range")
        for item in parsed:
            if style is None:
                style = item[1]  # type: ignore[index]
            elif style != item[1]:  # type: ignore[index]
                raise ValueError("it mixes (n) and n items")
        if len(parsed) == 2:
            low, high = parsed[0][0], parsed[1][0]  # type: ignore[index]
            if high < low:
                raise ValueError(f"{part!r} runs backwards")
            numbers.extend(range(low, high + 1))
        else:
            numbers.append(parsed[0][0])  # type: ignore[index]
    return numbers, bool(style)


def _carry_items(
    block: str | list, parenthesized: bool
) -> Tuple[List[str], Dict[int, str], set[int]]:
    """Split a block into (lead lines, items by number, lazy item numbers)."""
    lines = block.split("\n") if isinstance(block, str) else list(block)
    markers: List[Tuple[int, int, int]] = []
    for index, line in enumerate(lines):
        match = _ITEM_MARKER_RE.match(line)
        if match is None:
            continue
        number = match.group(3) if parenthesized else match.group(2)
        if number is not None:
            markers.append((index, len(match.group(1)), int(number)))
    if not markers:
        return lines, {}, set()
    depth = min(indent for _, indent, _ in markers)
    opens = [(index, number) for index, indent, number in markers if indent == depth]
    lead = lines[:opens[0][0]]
    items: Dict[int, str] = {}
    lazy: set[int] = set()
    for start, number in opens:
        end = start + 1
        while end < len(lines) and (not lines[end].strip() or _indent_of(lines[end]) > depth):
            end += 1
        if number in items:
            continue
        items[number] = "\n".join(lines[start:end]).rstrip()
        if (
            end < len(lines)
            and lines[end - 1].strip()
            and not _LIST_BREAK_RE.match(lines[end])
        ):
            lazy.add(number)
    return lead, items, lazy


def _resolve_carry_ref(
    ref: str, contract_text: str
) -> Tuple[str, List[Tuple[int, int, bool]]]:
    """Resolve one carry reference to (text, [(item number, line count, lazy), ...])."""
    match = _CARRY_REF_RE.match(ref)
    if match is None:
        raise ValueError("it is not of the form §<section> [<group>] <items>")
    section, group, spec = match.group(1), match.group(2), match.group(3)
    numbers, parenthesized = _parse_carry_items(spec)
    body = _contract_section(contract_text, section)
    if body is None:
        raise ValueError(f"the contract has no §{section}")
    block: str | list = body
    if group is not None:
        block = _contract_group(body, group)
    lead, items, lazy = _carry_items(block, parenthesized)
    wanted = list(dict.fromkeys(numbers))
    missing = [number for number in wanted if number not in items]
    if missing:
        raise ValueError(f"no item {', '.join(str(n) for n in missing)} there")
    parts = [f"{_CARRIED_FROM_PREFIX}{ref}*"]
    lead_text = "\n".join(lead).rstrip()
    if group is not None and lead_text.strip():
        parts.append(lead_text)
    parts.append("\n".join(items[number] for number in wanted))
    triples = [(number, items[number].count("\n") + 1, number in lazy) for number in wanted]
    return "\n\n".join(parts), triples


def _carry_resolutions(
    golden_text: str, contract_text: str
) -> Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]]:
    """Map each golden bullet ordinal to its resolved (ref, text, items) carry list."""
    resolutions: Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]] = {}
    for ordinal, bullet in _golden_bullets(golden_text).items():
        resolved: List[Tuple[str, str, List[Tuple[int, int, bool]]]] = []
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
                        f"Golden bullet {ordinal} carries an unresolvable reference {ref!r}: {exc}."
                    ) from exc
                resolved.append((ref, text, items))
        resolutions[ordinal] = resolved
    return resolutions


def _carry_appendices(golden_text: str, contract_text: str) -> Dict[int, str]:
    """Build the appendix text for each golden bullet ordinal."""
    bullets = _golden_bullets(golden_text)
    resolutions = _carry_resolutions(golden_text, contract_text)
    appendices: Dict[int, str] = {}
    for ordinal, bullet in bullets.items():
        parts = [bullet] + [text for _, text, _ in resolutions.get(ordinal, [])]
        appendix = _strip_produces_tags("\n\n".join(parts))
        appendices[ordinal] = _HISTORY_LABEL_RE.sub("", appendix)
    return appendices


def _open_fence_line(synthesized: str) -> int | None:
    """Return the 1-based line of the last fence line when the fences are unbalanced."""
    fences = [
        number
        for number, line in enumerate(synthesized.split("\n"), start=1)
        if _FENCE_RE.match(line)
    ]
    if len(fences) % 2 == 1:
        return fences[-1]
    return None


def _citation_group(group: str) -> str:
    """Normalise a group label: backticks removed, whitespace collapsed, case folded."""
    return " ".join(group.replace("`", "").split()).casefold()


def _introduces_value(lines: list, index: int, masked: str, end: int) -> bool:
    """True when the clause after end ends with a colon that introduces a block."""
    tail = masked[end:].rstrip()
    if not tail.endswith(":") or _SENTENCE_BREAK_RE.search(tail):
        return False
    line = lines[index]
    for following in lines[index + 1:]:
        if not following.strip():
            continue
        if _indent_of(following) > _indent_of(line):
            return True
        if _FENCE_RE.match(following):
            return True
        return bool(_LIST_ITEM_RE.match(following)) and not _LIST_ITEM_RE.match(line)
    return False


def _value_follows(
    lines: list, index: int, masked: str, end: int, lead_words: bool = False
) -> bool:
    """True when a value (a code span or an introduced block) follows a match."""
    raw = lines[index]
    if _VALUE_FOLLOWS_RE.match(raw, end):
        return True
    if lead_words:
        lead = _VALUE_LEAD_RE.match(raw, end)
        if lead is not None and _VALUE_FOLLOWS_RE.match(raw, lead.end()):
            return True
    return _introduces_value(lines, index, masked, end)


def _carried_holdings(
    carried: str,
) -> Tuple[List[Tuple[str, str | None, set[int]]], set[str]]:
    """Return the carried text's blocks (section, group, items) and its bare citations."""
    blocks: List[Tuple[str, str | None, set[int]]] = []
    kept: List[str] = []
    for line in carried.split("\n"):
        stripped = line.lstrip()
        if not stripped.startswith(_CARRIED_FROM_PREFIX):
            kept.append(line)
            continue
        ref = stripped[len(_CARRIED_FROM_PREFIX):].strip()
        if ref.endswith("*"):
            ref = ref[:-1]
        match = _CARRY_REF_RE.match(ref.strip())
        if match is None:
            continue
        try:
            numbers, _ = _parse_carry_items(match.group(3))
        except ValueError:
            numbers = []
        group = match.group(2)
        blocks.append(
            (match.group(1), _citation_group(group) if group is not None else None, set(numbers))
        )
    rest = _COVERS_HEADER_RE.sub(lambda m: " " * len(m.group(0)), "\n".join(kept))
    bare = {m.group(1) for m in _CITED_SECTION_RE.finditer(rest)}
    return blocks, bare


def _hand_off_flagged(
    lines: list,
    index: int,
    masked: str,
    cite: "re.Match[str]",
    blocks: List[Tuple[str, str | None, set[int]]],
) -> bool:
    """True when a hand-off to the contract names a value no carried block holds."""
    before = masked[:cite.start()]
    if re.match(r"(?i)(?:from|per)\b", cite.group(0)) and before.count("(") > before.count(")"):
        return False
    window_start = max(0, cite.start() - _HANDOFF_LIST_WINDOW)
    if _HANDOFF_VALUE_RE.search(masked, window_start, cite.end()) is None:
        return False
    if _value_follows(lines, index, masked, cite.end()):
        return False
    named = {int(number) for number in _HANDOFF_ITEM_RE.findall(masked)}
    ref_item = _HANDOFF_REF_ITEM_RE.match(masked, cite.end())
    if ref_item is not None:
        named.add(int(ref_item.group(1)))
    list_named = _HANDOFF_LIST_RE.search(masked, window_start, cite.start()) is not None
    section = cite.group(1)
    for b_section, _, b_items in blocks:
        if section == b_section or section.startswith(b_section + "."):
            if list_named or (named & b_items):
                return False
    return True


def _false_carried_citations(text: str) -> List[Tuple[int, str]]:
    """Return (line, text) for each synthesized line citing carried text it does not hold."""
    carried = _carried_part(text)
    if carried is None:
        return []
    synthesized = _synthesized_part(text)
    blocks, bare = _carried_holdings(carried)
    held_sections = {block[0] for block in blocks} | bare

    def group_held(section: str, group: str) -> bool:
        wanted = _citation_group(group)
        return any(
            b_section == section and (b_group is None or b_group == wanted)
            for b_section, b_group, _ in blocks
        )

    lines = synthesized.split("\n")
    masked_lines = _mask_code(synthesized).split("\n")
    hits: List[Tuple[int, str]] = []
    for index, (raw, masked) in enumerate(zip(lines, masked_lines)):
        if not masked.strip():
            continue
        flagged = False
        claim = _CARRY_CLAIM_RE.search(masked) is not None

        for cite in _CITED_SECTION_RE.finditer(masked):
            if cite.group(2) is not None:
                if not group_held(cite.group(1), raw[cite.start(2):cite.end(2)]):
                    flagged = True
            elif claim and cite.group(1) not in held_sections:
                flagged = True

        if not flagged and claim:
            for ref in _CARRY_VALUE_REF_RE.finditer(masked):
                if not _value_follows(lines, index, masked, ref.end()):
                    flagged = True
        if not flagged:
            for promise in _EXACT_VALUE_RE.finditer(masked):
                if not _value_follows(lines, index, masked, promise.end(), lead_words=True):
                    flagged = True
        if not flagged:
            for cite in _CONTRACT_CITE_RE.finditer(masked):
                if _hand_off_flagged(lines, index, masked, cite, blocks):
                    flagged = True
                    break
        if flagged:
            hits.append((index + 1, raw.strip()))
    return hits


def _negated_phrases(text: str) -> List[str]:
    """Return the first words of each run of 3+ words that follows a negation marker."""
    phrases: List[str] = []
    seen: set[str] = set()
    for line in text.split("\n"):
        for mark in _NEGATION_MARK_RE.finditer(line):
            rest = line[mark.end():]
            end = _PHRASE_END_RE.search(rest)
            words = (rest[:end.start()] if end is not None else rest).split()
            if len(words) < _NEGATED_PHRASE_WORDS:
                continue
            phrase = " ".join(words[:_NEGATED_PHRASE_WORDS])
            if phrase.casefold() not in seen:
                seen.add(phrase.casefold())
                phrases.append(phrase)
    return phrases


def _phrase_re(phrase: str) -> "re.Pattern[str]":
    """Compile a case-insensitive whole-phrase pattern, whitespace-tolerant."""
    words = r"\s+".join(re.escape(word) for word in phrase.split())
    return re.compile(rf"(?i)(?<![\w`]){words}(?![\w`])")


def _unnegated_lines(text: str, pattern: "re.Pattern[str]") -> List[int]:
    """Return 1-based numbers of lines where the pattern occurs with no negation before it."""
    found: List[int] = []
    for number, line in enumerate(text.split("\n"), start=1):
        for match in pattern.finditer(line):
            if _NEGATED_BEFORE_RE.search(line[:match.start()]) is None:
                found.append(number)
                break
    return found


def _unnegated_phrases(text: str, excerpt: str) -> List[Tuple[int, str]]:
    """Return (line, phrase) for phrases the carried text negates but the synthesis does not."""
    carried = _carried_part(text)
    if carried is None:
        return []
    synthesized = _synthesized_part(text)
    hits: List[Tuple[int, str]] = []
    for phrase in _negated_phrases(carried):
        pattern = _phrase_re(phrase)
        if _unnegated_lines(carried, pattern) or _unnegated_lines(excerpt, pattern):
            continue
        for number in _unnegated_lines(synthesized, pattern):
            hits.append((number, phrase))
    return sorted(hits, key=lambda hit: hit[0])


def _close_paren(text: str, start: int) -> int:
    """Return the index of the ')' closing the '(' at start, or -1."""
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


def _type_expr_end(text: str, pos: int) -> int | None:
    """Return the end of the type expression (name plus optional brackets) at pos."""
    name = _TYPE_NAME_RE.match(text, pos)
    if name is None:
        return None
    end = name.end()
    if end < len(text) and text[end] == "[":
        depth = 0
        for index in range(end, len(text)):
            char = text[index]
            if char in "`\n":
                return None
            if char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
                if depth == 0:
                    return index + 1
        return None
    return end


def _return_type(text: str, pos: int) -> str | None:
    """Return the return annotation written after the arrow at pos, or None."""
    arrow = _ARROW_RE.match(text, pos)
    if arrow is None:
        return None
    start = arrow.end()
    end = _type_expr_end(text, start)
    if end is None:
        return None
    while True:
        bar = _UNION_BAR_RE.match(text, end)
        if bar is None:
            break
        following = _type_expr_end(text, bar.end())
        if following is None:
            break
        end = following
    return text[start:end]


def _signatures(text: str) -> List[Tuple[int, str, str]]:
    """Return (line, name, return annotation) for each `name(...) -> T` in the text."""
    found: List[Tuple[int, str, str]] = []
    for match in _SIGNATURE_NAME_RE.finditer(text):
        close = _close_paren(text, match.end() - 1)
        if close == -1:
            continue
        annotation = _return_type(text, close + 1)
        if annotation is None:
            continue
        found.append((text.count("\n", 0, match.start(1)) + 1, match.group(1), annotation))
    return found


def _split_top(text: str, sep: str) -> List[str]:
    """Split text at sep wherever it stands outside brackets and parentheses."""
    parts: List[str] = []
    depth = 0
    current = 0
    index = 0
    while index < len(text):
        char = text[index]
        if char in "[(":
            depth += 1
        elif char in "])":
            depth -= 1
        elif depth == 0 and text.startswith(sep, index):
            parts.append(text[current:index])
            index += len(sep)
            current = index
            continue
        index += 1
    parts.append(text[current:])
    return parts


def _type_origins(annotation: str) -> frozenset | None:
    """Return the outer type names an annotation stands for, or None when it is no type."""
    origins: set[str] = set()
    for member in _split_top(annotation.strip(), "|"):
        member = member.strip()
        head, bracket, rest = member.partition("[")
        head = head.strip()
        if _TYPE_NAME_RE.fullmatch(head) is None:
            return None
        name = head.rsplit(".", 1)[-1]
        name = _TYPING_ALIASES.get(name, name)
        inner = rest[:-1] if bracket and rest.endswith("]") else rest
        if bracket and name in ("Optional", "Union"):
            args = _split_top(inner, ",")
            if name == "Optional":
                args = args[:1]
            for arg in args:
                found = _type_origins(arg)
                if found is None:
                    return None
                origins |= found
            if name == "Optional":
                origins.add("None")
            continue
        if name not in _BUILTIN_TYPES:
            core = name.lstrip("_")
            if len(core) <= 1 or not core[0].isupper():
                return None
        origins.add(name)
    return frozenset(origins)


def _contradicted_signatures(
    text: str, contract_text: str
) -> List[Tuple[int, str, str, List[str]]]:
    """Return synthesized signatures whose return type the directive text never states."""
    carried = _carried_part(text)
    if carried is None:
        return []
    synthesized = _synthesized_part(text)
    stated: Dict[str, Dict[frozenset, str]] = {}
    for source in (contract_text, carried):
        for _, name, annotation in _signatures(source):
            origins = _type_origins(annotation)
            if origins is not None:
                stated.setdefault(name, {}).setdefault(origins, annotation)
    hits: List[Tuple[int, str, str, List[str]]] = []
    for line, name, annotation in _signatures(synthesized):
        origins = _type_origins(annotation)
        if origins is None or name not in stated or origins in stated[name]:
            continue
        hits.append((line, name, annotation, sorted(stated[name].values())))
    return hits


# ---------------------------------------------------------------------------
# execute() single-owner and generation orchestration (Milestone 18)
# ---------------------------------------------------------------------------

_WARNINGS_FILENAME = "WARNINGS.md"
_GENERATED_HEADING_RE = re.compile(r"^###\s+Milestone\b[^\n:]*:?", re.MULTILINE)
_LOCAL_LABEL_LEAD_RE = re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+(?=\S)")
_LOCAL_LABEL_TAIL_RE = re.compile(r"(?<=\S)[ \t]*\(M\d+\)[ \t]*$")
_INDEX_ROW_RE = re.compile(r"^\| (\d+) \|")
_MANIFEST_HEADING_RE = re.compile(r"^#{2,4}\s+(\d+(?:\.\d+)*[a-z]?)", re.MULTILINE)
_GATE_SECTIONS_RE = re.compile(r"^\*\*Gate sections:\*\*[ \t]*(\S.*)$", re.MULTILINE)
_INDEX_HEADER = "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"
_INDEX_SEPARATOR = "|---|---|---|---|---|---|"


class _WarningsRecord(logging.Filter):
    """Record every WARNING-or-above log record of a run in .ai/synthesis/WARNINGS.md."""

    def __init__(self, project_context: str | Path, directive_filename: str):
        super().__init__()
        self._path = Path(project_context) / ".ai" / "synthesis" / _WARNINGS_FILENAME
        self._count = 0
        self._append(f"## {directive_filename}\n\n")

    def _append(self, text: str) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "a", encoding="utf-8") as handle:
                handle.write(text)
        except (OSError, ValueError):
            pass

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            self._count += 1
            try:
                rendered = record.getMessage()
            except Exception:
                rendered = str(record.msg)
            self._append(f"- {rendered.replace(chr(10), chr(10) + '  ')}\n")
        return True

    def close(self, error: BaseException | None = None) -> None:
        lead = "\n" if self._count > 0 else ""
        if error is None:
            self._append(f"{lead}{self._count} warning(s).\n\n")
        else:
            self._append(
                f"{lead}Stopped by {type(error).__name__} after {self._count} warning(s).\n\n"
            )


def _strip_local_label(content: str) -> str:
    """Drop a local milestone label from the first heading's title; nothing else changes."""
    heading = _GENERATED_HEADING_RE.search(content)
    if heading is None:
        return content
    end = content.find("\n", heading.end())
    if end == -1:
        end = len(content)
    title = content[heading.end():end]
    title = _LOCAL_LABEL_LEAD_RE.sub(" ", title, count=1)
    title = _LOCAL_LABEL_TAIL_RE.sub("", title, count=1)
    if not title.strip():
        return content
    return content[:heading.end()] + title + content[end:]


class LSEAgent:
    """Lead Systems Engineer agent."""

    def __init__(self, llm_config: Dict[str, Any] | None = None):
        self._model = get_default_gemini_model()
        self._persona = _load_lse_persona()
        import app.core.llm_factory as llm_factory
        self._llm = llm_factory.create_llm_client(
            provider=_PROVIDER,
            model=self._model,
            max_output_tokens=_MAX_OUTPUT_TOKENS,
        )

    def _directive_path(self, state: GraphState) -> Path:
        return Path(state["metadata"]["directive_path"])

    def _sidecar(self, directive_path: Path, suffix: str) -> Path:
        return directive_path.parent / (directive_path.stem + suffix)

    async def _generate_plan(self, state: GraphState) -> str:
        logger.info("Generating milestone plan in planning mode.")
        human_content = (
            "# Directive Content\n\n"
            f"{state['directive']}\n\n"
            "# Supplementary Context\n\n"
            f"{_PLANNING_FORMAT_OVERRIDE}\n\n"
            "# Output Instructions\n\n"
            "List each milestone as: N. **MN - Title**: Brief description of scope."
        )
        result = await self._llm.generate(self._persona, human_content)
        return result.text

    async def _derive_stage65_sidecars(self, state: dict) -> Tuple[str, str, str]:
        """Resolve (contract_text, golden_text, plan_text) via Tiers 3 -> 4 -> 5."""
        directive_text = state["directive"]
        directive_path_raw = state.get("metadata", {}).get("directive_path", "")
        directive_path = Path(directive_path_raw or "")
        contract_path = directive_path.with_suffix(".contract.md")
        golden_path_file = directive_path.with_suffix(".golden.md")

        contract_text = ""
        if contract_path.exists():
            contract_text = contract_path.read_text(encoding="utf-8")
            logger.info("Stage 6.5: loaded contract sidecar %s.", contract_path)

        if _SD_CLASS_RE.match(directive_path.stem) and not golden_path_file.exists():
            raise RuntimeError(
                f"SD-class directive {directive_path.stem} has no golden path sidecar "
                f"{directive_path.stem}.golden.md; the sidecar is written at the "
                "Framework Architect close packet. Add it before running the planner."
            )

        if golden_path_file.exists():
            logger.info("Stage 6.5 Tier 3: routing on golden path sidecar %s.", golden_path_file)
            golden_text = golden_path_file.read_text(encoding="utf-8")
            return contract_text, golden_text, golden_text

        embedded_golden = _extract_golden_path(directive_text)
        if embedded_golden:
            logger.info(
                "Stage 6.5 Tier 4: routing on the embedded Golden Path in %s.",
                directive_path.name,
            )
            return contract_text, "", embedded_golden

        logger.info(
            "Stage 6.5 Tier 5: no golden path for %s; generating a plan.", directive_path.name
        )
        plan_text = await self._generate_plan(state)
        return contract_text, "", plan_text

    def _render_milestone_prompt(
        self,
        milestone_num: int,
        title: str,
        description: str,
        plan_text: str,
        contract_excerpt: str = "",
    ) -> Tuple[str, str]:
        """Assemble the (system, human_content) prompt pair for one milestone; pure."""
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

    def _compute_scope_map(self, plan_entries, contract_text, golden_text) -> Dict[int, List[str]]:
        """Map each golden bullet ordinal to its in-scope contract section ids; pure."""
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
        header = _GLOBAL_SECTIONS_RE.search(golden)
        if header is None:
            raise RuntimeError("Missing **Global sections:** header in golden path")
        global_sections = _tokenize_section_list(header.group(1))

        coverage: Dict[int, List[str]] = {}
        active: int | None = None
        for line in golden.split("\n"):
            bullet = _GOLDEN_BULLET_RE.match(line)
            if bullet is not None:
                active = int(bullet.group(1))
            for cover in _COVERAGE_MAP_RE.finditer(line):
                if active is None:
                    continue
                coverage.setdefault(active, []).extend(_tokenize_section_list(cover.group(1)))

        scope_map: Dict[int, List[str]] = {
            ordinal: list(dict.fromkeys(global_sections + sections))
            for ordinal, sections in coverage.items()
        }

        try:
            entries = list(plan_entries or [])
        except TypeError:
            entries = []
        uncovered_ordinals = [
            entry[0]
            for entry in entries
            if isinstance(entry, Sequence)
            and not isinstance(entry, (str, bytes))
            and len(entry) > 0
            and isinstance(entry[0], int)
            and not isinstance(entry[0], bool)
            and entry[0] not in scope_map
        ]
        if uncovered_ordinals:
            logger.debug(
                "Stage 6.5: plan entries %s carry no coverage map and are generated from "
                "plan context alone.",
                uncovered_ordinals,
            )
        logger.info(
            "Stage 6.5: computed a scope map for %d milestone(s) over %d global section(s).",
            len(scope_map),
            len(global_sections),
        )
        return scope_map

    def _slice_to_excerpts(
        self, scope_map: Dict[int, List[str]], contract_text: str
    ) -> Dict[int, str]:
        """Slice the contract into one scoped excerpt per scope-map ordinal; pure."""
        masked = _mask_code(contract_text)
        headings = list(_CONTRACT_HEADING_RE.finditer(masked))
        index: Dict[str, List[int]] = {}
        for position, heading in enumerate(headings):
            index.setdefault(heading.group(2), []).append(position)

        def full_end(position: int) -> int:
            level = len(headings[position].group(1))
            for later in headings[position + 1:]:
                if len(later.group(1)) <= level:
                    return later.start()
            return len(contract_text)

        def intro_end(position: int) -> int:
            if position + 1 < len(headings):
                return headings[position + 1].start()
            return len(contract_text)

        excerpts: Dict[int, str] = {}
        for ordinal, tokens in scope_map.items():
            sections: List[str] = []
            for token in tokens:
                section_id = _normalize_section_id(token)
                if not section_id or section_id not in index:
                    raise RuntimeError(
                        f"Stage 6.5: scope token {token!r} for milestone {ordinal} "
                        "resolves to no contract heading."
                    )
                sections.append(section_id)
            listed = set(sections)
            spans: List[Tuple[int, int]] = []
            for section_id in listed:
                for position in index[section_id]:
                    spans.append((headings[position].start(), full_end(position)))
                parts = section_id.split(".")
                for depth in range(1, len(parts)):
                    ancestor = ".".join(parts[:depth])
                    if ancestor in listed:
                        continue
                    for position in index.get(ancestor, []):
                        spans.append((headings[position].start(), intro_end(position)))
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
        plan_entries: list[tuple[int, str, str]],
        plan_text: str,
        project_context: str | Path,
        directive_path: str | Path,
    ) -> int:
        """Validate, defensively renumber in place, persist the plan; return starting_number."""
        if not plan_entries:
            raise RuntimeError(
                f"Milestone plan parsing produced zero entries. Plan text may not match expected format. Raw plan text: {plan_text[:500]}"
            )

        milestones_dir = Path(project_context) / ".ai" / "milestones"
        milestones_dir.mkdir(parents=True, exist_ok=True)

        existing_nums: List[int] = []
        for path in milestones_dir.glob("MILESTONE_*.md"):
            match = _MILESTONE_FILE_RE.match(path.name)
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

    def _raise_if_output_budget_exhausted(self, milestone_num: int, result: "LLMResult") -> None:
        """Raise _NoRetryError when the provider stopped on the output-token ceiling."""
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
        """Raise RuntimeError naming every structural problem found in the generated text."""
        problems: List[str] = []
        if "Acceptance Criteria" not in content:
            problems.append("no 'Acceptance Criteria' section")
        if "Verification" not in content:
            problems.append("no 'Verification' section")
        non_empty = [line.rstrip() for line in content.splitlines() if line.strip()]
        last_line = non_empty[-1] if non_empty else ""
        if not last_line.endswith(_COMPLETE_LINE_ENDINGS):
            problems.append(f"last line ends mid-line: {last_line[-60:]!r}")
        if len(non_empty) == 1:
            problems.append("entire body is a single line (a container repr?)")
        if problems:
            raise RuntimeError(
                f"Milestone {milestone_num} generation is structurally incomplete "
                f"({'; '.join(problems)}). Remedy: {_MILESTONE_TRUNCATION_REMEDY}."
            )

    async def _generate_with_retry(self, prompt: Tuple[str, str], milestone_num: int) -> str:
        """Call the LLM up to _MILESTONE_GEN_ATTEMPTS times; return validated content."""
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
        raise RuntimeError(
            f"Milestone {milestone_num} generation failed on all "
            f"{_MILESTONE_GEN_ATTEMPTS} attempts. Last error: {last_error}"
        )


    def _run_milestone_paths(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> List[Path]:
        """Project the run's milestone files, unresolved, one per plan entry."""
        return [
            Path(project_context) / ".ai" / "milestones" / f"MILESTONE_{starting_number + i}.md"
            for i in range(len(plan_entries))
        ]

    def _warn_strip_casualties(self, plan_text: str, contract_text: str) -> None:
        """Warn once per regex literal or code span the produces-tag strip would alter."""
        seen_literals: set[str] = set()
        seen_lines: set[str] = set()
        for text in (plan_text, contract_text):
            for literal in _strip_casualties(text):
                if literal in seen_literals:
                    continue
                seen_literals.add(literal)
                logger.warning(
                    "The @produces strip alters a regex literal before the planner sees it "
                    "(write it as two adjacent literals): %s",
                    literal,
                )
            for line in _span_casualties(text):
                if line in seen_lines:
                    continue
                seen_lines.add(line)
                logger.warning(
                    "The @produces strip alters a code span before the planner sees it "
                    "(keep the tag outside the span, or split the marker into two adjacent "
                    "literals): %s",
                    line,
                )

    def _warn_absence_prescriptions(
        self, plan_entries, starting_number: int, project_context: str
    ) -> None:
        """Warn about placeholder pins, absence prescriptions and scoped absences."""
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for position, path in enumerate(paths):
            text = _read_for_sweep(path)
            if text is None:
                continue
            number = starting_number + position
            for line in _scan_placeholder_pins(text):
                logger.warning(
                    "Milestone %d pins a placeholder body to NotImplementedError (the "
                    "milestone that fills it in will break the test): %s",
                    number,
                    line,
                )
            for line in _scan_absence_prescriptions(text):
                logger.warning(
                    "Milestone %d prescribes an absence without the inspection-only marker "
                    "(a test may assert a later method is absent): %s",
                    number,
                    line,
                )
            for line in _scan_scoped_absences(text):
                logger.warning(
                    "Milestone %d verifies a scoped absence (test it behaviourally; a source "
                    "grep breaks when a later milestone uses the name for another purpose): %s",
                    number,
                    line,
                )

    def _append_carries(
        self, carried: Dict[int, str], plan_entries: list, starting_number: int,
        project_context: str,
    ) -> int:
        """Append the directive's own text to each milestone file; undo the window on error."""
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        appended = 0
        try:
            for position, path in enumerate(paths):
                appendix = carried.get(position)
                if not appendix or not path.exists():
                    continue
                content = path.read_text(encoding="utf-8").rstrip("\n")
                path.write_text(
                    f"{content}\n\n{_CARRY_HEADING}\n\n{_CARRY_PREAMBLE}\n\n{appendix}\n",
                    encoding="utf-8",
                )
                appended += 1
        except BaseException:
            for path in self._run_milestone_paths(
                plan_entries, starting_number, project_context
            ):
                try:
                    path.unlink()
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

    def _warn_false_carried_citations(
        self, plan_entries, starting_number: int, project_context: str
    ) -> Dict[int, List[int]]:
        """Warn about lines citing carried text the milestone file does not hold."""
        flagged: Dict[int, List[int]] = {}
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for position, path in enumerate(paths):
            content = _read_whole_for_sweep(path)
            if content is None:
                continue
            number = starting_number + position
            fence_line = _open_fence_line(_synthesized_part(content))
            if fence_line is not None:
                logger.warning(
                    "Milestone %d has an unterminated code fence at line %d: the "
                    "carried-citation check reads nothing after it",
                    number,
                    fence_line,
                )
            for line_no, line_text in _false_carried_citations(content):
                logger.warning(
                    "Milestone %d cites the carried section for text it does not hold "
                    "(the coding agent never sees it): line %d: %s",
                    number,
                    line_no,
                    line_text,
                )
                flagged.setdefault(position, []).append(line_no)
        return flagged

    def _warn_negated_phrases(
        self, plan_entries, starting_number: int, project_context: str, excerpts
    ) -> Dict[int, List[int]]:
        """Warn about phrases the directive negates that the milestone states un-negated."""
        flagged: Dict[int, List[int]] = {}
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for position, path in enumerate(paths):
            content = _read_whole_for_sweep(path)
            if content is None:
                continue
            number = starting_number + position
            for line_no, phrase in _unnegated_phrases(content, excerpts.get(position, "")):
                logger.warning(
                    "Milestone %d states un-negated a phrase its directive text states only "
                    "after NOT, NEVER or (not (check the line keeps the directive's "
                    "polarity): line %d: %s",
                    number,
                    line_no,
                    phrase,
                )
                flagged.setdefault(position, []).append(line_no)
        return flagged

    def _warn_contradicted_signatures(
        self, plan_entries, starting_number: int, project_context: str, contract_text: str
    ) -> Dict[int, List[int]]:
        """Warn about return types the directive text never states for a function."""
        flagged: Dict[int, List[int]] = {}
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for position, path in enumerate(paths):
            content = _read_whole_for_sweep(path)
            if content is None:
                continue
            number = starting_number + position
            for line_no, name, annotation, stated in _contradicted_signatures(
                content, contract_text
            ):
                logger.warning(
                    "Milestone %d gives %s a return type the directive text never states "
                    "for it (it states %s): line %d: -> %s",
                    number,
                    name,
                    " or ".join(stated),
                    line_no,
                    annotation,
                )
                flagged.setdefault(position, []).append(line_no)
        return flagged

    def _write_milestone(self, num: int, content: str, project_context: str | Path) -> Path:
        """Stamp the first heading with the file number, strip a local label, write the file."""
        new_content, count = _GENERATED_HEADING_RE.subn(f"### Milestone {num}:", content, count=1)
        if count == 0:
            logger.warning("No '### Milestone' heading found to normalize in milestone %d", num)
        else:
            content = _strip_local_label(new_content)
        target = Path(project_context) / ".ai" / "milestones" / f"MILESTONE_{num}.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def _archive_lse_inputs(
        self,
        plan_entries: list,
        plan_text: str,
        excerpts: dict,
        starting_number: int,
        project_context: str | Path,
    ) -> None:
        """Archive the persona, every milestone prompt and the INDEX under .ai/synthesis."""
        archive_dir = Path(project_context) / ".ai" / "synthesis"
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "SYSTEM.md").write_text(self._persona, encoding="utf-8")

        rows: Dict[int, str] = {}
        for index, entry in enumerate(plan_entries):
            number = starting_number + index
            title = entry[1]
            description = entry[2]
            excerpt = excerpts.get(index, "")
            _system, human_content = self._render_milestone_prompt(
                number, title, description, plan_text, contract_excerpt=excerpt
            )
            (archive_dir / f"MILESTONE_{number}.prompt.md").write_text(
                human_content, encoding="utf-8"
            )
            headings = dict.fromkeys(_MANIFEST_HEADING_RE.findall(_mask_code(excerpt))) if excerpt else {}
            sections = ", ".join(headings) if headings else "—"
            rows[number] = (
                f"| {number} | {title} | {self._model} | {len(human_content):,} | "
                f"{len(excerpt):,} | {sections} |"
            )

        index_path = archive_dir / "INDEX.md"
        if index_path.is_file():
            for line in index_path.read_text(encoding="utf-8").splitlines():
                match = _INDEX_ROW_RE.match(line)
                if match is not None and int(match.group(1)) not in rows:
                    rows[int(match.group(1))] = line
        ordered = [rows[number] for number in sorted(rows)]
        index_path.write_text(
            "\n".join([_INDEX_HEADER, _INDEX_SEPARATOR, *ordered]) + "\n", encoding="utf-8"
        )
        logger.info(
            "LSE synthesis inputs archived: %d prompts → %s", len(plan_entries), str(archive_dir)
        )

    async def _generate_milestone(
        self,
        milestone_num: int,
        title: str,
        description: str,
        plan_text: str,
        contract_excerpt: str = "",
    ) -> Tuple[int, str]:
        """Render one milestone prompt and generate its content."""
        prompt = self._render_milestone_prompt(
            milestone_num, title, description, plan_text, contract_excerpt=contract_excerpt
        )
        content = await self._generate_with_retry(prompt, milestone_num)
        return (milestone_num, content)

    async def _run_phase2_generation(
        self,
        plan_entries: list,
        plan_text: str,
        excerpts: dict,
        starting_number: int,
        project_context: str | Path,
    ) -> list:
        """Archive the inputs, generate every milestone concurrently, write all or none."""
        self._archive_lse_inputs(plan_entries, plan_text, excerpts, starting_number, project_context)
        tasks = [
            self._generate_milestone(
                entry[0], entry[1], entry[2], plan_text, contract_excerpt=excerpts.get(index, "")
            )
            for index, entry in enumerate(plan_entries)
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        try:
            failed = [r for r in results if not (isinstance(r, tuple) and len(r) == 2)]
            if failed:
                missing_list = [
                    starting_number + i
                    for i, r in enumerate(results)
                    if not (isinstance(r, tuple) and len(r) == 2)
                ]
                errors = [
                    f"{type(r).__name__}: {r}"
                    if isinstance(r, BaseException)
                    else f"invalid result shape: {r!r}"
                    for r in failed
                ]
                raise RuntimeError(
                    f"Incomplete milestone generation: {len(results) - len(missing_list)}/"
                    f"{len(plan_entries)} succeeded. Missing milestones: {missing_list}. "
                    f"Errors: {errors}"
                )
            for number, content in results:
                self._write_milestone(number, content, project_context)
        except BaseException:
            for path in self._run_milestone_paths(plan_entries, starting_number, project_context):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        return results

    def _check_phase2_results(
        self,
        results: list,
        plan_entries: list,
        starting_number: int,
        project_context: str | Path,
    ) -> None:
        """Re-glob the milestones directory; the realized set must equal the run's window."""
        expected_numbers = {starting_number + i for i in range(len(plan_entries))}
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        realized_numbers = {
            int(m.group(1))
            for p in milestones_dir.glob("MILESTONE_*.md")
            if (m := _MILESTONE_FILE_RE.match(p.name)) and int(m.group(1)) in expected_numbers
        }
        if realized_numbers != expected_numbers:
            for path in self._run_milestone_paths(plan_entries, starting_number, project_context):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise RuntimeError(
                f"Missing expected milestone files: {expected_numbers - realized_numbers}"
            )

    async def execute(self, state: GraphState) -> Dict[str, Any]:
        """Plan, generate, write and sweep every milestone of one directive."""
        for key in ("directive", "project_context"):
            if not state.get(key):
                raise ValueError(f"LSEAgent.execute requires state['{key}'] to be present and non-empty.")
        directive_path = self._directive_path(state)
        project_context = state["project_context"]

        record = _WarningsRecord(project_context, directive_path.name)
        logger.addFilter(record)
        try:
            contract_text, golden_text, plan_text = await self._derive_stage65_sidecars(state)

            plan_entries = _parse_plan(plan_text)
            seen_ordinals = set()
            for entry in plan_entries:
                ordinal = entry[0]
                if ordinal in seen_ordinals:
                    raise RuntimeError(
                        f"Duplicate milestone ordinal {ordinal} in the parsed plan. "
                        "Ordinals must be unique across all plan entries."
                    )
                seen_ordinals.add(ordinal)

            scope_map = self._compute_scope_map(plan_entries, contract_text, golden_text)
            excerpts = self._slice_to_excerpts(scope_map, contract_text)
            excerpts = {
                index: excerpts.get(entry[0], "") for index, entry in enumerate(plan_entries)
            }

            if scope_map:
                contract_headings = [
                    m.group(2) for m in _CONTRACT_HEADING_RE.finditer(_mask_code(contract_text))
                ]
                covered_ids = {
                    _normalize_section_id(token)
                    for tokens in scope_map.values()
                    for token in tokens
                }
                gate_match = _GATE_SECTIONS_RE.search(_mask_code(golden_text))
                gate_ids = (
                    [_normalize_section_id(t) for t in _tokenize_section_list(gate_match.group(1))]
                    if gate_match
                    else []
                )

                def is_covered(heading: str) -> bool:
                    return (
                        heading in covered_ids
                        or any(heading.startswith(s + ".") for s in covered_ids)
                        or any(s.startswith(heading + ".") for s in covered_ids)
                        or any(heading == g or heading.startswith(g + ".") for g in gate_ids)
                    )

                dark_sections = [h for h in contract_headings if not is_covered(h)]
                if dark_sections:
                    logger.warning(
                        "contract sections in no milestone slice: %s — prescription the LSE will never see",
                        sorted(dark_sections),
                    )
            self._warn_strip_casualties(plan_text, contract_text)

            appendices = _carry_appendices(golden_text, contract_text)
            carried = {i: appendices.get(entry[0], "") for i, entry in enumerate(plan_entries)}

            starting_number = self._finalize_plan(
                plan_entries, plan_text, project_context, str(directive_path)
            )
            results = await self._run_phase2_generation(
                plan_entries, plan_text, excerpts, starting_number, project_context
            )
            self._check_phase2_results(results, plan_entries, starting_number, project_context)
            self._append_carries(carried, plan_entries, starting_number, project_context)
            self._warn_absence_prescriptions(plan_entries, starting_number, project_context)
            self._warn_false_carried_citations(plan_entries, starting_number, project_context)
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
