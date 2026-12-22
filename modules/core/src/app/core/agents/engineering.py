"""The planning agent: persona loading, plan parsing and milestone synthesis."""
import asyncio
import contextlib
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Tuple

import httpx

import app.core.llm_factory as llm_factory
from app.core.config_loader import get_default_gemini_model
from app.core.state import GraphState
from app.core.utils import resolve_blueprints_dir, strip_markdown_fences

logger = logging.getLogger(__name__)

_PROVIDER = "google"
# Output ceiling for thinking models.
_MAX_OUTPUT_TOKENS = 65536
_LSE_PERSONA_FILENAME = "LEAD_SYSTEMS_ENGINEER.md"
# Reliable generation: attempts per milestone, the characters a complete last
# line may end on, and the transport failures worth another attempt.
_MILESTONE_GEN_ATTEMPTS = 3
_COMPLETE_LINE_ENDINGS = (".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|")
_MILESTONE_TRUNCATION_REMEDY = (
    "re-roll; if it truncates again the section is over-capacity and must be split"
)
_TRANSPORT_ERRORS = (httpx.TransportError, ConnectionError, TimeoutError)
_PLANNING_FORMAT_OVERRIDE = "For this planning step ONLY, output a brief numbered list. Do NOT generate full milestone specifications."
_PLAN_ORDINAL_RE = re.compile(r"^(\d+)\.\s+(.*)$")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_SEPARATOR_RE = re.compile(r"(?:[—–]|:\s)")
_SD_CLASS_RE = re.compile(r"^SD_\d+")
# Matches milestone specs only; the plan file (MILESTONE_PLAN_{stem}.md) is excluded.
_MILESTONE_FILE_RE = re.compile(r"^MILESTONE_(\d+)\.md$")
# Stage 6.5 scoping: code masking, golden-path structure and the section grammar.
_FENCE_RE = re.compile(r"^\s*`{3,}")
_INLINE_CODE_RE = re.compile(r"(`+)([^`]*)\1")
_GLOBAL_SECTIONS_RE = re.compile(r"^\*\*Global sections:\*\*\s*(.+)$", re.MULTILINE)
_COVERAGE_MAP_RE = re.compile(r"\(Covers Contract\s+([^)]+)\)")
_GOLDEN_BULLET_RE = re.compile(r"^(\d+)\.\s")
_SECTION_SEPARATOR_RE = re.compile(r"[+,]")
_SECTION_TOKEN_RE = re.compile("\N{SECTION SIGN}?" r"\d+(?:\.\d+)*")
_RANGE_DASH_RE = re.compile("[-\N{EN DASH}\N{EM DASH}]")
_SECTION_ID_RE = re.compile(r"\d+(?:\.\d+)*")
_CONTRACT_HEADING_RE = re.compile(r"^(#{2,4})\s+(\d+(?:\.\d+)*)", re.MULTILINE)
# The tag regexes are written as adjacent literals so that tag stripping never matches them.
_PRODUCES_TAG_RE = re.compile(r"`?@" r"produces:\s*[^\s`]+`?[ \t]?")
_WRAPPED_PRODUCES_TAG_RE = re.compile(
    r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?"
)
_PARENTHESIZED_TAGS_RE = re.compile(
    r"[ \t]*\((?:[ \t]*`?@" r"produces:\s*[^\s`]+`?)+[ \t]*\)"
)
_EMPTY_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)?\s*$")
_PRECEDENCE_RULE = (
    "Precedence Rule: When Plan Context and Contract disagree on a "
    "prescription, follow the Contract."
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
    "- Acceptance-criteria lists (\N{SECTION SIGN}7.1): carry the contract's acceptance criteria; do "
    "NOT rewrite them into new per-milestone criteria.\n"
    "- Numbered case-ladders: render every path; do NOT merge branches whose outcomes "
    "coincide.\n"
    '- Test-coverage enumerations: an N-case "Tests must cover" list reaches the '
    "milestone as N cases; do NOT compress it to a sentence.\n"
    "- Tables and file inventories: a markdown TABLE is an enumeration; reproduce EVERY "
    "ROW, even when only VERIFYING the listed items.\n"
)

# Run-level warning sweeps. Strip survival (step 6c).
_REGEX_LITERAL_RE = re.compile(r"""re\.compile\(\s*r?(?:"[^"\n]*"|'[^'\n]*')""")
_CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")
# Absence and placeholder detectors (step 9a).
_ABSENCE_AC_RE = re.compile(
    r"(?i)(?:\bcontains?\s+no\b[^\n]{0,40}\b(?:stubs?|declarations?)\b|\bdoes\s+not\s+(?:declare|define)\b[^\n]{0,20}`|\bno\b[^\n]{0,40}\b(?:method|stub)\b[^\n]{0,30}\b(?:is|are)\s+declared\b|\bdoes\s+not\s+contain\b[^\n]{0,40}\bstubs?\b)"
)
_NO_STUB_CLAUSE_RE = re.compile(
    r"(?i)\b(?:do\s+not|must\s+not)\b[^\n]{0,40}?\b(?:declare|stub)\b[^\n]{0,80}?`(?:_[A-Za-z]\w*|execute)(?:\(\))?`"
)
_ABSENCE_GUARD_RE = re.compile(
    r"(?i)inspection-only|no test asserts absence|do not assert (?:the )?absence|verified by (?:code |review )?inspection|\bdo\s+not\b[^\n]{0,40}\bassert\w*\b[^\n]{0,100}\bare\s+absent\b"
)
_PLACEHOLDER_PIN_RE = re.compile(
    r"(?i)\b(?:asserts?|pytest\.raises)\b[^\n]{0,120}\bNotImplementedError\b"
)
_PLACEHOLDER_SCAN_GUARD_RE = re.compile(
    r"(?i)\bno\b[^\n]{0,80}\bplaceholder\b|no_placeholder"
)
_SCOPED_ABSENCE_RE = re.compile(r"(?i)\bverify\s+no\b[^\n]{0,160}\bfor\s+\w")
_BEHAVIOURAL_GUARD_RE = re.compile(r"(?i)\bbehaviou?ral(?:ly)?\b|\bdecoy\b")
# The carried directive text (steps 6d and 9c).
_CARRY_HEADING = "## Carried from the directive"
_CARRY_PREAMBLE = (
    "The text below is the directive's own, copied verbatim. Where it and the "
    "specification above differ, the text below governs. Each numbered case below is "
    "a test of every clause it states; a line above that names a case by number "
    "points to it and does not restate it."
)
_CARRY_LINE_RE = re.compile(r"^[ \t]*\*Carry:\*[ \t]*(.+?)[ \t]*$")
_CARRY_REF_RE = re.compile(
    "^\N{SECTION SIGN}" r"(\d+(?:\.\d+)*)(?:\s+\[([^\]]+)\])?\s+(\S.*)$"
)
_CARRY_ITEM_RE = re.compile(r"^(\()?(\d+)(?(1)\))$")
_ITEM_MARKER_RE = re.compile(r"^([ \t]*)(?:(\d+)\.|\((\d+)\))[ \t]")
_GROUP_LEAD_RE = re.compile(r"^[-*][ \t]+\*\*(.+?)\*\*")
_LIST_BREAK_RE = re.compile(r"^[ \t]*(?:#|[-*+][ \t]|\d+\.[ \t]|\(\d+\)[ \t])")
_HISTORY_LABEL_RE = re.compile(r"[ \t]*\((?i:amendments?) #[^()\n]*\)")
_CARRIED_FROM_PREFIX = "*From the contract: "
# The carried-citation check (step 9d).
_CARRY_CLAIM_RE = re.compile(
    r"(?i)\bcarried section\b|\bcarried\s+"
    "\N{SECTION SIGN}"
    r"|\bas carried\b|\bcarried from the directive\b|\bcarried\s+log[- ]line\s+register\b"
)
_CARRY_PRESCRIBED_RE = re.compile(
    r"(?i)\b(?:(?:as\s+)?(?:prescribed|stated|given|listed|specified|pinned|quoted|written)\s+in|see|per)\s+the\s+carried section\b"
)
_CITED_SECTION_RE = re.compile(
    "\N{SECTION SIGN}" r"(\d+(?:\.\d+)*)(?:\s*\[([^\]\n]+)\])?"
)
_COVERS_HEADER_RE = re.compile(r"\(Covers Contract[^)\n]*\)")
_CONTRACT_CITE_RE = re.compile(
    r"(?i)\b(?:(?:prescribed|specified|cited|defined|given|listed|stated|pinned|quoted|written)\s+in|from|the\s+(?:exact\s+)?(?:literal|text|values?|list|register|string)\s+in)\s+(?:[^\n.;:"
    "\N{SECTION SIGN}"
    r"]{1,60}?\s(?:and|or)\s+)?Contract\s+"
    "\N{SECTION SIGN}"
    r"(\d+(?:\.\d+)*)"
)
_CARRY_VALUE_REF_RE = re.compile(
    r"(?i)\b(?:literal|regex(?:es)?|pattern|warning|log[- ]line|message|string)s?\s+(?:(?:prescribed|specified|stated|given|listed|quoted|written|defined)\s+)?(?:in|from)\s+the\s+(?:(?:log[- ]line\s+register\s+in\s+the\s+)?carried section|carried\s+log[- ]line\s+register)\b"
)
_EXACT_VALUE_RE = re.compile(
    r"(?i)\bexact\s+wording\b|\bwith\s+(?:the\s+)?exact\s+(?:messages?|text|strings?)\b"
)
_VALUE_FOLLOWS_RE = re.compile(r"\s*[:(]?\s*(?:\w+:\s*)?`")
_VALUE_INTRODUCED_RE = re.compile(
    r"(?:[ \t]*(?:,|\band\b|\bor\b|"
    "\N{SECTION SIGN}"
    r"\d+(?:\.\d+)*))*[ \t]*:[ \t]*$"
)
_LIST_ITEM_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+\.|\(\d+\))[ \t]")
_HANDOFF_ITEM_RE = re.compile(r"(?i)\b(?:REQUIRED|cases?|items?)\s+\(?(\d+)\)?")
_HANDOFF_REF_ITEM_RE = re.compile(
    r"(?i)[ \t]*(?:\[[^\]\n]+\][ \t]*)?(?:(?:tests?|items?|cases?)[ \t]+)?\(?(\d+)\)?"
)
_HANDOFF_LIST_RE = re.compile(
    r"(?i)\b(?:tests?|propert(?:y|ies)|behaviou?rs?|REQUIRED|cases?|criteri(?:on|a))\b"
)
_HANDOFF_LIST_WINDOW = 40
# The negated-phrase check (step 9e).
_NEGATION_MARK_RE = re.compile(r"(?:\bNOT\b|\bNEVER\b|\(not\b)[ \t]+")
_PHRASE_END_RE = re.compile(
    r"[.,;:()\[\]" "\N{EM DASH}\N{EN DASH}" r"!?]|\s-\s|$"
)
_NEGATED_BEFORE_RE = re.compile(
    r"(?i)(?:\bnot\b|\bnever\b|\bno\b|n't\b|\bwithout\b|\brather than\b|\binstead of\b|\bnor\b)[^.;:!?]*$"
)
_NEGATED_PHRASE_WORDS = 3
# The contradicted-signature check (step 9f).
_SIGNATURE_NAME_RE = re.compile(r"(?<![\w.])(?:def\s+)?([A-Za-z_]\w*)\(")
_ARROW_RE = re.compile(r"\s*->\s*")
_UNION_BAR_RE = re.compile(r"\s*\|\s*(?=[A-Za-z_])")
# Not part of the contract's list: a possibly dotted type name.
_TYPE_NAME_RE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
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
        "dict",
        "list",
        "tuple",
        "set",
        "frozenset",
        "str",
        "int",
        "float",
        "bool",
        "bytes",
        "None",
        "object",
        "type",
        "complex",
        "bytearray",
    }
)
# The run's warnings record (step 1b).
_WARNINGS_FILENAME = "WARNINGS.md"
# The generated heading and the local plan label its title may carry (step 8).
_GENERATED_HEADING_RE = re.compile(r"^###\s+Milestone\b[^\n:]*:?", re.MULTILINE)
_LOCAL_LABEL_LEAD_RE = re.compile(
    r"^[ \t]*M\d+(?:[ \t]+[-" "\N{EN DASH}\N{EM DASH}" r"]|:)[ \t]+(?=\S)"
)
_LOCAL_LABEL_TAIL_RE = re.compile(r"(?<=\S)[ \t]*\(M\d+\)[ \t]*$")
# The synthesis inputs index. Section ids keep a letter suffix here.
_INDEX_ROW_RE = re.compile(r"^\| (\d+) \|")
_MANIFEST_HEADING_RE = re.compile(r"^#{2,4}\s+(\d+(?:\.\d+)*[a-z]?)", re.MULTILINE)
_INDEX_HEADER = (
    "| N | title | model | prompt bytes | excerpt bytes | sections in slice |\n"
    "|---|---|---|---|---|---|"
)
# Gate sections are exempt from the coverage sweep (step 6c).
_GATE_SECTIONS_RE = re.compile(r"^\*\*Gate sections:\*\*\s*(.+)$", re.MULTILINE)


def _load_lse_persona() -> str:
    """Return the LSE persona text, raising ``RuntimeError`` if the file is absent."""
    persona_path = resolve_blueprints_dir() / "personas" / _LSE_PERSONA_FILENAME
    if not persona_path.is_file():
        raise RuntimeError(f"LSE persona file not found: {persona_path}")
    return persona_path.read_text(encoding="utf-8")


def _normalize_section_id(token: str) -> str:
    """Return a section id without its leading section sign or surrounding whitespace."""
    return token.strip().removeprefix("\N{SECTION SIGN}").strip()


def _mask_code(text: str) -> str:
    """Return ``text`` with fenced blocks and inline code spans blanked.

    Length, offsets and line breaks are unchanged. An unterminated fence masks to
    the end of the text.
    """
    masked: List[str] = []
    in_fence = False
    for line in text.splitlines(keepends=True):
        body = line.splitlines()[0]
        ending = line[len(body) :]
        if _FENCE_RE.match(body):
            in_fence = not in_fence
            body = " " * len(body)
        elif in_fence:
            body = " " * len(body)
        else:
            body = _INLINE_CODE_RE.sub(lambda span: " " * len(span.group()), body)
        masked.append(body + ending)
    return "".join(masked)


def _expand_section_range(chunk: str) -> List[str]:
    """Return the section ids of a chunk that holds at least one dash.

    Only the last component of a range varies, and an end without a head inherits
    the start's. Anything that is not such a range yields its parts as they are.
    """
    # Blank parts drop before normalising, so a bare section sign survives as "".
    ids = [
        _normalize_section_id(part)
        for part in _RANGE_DASH_RE.split(chunk)
        if part.strip()
    ]
    if len(ids) != 2 or not all(_SECTION_ID_RE.fullmatch(item) for item in ids):
        return ids
    head, dot, first = ids[0].rpartition(".")
    end_head, _, last = ids[1].rpartition(".")
    if (end_head and end_head != head) or int(last) < int(first):
        return ids
    return [f"{head}{dot}{number}" for number in range(int(first), int(last) + 1)]


def _tokenize_sections(payload: str) -> List[str]:
    """Return the section ids of a globals or coverage-map payload, ranges expanded.

    Declaration order and repeats are kept.
    """
    sections: List[str] = []
    for chunk in _SECTION_SEPARATOR_RE.split(payload):
        chunk = chunk.strip()
        if not chunk:
            continue
        if _RANGE_DASH_RE.search(chunk):
            sections.extend(_expand_section_range(chunk))
        else:
            sections.extend(
                _normalize_section_id(token)
                for token in _SECTION_TOKEN_RE.findall(chunk)
            )
    return sections


def _extract_golden_path(directive_text: str) -> str | None:
    """Return the ``### Golden Path`` body under ``## Distilled Wisdom``.

    Returns ``None`` when either heading is absent or the body is empty.
    """
    wisdom = re.search(r"## Distilled Wisdom[^\n]*\n", directive_text)
    if wisdom is None:
        return None
    # Start on the heading's newline so a "## " on the very next line is found.
    start = wisdom.end() - 1
    end = directive_text.find("\n## ", start)
    section = directive_text[start:] if end == -1 else directive_text[start:end]

    golden = re.search(r"### Golden Path[^\n]*\n", section)
    if golden is None:
        return None
    body = section[golden.end() - 1 :]
    next_heading = re.search(r"\n#{1,3} ", body)
    if next_heading is not None:
        body = body[: next_heading.start()]
    return body.strip() or None


def _parse_plan(plan_text: str) -> List[Tuple[int, str, str]]:
    """Return ``(number, title, scope)`` for each top-level numbered entry.

    Every other line is skipped; none is joined to the entry before it.
    """
    entries: List[Tuple[int, str, str]] = []
    for line in plan_text.splitlines():
        if line.startswith((" ", "\t")):
            continue
        match = _PLAN_ORDINAL_RE.match(re.sub(r"^[-*]\s+", "", line))
        if match is None:
            continue
        number = int(match.group(1))
        rest = _BOLD_RE.sub(r"\1", match.group(2)).strip()
        parts = _SEPARATOR_RE.split(rest, maxsplit=1)
        if len(parts) == 2:
            entries.append((number, parts[0].strip(), parts[1].strip()))
        else:
            entries.append((number, rest, ""))
    return entries


def _strip_produces_tags(text: str) -> str:
    """Return ``text`` without its produces tags; lines that held none are unchanged."""
    if "@produces" not in text:
        return text
    # No blank-line collapse: the newline stands in for the tag and the break it spanned.
    text = _WRAPPED_PRODUCES_TAG_RE.sub("\n", text)
    kept: List[str] = []
    for line in text.split("\n"):
        if "@produces" in line:
            stripped, groups = _PARENTHESIZED_TAGS_RE.subn("", line)
            stripped, tags = _PRODUCES_TAG_RE.subn("", stripped)
            # A mere mention of the syntax is not a tag, so its line stays as it was.
            if groups or tags:
                line = stripped.rstrip()
                if _EMPTY_LIST_ITEM_RE.match(line):
                    continue
        kept.append(line)
    return "\n".join(kept)


def _read_whole_for_sweep(path: Path) -> str | None:
    """Return the whole of ``path``, or ``None``, with a warning, if unreadable."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        logger.warning("Could not read %s for the warning sweep: %s", path, exc)
        return None


def _read_for_sweep(path: Path) -> str | None:
    """Return the synthesized part of ``path``, guarded as the whole-file read is."""
    text = _read_whole_for_sweep(path)
    return None if text is None else _synthesized_part(text)


def _sweep_window(
    paths: List[Path], read: Callable[[Path], str | None]
) -> Iterator[Tuple[int, str]]:
    """Yield ``(position, text)`` for each window path that exists and reads."""
    for position, path in enumerate(paths):
        # os.path.exists never raises, and a sweep must not either.
        if not os.path.exists(path):
            continue
        text = read(path)
        if text is not None:
            yield position, text


def _strip_casualties(text: str) -> List[str]:
    """Return the regex literals in ``text`` that tag stripping would alter."""
    if "@produces" not in text:
        return []
    stripped = _strip_produces_tags(text)
    return [
        match.group(0)
        for match in _REGEX_LITERAL_RE.finditer(text)
        if match.group(0) not in stripped
    ]


def _span_casualties(text: str) -> List[str]:
    """Return the lines of ``text`` holding a code span that tag stripping alters.

    A span that is exactly a tag is a declaration, not a casualty.
    """
    if "@produces" not in text:
        return []
    return [
        line.strip()
        for line in text.splitlines()
        if "@produces" in line
        and any(
            not _PRODUCES_TAG_RE.fullmatch(span.group(0))
            and _PRODUCES_TAG_RE.search(span.group(2))
            for span in _CODE_SPAN_RE.finditer(line)
        )
    ]


def _scan_absence_prescriptions(text: str) -> List[str]:
    """Return the unguarded absence lines, then the first no-stub clause line.

    The clause line is added only if the guard appears nowhere in ``text``.
    """
    lines = text.splitlines()
    hits = [
        line
        for line in lines
        if _ABSENCE_AC_RE.search(line) and not _ABSENCE_GUARD_RE.search(line)
    ]
    if not _ABSENCE_GUARD_RE.search(text):
        clause = next((ln for ln in lines if _NO_STUB_CLAUSE_RE.search(ln)), None)
        if clause is not None:
            hits.append(clause)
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


def _synthesized_part(text: str) -> str:
    """Return ``text`` up to the carried section, if it has one."""
    return text.split(f"\n{_CARRY_HEADING}\n", 1)[0]


def _carried_part(text: str) -> str | None:
    """Return the text under the carried heading, or ``None`` without one."""
    parts = text.split(f"\n{_CARRY_HEADING}\n", 1)
    return parts[1] if len(parts) == 2 else None


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _golden_bullets(golden_text: str) -> Dict[int, str]:
    """Return each golden bullet's text, keyed by its ordinal."""
    bullets: Dict[int, List[str]] = {}
    current: List[str] | None = None
    for line in golden_text.splitlines():
        opening = _GOLDEN_BULLET_RE.match(line)
        if opening:
            current = bullets.setdefault(int(opening.group(1)), [])
        elif line.startswith(("#", "**[")):
            current = None
        if current is not None:
            current.append(line)
    return {number: "\n".join(lines).strip() for number, lines in bullets.items()}


def _contract_section(contract_text: str, section: str) -> str | None:
    """Return the body under the heading numbered ``section``, or ``None``."""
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
        return "" if newline == -1 else contract_text[newline + 1 : end]
    return None


def _contract_group(section_text: str, label: str) -> List[str]:
    """Return the lines of the one group whose bold lead starts with ``label``."""
    lines = section_text.splitlines()
    label_re = re.compile(rf"{re.escape(label)}(?![\w-])")
    starts = [
        index
        for index, line in enumerate(lines)
        if (lead := _GROUP_LEAD_RE.match(line)) and label_re.match(lead.group(1))
    ]
    if len(starts) != 1:
        raise ValueError(f"{len(starts)} groups led by [{label}], not one")
    group = [lines[starts[0]]]
    for line in lines[starts[0] + 1 :]:
        if line.strip() and not line[0].isspace():
            break
        group.append(line)
    return group


def _parse_carry_items(spec: str) -> Tuple[List[int], bool]:
    """Return the item numbers of ``spec`` as written, and if they are ``(n)``."""
    numbers: List[int] = []
    styles: set[bool] = set()
    for part in (piece.strip() for piece in spec.split(",")):
        ends = [
            _CARRY_ITEM_RE.match(end.strip()) for end in _RANGE_DASH_RE.split(part)
        ]
        if len(ends) > 2 or not all(ends):
            raise ValueError(f"{part!r} is not an item number or range")
        first, last = int(ends[0].group(2)), int(ends[-1].group(2))
        if last < first:
            raise ValueError(f"{part!r} runs backwards")
        styles.update(bool(end.group(1)) for end in ends)
        numbers.extend(range(first, last + 1))
    if len(styles) > 1:
        raise ValueError("it mixes (n) and n items")
    return numbers, True in styles


def _carry_items(
    block: str, parenthesized: bool
) -> Tuple[List[str], Dict[int, str], set[int]]:
    """Return ``(lead_lines, items_by_number, lazy_numbers)`` for one item style.

    A lazy item is one cut off by a line that Markdown would still read into it.
    """
    lines = block.splitlines()
    group = 3 if parenthesized else 2
    markers = {
        index: match
        for index, line in enumerate(lines)
        if (match := _ITEM_MARKER_RE.match(line)) and match.group(group)
    }
    if not markers:
        return lines, {}, set()
    depth = min(len(match.group(1)) for match in markers.values())
    opens = [i for i, match in markers.items() if len(match.group(1)) == depth]

    items: Dict[int, str] = {}
    lazy: set[int] = set()
    for start in opens:
        end = next(
            (
                index
                for index in range(start + 1, len(lines))
                if lines[index].strip() and _indent(lines[index]) <= depth
            ),
            len(lines),
        )
        number = int(markers[start].group(group))
        if number in items:
            continue
        items[number] = "\n".join(lines[start:end]).rstrip()
        if (
            end < len(lines)
            and lines[end - 1].strip()
            and not _LIST_BREAK_RE.match(lines[end])
        ):
            lazy.add(number)
    return lines[: opens[0]], items, lazy


def _resolve_carry_ref(
    ref: str, contract_text: str
) -> Tuple[str, List[Tuple[int, int, bool]]]:
    """Return one reference's block and its ``(number, line count, lazy)`` items."""
    parsed = _CARRY_REF_RE.match(ref)
    if parsed is None:
        raise ValueError(
            "it is not of the form \N{SECTION SIGN}<section> [<group>] <items>"
        )
    section, label, spec = parsed.groups()
    numbers, parenthesized = _parse_carry_items(spec)
    body = _contract_section(contract_text, section)
    if body is None:
        raise ValueError(f"the contract has no \N{SECTION SIGN}{section}")
    if label is not None:
        body = "\n".join(_contract_group(body, label))
    lead, items, lazy = _carry_items(body, parenthesized)

    wanted = list(dict.fromkeys(numbers))
    missing = [str(number) for number in wanted if number not in items]
    if missing:
        raise ValueError(f"no item {', '.join(missing)} there")
    parts = [f"{_CARRIED_FROM_PREFIX}{ref}*"]
    # A group's lead says what its items are; a section's intro is not copied.
    if label is not None:
        parts.append("\n".join(lead).rstrip())
    parts.append("\n".join(items[number] for number in wanted))
    return "\n\n".join(parts), [
        (number, items[number].count("\n") + 1, number in lazy) for number in wanted
    ]


def _carry_resolutions(
    golden_text: str, contract_text: str
) -> Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]]:
    """Return every golden bullet's resolved ``(ref, text, items)`` references."""
    resolutions: Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]] = {}
    for ordinal, bullet in _golden_bullets(golden_text).items():
        refs = [
            ref.strip()
            for line in bullet.splitlines()
            if (carry := _CARRY_LINE_RE.match(line))
            for ref in carry.group(1).split(";")
            if ref.strip()
        ]
        resolved = []
        for ref in refs:
            try:
                text, items = _resolve_carry_ref(ref, contract_text)
            except ValueError as exc:
                raise RuntimeError(
                    f"Golden bullet {ordinal} carries an unresolvable reference "
                    f"{ref!r}: {exc}."
                ) from exc
            resolved.append((ref, text, items))
        resolutions[ordinal] = resolved
    return resolutions


def _carry_appendices(golden_text: str, contract_text: str) -> Dict[int, str]:
    """Return the text to append for each golden bullet: itself, then its refs."""
    bullets = _golden_bullets(golden_text)
    appendices: Dict[int, str] = {}
    for ordinal, resolved in _carry_resolutions(golden_text, contract_text).items():
        joined = "\n\n".join([bullets[ordinal], *(text for _, text, _ in resolved)])
        appendices[ordinal] = _HISTORY_LABEL_RE.sub("", _strip_produces_tags(joined))
    return appendices


def _open_fence_line(synthesized: str) -> int | None:
    """Return the line of the fence that nothing closes, or ``None``."""
    fences = [
        number
        for number, line in enumerate(synthesized.splitlines(), start=1)
        if _FENCE_RE.match(line)
    ]
    return fences[-1] if len(fences) % 2 else None


def _introduces_value(lines: List[str], index: int, end: int) -> bool:
    """Return whether ``lines[index]``, from ``end``, leads into a value below it."""
    line = lines[index]
    if not _VALUE_INTRODUCED_RE.match(line, end):
        return False
    following = next((later for later in lines[index + 1 :] if later.strip()), None)
    if following is None:
        return False
    if _indent(following) > _indent(line) or _FENCE_RE.match(following):
        return True
    return bool(_LIST_ITEM_RE.match(following)) and not _LIST_ITEM_RE.match(line)


def _value_follows(lines: List[str], index: int, end: int) -> bool:
    """Return whether the value named up to ``end`` of ``lines[index]`` is given."""
    return bool(_VALUE_FOLLOWS_RE.match(lines[index], end)) or _introduces_value(
        lines, index, end
    )


def _citation_group(group: str | None) -> str | None:
    """Return a cited group's name without backticks or spacing."""
    return None if group is None else re.sub(r"[`\s]", "", group)


def _citations(line: str, masked: str) -> List[Tuple[str, str | None]]:
    """Return ``(section, group)`` for each citation of ``line`` outside code."""
    # The group is read from the unmasked line, so a backticked name survives.
    return [
        (
            match.group(1),
            _citation_group(_CITED_SECTION_RE.match(line, match.start()).group(2)),
        )
        for match in _CITED_SECTION_RE.finditer(masked)
    ]


def _carried_blocks(carried: str) -> List[Tuple[str, str | None, set[int]]]:
    """Return ``(section, group, item_numbers)`` for each carried contract block."""
    blocks: List[Tuple[str, str | None, set[int]]] = []
    for line in carried.splitlines():
        if not line.startswith(_CARRIED_FROM_PREFIX):
            continue
        ref = line.removeprefix(_CARRIED_FROM_PREFIX).strip().removesuffix("*")
        cited = _CITED_SECTION_RE.match(ref)
        if cited is None:
            continue
        try:
            numbers, _ = _parse_carry_items(ref[cited.end() :].strip())
        except ValueError:
            numbers = []
        blocks.append((cited.group(1), _citation_group(cited.group(2)), set(numbers)))
    return blocks


def _inside_parenthesis(prefix: str) -> bool:
    """Return whether ``prefix`` leaves a parenthesis open."""
    depth = 0
    for char in prefix:
        if char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
    return depth > 0


def _unheld_hand_off(
    lines: List[str],
    index: int,
    masked: str,
    match: re.Match,
    blocks: List[Tuple[str, str | None, set[int]]],
) -> bool:
    """Return whether a hand-off to the contract points at text not carried."""
    provenance = match.group(0).lower().startswith("from") and _inside_parenthesis(
        masked[: match.start()]
    )
    if provenance or _value_follows(lines, index, match.end()):
        return False
    parts = match.group(1).split(".")
    lineage = {".".join(parts[:depth]) for depth in range(1, len(parts) + 1)}
    held = [items for section, _, items in blocks if section in lineage]
    if not held:
        return True
    window_start = max(0, match.start() - _HANDOFF_LIST_WINDOW)
    if _HANDOFF_LIST_RE.search(masked, window_start, match.start()):
        return False
    named = {int(item.group(1)) for item in _HANDOFF_ITEM_RE.finditer(masked)}
    suffix = _HANDOFF_REF_ITEM_RE.match(masked, match.end())
    if suffix:
        named.add(int(suffix.group(1)))
    return not any(named & items for items in held)


def _false_carried_citations(text: str) -> List[Tuple[int, str]]:
    """Return ``(line_number, line)`` for each claim the carried text cannot back."""
    carried = _carried_part(text)
    if carried is None:
        return []

    blocks = _carried_blocks(carried)
    prose = _COVERS_HEADER_RE.sub("", carried)
    cited_there = [
        citation
        for line, masked in zip(prose.splitlines(), _mask_code(prose).splitlines())
        for citation in _citations(line, masked)
    ]
    sections = {section for section, _ in cited_there}
    sections.update(section for section, _, _ in blocks)
    groups = set(cited_there)
    groups.update((section, group) for section, group, _ in blocks)
    whole_sections = {section for section, group, _ in blocks if group is None}

    synthesized = _synthesized_part(text)
    lines = synthesized.splitlines()
    hits: List[Tuple[int, str]] = []
    for index, masked in enumerate(_mask_code(synthesized).splitlines()):
        line = lines[index]
        cited = _citations(line, masked)
        false = (
            any(
                group is not None
                and (section, group) not in groups
                and section not in whole_sections
                for section, group in cited
            )
            or any(
                not _value_follows(lines, index, match.end())
                for match in _EXACT_VALUE_RE.finditer(masked)
            )
            or any(
                _unheld_hand_off(lines, index, masked, match, blocks)
                for match in _CONTRACT_CITE_RE.finditer(masked)
            )
        )
        if not false and _CARRY_CLAIM_RE.search(masked):
            if cited:
                false = any(section not in sections for section, _ in cited)
            else:
                false = any(
                    not _value_follows(lines, index, match.end())
                    for match in _CARRY_VALUE_REF_RE.finditer(masked)
                )
                phrase = _CARRY_PRESCRIBED_RE.search(masked)
                if phrase and not false:
                    spans = [
                        (span.start(), span.group(2).strip())
                        for span in _CODE_SPAN_RE.finditer(line)
                        if len(span.group(2).strip()) >= 3
                    ]
                    after = [item for item in spans if item[0] >= phrase.end()]
                    false = any(value not in carried for _, value in after or spans)
        if false:
            hits.append((index + 1, line.strip()))
    return hits


def _negated_phrases(text: str) -> List[str]:
    """Return the opening words of each negated run, once each, first seen first."""
    phrases: Dict[str, str] = {}
    for mark in _NEGATION_MARK_RE.finditer(text):
        end = _PHRASE_END_RE.search(text, mark.end())
        words = text[mark.end() : end.start()].split()
        if len(words) >= _NEGATED_PHRASE_WORDS:
            phrase = " ".join(words[:_NEGATED_PHRASE_WORDS])
            phrases.setdefault(phrase.casefold(), phrase)
    return list(phrases.values())


def _phrase_re(phrase: str) -> re.Pattern:
    """Return the pattern finding ``phrase`` as whole words outside backticks."""
    words = r"\s+".join(re.escape(word) for word in phrase.split())
    return re.compile(rf"(?i)(?<![\w`]){words}(?![\w`])")


def _unnegated_lines(text: str, pattern: re.Pattern) -> List[int]:
    """Return the lines matching ``pattern`` with no negation before the match."""
    return [
        number
        for number, line in enumerate(text.splitlines(), start=1)
        if any(
            not _NEGATED_BEFORE_RE.search(line[: match.start()])
            for match in pattern.finditer(line)
        )
    ]


def _unnegated_phrases(text: str, excerpt: str) -> List[Tuple[int, str]]:
    """Return ``(line, phrase)`` where the synthesized part drops a negation.

    A phrase that the carried text or ``excerpt`` also states plainly is skipped.
    """
    carried = _carried_part(text)
    if carried is None:
        return []
    synthesized = _synthesized_part(text)
    hits: List[Tuple[int, str]] = []
    for phrase in _negated_phrases(carried):
        pattern = _phrase_re(phrase)
        if _unnegated_lines(carried, pattern) or _unnegated_lines(excerpt, pattern):
            continue
        hits.extend(
            (number, phrase) for number in _unnegated_lines(synthesized, pattern)
        )
    return sorted(hits, key=lambda hit: hit[0])


def _close_paren(text: str, start: int) -> int:
    """Return the index closing the parenthesis at ``start``, or ``-1``."""
    depth = 0
    for index in range(start, min(len(text), start + _SIGNATURE_SPAN)):
        char = text[index]
        if char == "`":
            break
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
    return -1


def _return_type(text: str, pos: int) -> str | None:
    """Return the ``->`` annotation starting at ``pos``, or ``None``."""
    arrow = _ARROW_RE.match(text, pos)
    if arrow is None:
        return None
    start = end = arrow.end()
    while True:
        name = _TYPE_NAME_RE.match(text, end)
        if name is None:
            return None
        end = name.end()
        if text.startswith("[", end):
            depth = 0
            for index in range(end, len(text)):
                if text[index] in "\n`":
                    return None
                depth += {"[": 1, "]": -1}.get(text[index], 0)
                if depth == 0:
                    end = index + 1
                    break
            else:
                return None
        bar = _UNION_BAR_RE.match(text, end)
        if bar is None:
            return text[start:end]
        end = bar.end()


def _signatures(text: str) -> List[Tuple[int, str, str]]:
    """Return ``(line, name, return_type)`` for each annotated signature."""
    found: List[Tuple[int, str, str]] = []
    for match in _SIGNATURE_NAME_RE.finditer(text):
        close = _close_paren(text, match.end() - 1)
        if close == -1:
            continue
        annotation = _return_type(text, close + 1)
        if annotation is not None:
            line = text.count("\n", 0, match.start(1)) + 1
            found.append((line, match.group(1), annotation))
    return found


def _split_top(text: str, sep: str) -> List[str]:
    """Split ``text`` on each ``sep`` outside brackets and parentheses."""
    parts: List[str] = []
    depth = start = 0
    for index, char in enumerate(text):
        if char in "([":
            depth += 1
        elif char in ")]":
            depth -= 1
        elif char == sep and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return [part.strip() for part in parts if part.strip()]


def _type_origins(annotation: str) -> frozenset | None:
    """Return the outer types of ``annotation``, or ``None`` if it names no type."""
    origins: set[str] = set()
    for member in _split_top(annotation, "|"):
        head, _, arguments = member.partition("[")
        name = head.strip().rsplit(".", 1)[-1]
        name = _TYPING_ALIASES.get(name, name)
        if name in ("Optional", "Union"):
            for argument in _split_top(arguments.removesuffix("]"), ","):
                inner = _type_origins(argument)
                if inner is None:
                    return None
                origins |= inner
            if name == "Optional":
                origins.add("None")
        elif len(name) <= 1 or (name.islower() and name not in _BUILTIN_TYPES):
            return None
        else:
            origins.add(name)
    return frozenset(origins) or None


def _contradicted_signatures(
    text: str, contract_text: str
) -> List[Tuple[int, str, str, List[str]]]:
    """Return ``(line, name, annotation, stated)`` for each contradicted return type.

    What is stated comes from the whole contract, then from the carried text.
    """
    carried = _carried_part(text)
    if carried is None:
        return []
    stated: Dict[str, Dict[frozenset, str]] = {}
    for source in (contract_text, carried):
        for _, name, annotation in _signatures(source):
            origins = _type_origins(annotation)
            if origins is not None:
                stated.setdefault(name, {}).setdefault(origins, annotation)

    hits: List[Tuple[int, str, str, List[str]]] = []
    for line, name, annotation in _signatures(_synthesized_part(text)):
        origins = _type_origins(annotation)
        if origins is None or name not in stated or origins in stated[name]:
            continue
        hits.append((line, name, annotation, sorted(stated[name].values())))
    return hits


def _strip_local_label(content: str) -> str:
    """Return ``content`` with the local label off its first milestone title.

    A title that would be left blank stays as it was.
    """
    heading = _GENERATED_HEADING_RE.search(content)
    if heading is None:
        return content
    start = heading.end()
    newline = content.find("\n", start)
    end = len(content) if newline == -1 else newline
    title = _LOCAL_LABEL_LEAD_RE.sub(" ", content[start:end], count=1)
    title = _LOCAL_LABEL_TAIL_RE.sub("", title, count=1)
    if not title.strip():
        return content
    return content[:start] + title + content[end:]


def _assert_unique_ordinals(plan_entries: list) -> None:
    """Raise ``RuntimeError`` if two parsed entries share a golden ordinal."""
    seen: set[int] = set()
    for entry in plan_entries:
        ordinal = entry[0]
        if ordinal in seen:
            raise RuntimeError(
                f"Duplicate milestone ordinal {ordinal} in the parsed plan. "
                "Golden ordinals must be distinct."
            )
        seen.add(ordinal)


def _dark_sections(
    scope_map: Dict[int, List[str]], contract_text: str, golden_text: str
) -> List[str]:
    """Return the sorted contract headings that no slice and no gate covers.

    A listed section covers itself, its ancestors and its descendants. A gate
    section covers only itself and its descendants.
    """
    listed = {
        _normalize_section_id(token)
        for tokens in scope_map.values()
        for token in tokens
    }
    gate_line = _GATE_SECTIONS_RE.search(golden_text)
    gates = (
        [
            _normalize_section_id(token)
            for token in _tokenize_sections(gate_line.group(1))
        ]
        if gate_line
        else []
    )
    headings = {
        match.group(2)
        for match in _CONTRACT_HEADING_RE.finditer(_mask_code(contract_text))
    }
    return sorted(
        heading
        for heading in headings
        if not any(
            heading == section
            or section.startswith(f"{heading}.")
            or heading.startswith(f"{section}.")
            for section in listed
        )
        and not any(
            heading == gate or heading.startswith(f"{gate}.") for gate in gates
        )
    )


class _WarningsRecord(logging.Filter):
    """Copy each warning of one run to ``.ai/synthesis/WARNINGS.md``.

    A filter rather than a handler, so the terminal output is left as it was. A
    write that fails is passed over.
    """

    def __init__(self, project_context: str, directive_name: str):
        super().__init__()
        self._path = (
            Path(project_context) / ".ai" / "synthesis" / _WARNINGS_FILENAME
        )
        self._warning_count = 0
        with contextlib.suppress(OSError, ValueError):
            self._path.parent.mkdir(parents=True, exist_ok=True)
        self._append(f"## {directive_name}\n\n")

    def _append(self, text: str) -> None:
        # Opened per write, so each line is on disk before the run goes on.
        with contextlib.suppress(OSError, ValueError):
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(text)

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            self._warning_count += 1
            try:
                message = record.getMessage()
            except Exception:  # A bad format string must not end the run.
                message = str(record.msg)
            message = message.replace("\n", "\n  ")
            self._append(f"- {message}\n")
        return True

    def close(self, error: BaseException | None = None) -> None:
        """Write the closing line, naming ``error`` if it stopped the run."""
        gap = "\n" if self._warning_count else ""
        line = f"{self._warning_count} warning(s)."
        if error is not None:
            line = f"Stopped by {type(error).__name__} after {line}"
        self._append(f"{gap}{line}\n\n")


class _NoRetryError(RuntimeError):
    """A generation failure that another attempt cannot cure."""


class LSEAgent:
    """The Lead Systems Engineer agent, which plans milestones from a directive."""

    def __init__(self, llm_config: Dict[str, Any] | None = None):
        """Load the persona and build the client. ``llm_config`` is reserved and unused."""
        self._persona = _load_lse_persona()
        self._model = get_default_gemini_model()
        self._llm = llm_factory.create_llm_client(
            provider=_PROVIDER, model=self._model, max_output_tokens=_MAX_OUTPUT_TOKENS
        )

    def _directive_path(self, state: GraphState) -> Path:
        return Path(state["metadata"]["directive_path"])

    def _sidecar(self, directive_path: Path, suffix: str) -> Path:
        return directive_path.parent / (directive_path.stem + suffix)

    async def _generate_plan(self, state: GraphState) -> str:
        """Return the model's brief milestone plan for ``state['directive']``."""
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
        """Return ``(system, human_content)`` for one milestone, with no I/O or LLM call."""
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
                "In-scope Contract Excerpt \N{EM DASH} the authoritative source for every "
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

    async def _derive_stage65_sidecars(self, state: dict) -> Tuple[str, str, str]:
        """Return ``(contract_text, golden_text, plan_text)`` for the directive.

        The plan comes from the first of: the golden path sidecar (tier 3), the
        embedded Golden Path (tier 4), a generated plan (tier 5).
        """
        # Markdown content, never a path; the sidecars sit beside metadata's path.
        directive_text = state["directive"]
        directive_path = Path(state.get("metadata", {}).get("directive_path", ""))
        # Raises ValueError on an empty path, before any tier is looked at.
        golden_path_file = directive_path.with_suffix(".golden.md")

        contract_text = ""
        contract_path = directive_path.with_suffix(".contract.md")
        if contract_path.exists():
            contract_text = contract_path.read_text(encoding="utf-8")
            logger.info("Stage 6.5: loaded contract sidecar %s.", contract_path)

        if _SD_CLASS_RE.match(directive_path.stem) and not golden_path_file.exists():
            raise RuntimeError(
                f"SD-class directive '{directive_path.name}' requires a golden path "
                f"sidecar '{directive_path.stem}.golden.md' from the Framework "
                "Architect close packet, but none was found."
            )

        if golden_path_file.exists():
            golden_text = golden_path_file.read_text(encoding="utf-8")
            logger.info(
                "Stage 6.5 Tier 3: routing on golden path sidecar %s.", golden_path_file
            )
            return contract_text, golden_text, golden_text

        embedded = _extract_golden_path(directive_text)
        if embedded:
            logger.info(
                "Stage 6.5 Tier 4: routing on the embedded Golden Path in %s.",
                directive_path.name,
            )
            return contract_text, "", embedded

        logger.info(
            "Stage 6.5 Tier 5: no golden path for %s; generating a plan.",
            directive_path.name,
        )
        plan_text = await self._generate_plan(state)
        return contract_text, "", plan_text

    def _compute_scope_map(
        self, plan_entries: Any, contract_text: str, golden_text: str
    ) -> Dict[int, List[str]]:
        """Return the in-scope contract sections for each mapped golden bullet.

        Keys are the golden path's own bullet ordinals, not milestone file numbers.
        Returns ``{}`` without a contract or without coverage maps. Raises
        ``RuntimeError`` if there are maps but no global sections header.
        """
        if not contract_text.strip():
            return {}

        # Everything below reads the masked copy: anything in code is an example.
        golden = _mask_code(golden_text)
        if not _COVERAGE_MAP_RE.search(golden):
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
            raise RuntimeError("No '**Global sections:**' header found in golden path.")
        global_sections = _tokenize_sections(header.group(1))

        bullet_sections: Dict[int, List[str]] = {}
        ordinal: int | None = None
        for line in golden.splitlines():
            bullet = _GOLDEN_BULLET_RE.match(line)
            if bullet:
                ordinal = int(bullet.group(1))
            if ordinal is None:
                continue
            for coverage in _COVERAGE_MAP_RE.finditer(line):
                bullet_sections.setdefault(ordinal, []).extend(
                    _tokenize_sections(coverage.group(1))
                )
        scope_map = {
            number: list(dict.fromkeys(global_sections + sections))
            for number, sections in bullet_sections.items()
        }

        plan_ordinals = [
            int(entry[0])
            for entry in (plan_entries or [])
            if isinstance(entry, (list, tuple))
            and len(entry) > 0
            and isinstance(entry[0], int)
        ]
        uncovered = [number for number in plan_ordinals if number not in scope_map]
        if uncovered:
            logger.debug(
                "Stage 6.5: plan entries %s carry no coverage map and are generated "
                "from plan context alone.",
                uncovered,
            )
        logger.info(
            "Stage 6.5: computed a scope map for %d milestone(s) over %d global "
            "section(s).",
            len(scope_map),
            len(global_sections),
        )
        return scope_map

    def _slice_to_excerpts(
        self, scope_map: Dict[int, List[str]], contract_text: str
    ) -> Dict[int, str]:
        """Return each entry's scoped contract excerpt; other sections are absent.

        A listed section brings its whole span, and each of its ancestors brings
        its intro. Raises ``RuntimeError`` for a token that names no heading.
        """
        # Masking keeps every offset, so spans found here slice the original text.
        headings = list(_CONTRACT_HEADING_RE.finditer(_mask_code(contract_text)))
        spans: Dict[str, List[Tuple[int, int]]] = {}
        intros: Dict[str, List[Tuple[int, int]]] = {}
        for position, heading in enumerate(headings):
            level = len(heading.group(1))
            later = headings[position + 1 :]
            intro_end = later[0].start() if later else len(contract_text)
            span_end = next(
                (item.start() for item in later if len(item.group(1)) <= level),
                len(contract_text),
            )
            section_id = heading.group(2)
            spans.setdefault(section_id, []).append((heading.start(), span_end))
            intros.setdefault(section_id, []).append((heading.start(), intro_end))

        excerpts: Dict[int, str] = {}
        for number, tokens in scope_map.items():
            retained: List[Tuple[int, int]] = []
            for token in tokens:
                section_id = _normalize_section_id(token)
                if section_id not in spans:
                    raise RuntimeError(
                        f"Stage 6.5: scope token {token!r} of entry {number} matches "
                        "no contract heading."
                    )
                retained.extend(spans[section_id])
                # A listed ancestor's intro lies inside its span, so merging absorbs it.
                parts = section_id.split(".")
                for depth in range(1, len(parts)):
                    retained.extend(intros.get(".".join(parts[:depth]), []))

            merged: List[Tuple[int, int]] = []
            for start, end in sorted(retained):
                if merged and start <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], end))
                else:
                    merged.append((start, end))
            excerpts[number] = "\n\n".join(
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
        plan_entries: list,
        plan_text: str,
        project_context: str | Path,
        directive_path: str | Path,
    ) -> int:
        """Renumber ``plan_entries`` in place and persist the plan.

        Returns the starting number, one past the highest existing milestone.
        Raises ``RuntimeError`` for an empty plan, before anything is created.
        """
        if not plan_entries:
            raise RuntimeError(
                f"Milestone plan parsing produced zero entries. "
                f"Plan text may not match expected format. "
                f"Raw plan text: {plan_text[:500]}"
            )

        milestones_dir = Path(project_context) / ".ai" / "milestones"
        milestones_dir.mkdir(parents=True, exist_ok=True)

        # Names only: a directory or dangling symlink holds its number too.
        existing_nums = {
            int(match.group(1))
            for name in os.listdir(milestones_dir)
            if (match := _MILESTONE_FILE_RE.match(name))
        }
        starting_number = max(existing_nums) + 1 if existing_nums else 1
        for index, entry in enumerate(plan_entries):
            plan_entries[index] = (starting_number + index, *tuple(entry)[1:])

        # The plan is kept as parsed, with its original numbering.
        plan_file = milestones_dir / f"MILESTONE_PLAN_{Path(directive_path).stem}.md"
        plan_file.write_text(plan_text, encoding="utf-8")

        logger.info(
            "Finalized a %d-milestone plan renumbered from %d; wrote the plan to %s.",
            len(plan_entries),
            starting_number,
            plan_file,
        )
        return starting_number

    def _raise_if_output_budget_exhausted(
        self, milestone_num: int, result: Any
    ) -> None:
        """Raise ``_NoRetryError`` if ``result`` stopped at the output ceiling."""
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

    def _raise_if_milestone_incomplete(self, milestone_num: int, content: str) -> None:
        """Raise ``RuntimeError`` naming every way ``content`` looks cut short."""
        problems: List[str] = []
        if "Acceptance Criteria" not in content:
            problems.append("no 'Acceptance Criteria' section")
        if "Verification" not in content:
            problems.append("no 'Verification' section")
        non_empty = [line.rstrip() for line in content.splitlines() if line.strip()]
        last_line = non_empty[-1] if non_empty else ""
        # An empty last line ends with none of these, so an empty body fails too.
        if not last_line.endswith(_COMPLETE_LINE_ENDINGS):
            problems.append(f"last line ends mid-line: {last_line[-60:]!r}")
        if len(non_empty) == 1:
            problems.append("entire body is a single line (a container repr?)")
        if problems:
            raise RuntimeError(
                f"Milestone {milestone_num} generation is structurally incomplete "
                f"({'; '.join(problems)}). Remedy: {_MILESTONE_TRUNCATION_REMEDY}."
            )

    async def _generate_with_retry(
        self, prompt: Tuple[str, str], milestone_num: int
    ) -> str:
        """Return one validated milestone body for ``(system, human_content)``.

        Structural failures and transport errors are retried. Hitting the output
        ceiling raises ``_NoRetryError`` at once, and other errors propagate.
        """
        last_error: Exception | None = None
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
        """Return the milestone file paths of this run, whether or not they exist."""
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        return [
            milestones_dir / f"MILESTONE_{starting_number + index}.md"
            for index in range(len(plan_entries))
        ]

    def _warn_strip_casualties(self, plan_text: str, contract_text: str) -> None:
        """Warn once about each literal or code span that tag stripping alters."""
        literals_seen: set[str] = set()
        lines_seen: set[str] = set()
        for text in (plan_text, contract_text):
            for literal in _strip_casualties(text):
                if literal not in literals_seen:
                    literals_seen.add(literal)
                    logger.warning(
                        "The @produces strip alters a regex literal before the planner "
                        "sees it (write it as two adjacent literals): %s",
                        literal,
                    )
            for line in _span_casualties(text):
                if line not in lines_seen:
                    lines_seen.add(line)
                    logger.warning(
                        "The @produces strip alters a code span before the planner "
                        "sees it (keep the tag outside the span, or split the marker "
                        "into two adjacent literals): %s",
                        line,
                    )

    def _warn_absence_prescriptions(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> None:
        """Warn about lines that lead a test to pin what a later milestone changes."""
        paths = self._run_milestone_paths(
            plan_entries, starting_number, project_context
        )
        for position, text in _sweep_window(paths, _read_for_sweep):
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
                    "Milestone %d prescribes an absence without the inspection-only "
                    "marker (a test may assert a later method is absent): %s",
                    number,
                    line,
                )
            for line in _scan_scoped_absences(text):
                logger.warning(
                    "Milestone %d verifies a scoped absence (test it behaviourally; a "
                    "source grep breaks when a later milestone uses the name for "
                    "another purpose): %s",
                    number,
                    line,
                )

    def _append_carries(
        self,
        carried: Dict[int, str],
        plan_entries: list,
        starting_number: int,
        project_context: str,
    ) -> int:
        """Append each position's carried text to its file; return how many.

        ``carried`` is keyed by plan position. Any failure removes the whole window.
        """
        paths = self._run_milestone_paths(
            plan_entries, starting_number, project_context
        )
        appended = 0
        try:
            for position, path in enumerate(paths):
                addition = carried.get(position)
                if not addition or not path.exists():
                    continue
                content = path.read_text(encoding="utf-8").rstrip("\n")
                path.write_text(
                    f"{content}\n\n{_CARRY_HEADING}\n\n{_CARRY_PREAMBLE}"
                    f"\n\n{addition}\n",
                    encoding="utf-8",
                )
                appended += 1
        except BaseException:
            for path in paths:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
            raise
        if appended:
            logger.info(
                "Appended the directive's own text to %d milestone file(s) under '%s'.",
                appended,
                _CARRY_HEADING,
            )
        return appended

    def _warn_false_carried_citations(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> Dict[int, List[int]]:
        """Warn about lines citing carried text that is not there."""
        paths = self._run_milestone_paths(
            plan_entries, starting_number, project_context
        )
        flagged: Dict[int, List[int]] = {}
        for position, text in _sweep_window(paths, _read_whole_for_sweep):
            number = starting_number + position
            fence_line = _open_fence_line(_synthesized_part(text))
            if fence_line is not None:
                logger.warning(
                    "Milestone %d has an unterminated code fence at line %d: the "
                    "carried-citation check reads nothing after it",
                    number,
                    fence_line,
                )
            hits = _false_carried_citations(text)
            for line_number, line in hits:
                logger.warning(
                    "Milestone %d cites the carried section for text it does not hold "
                    "(the coding agent never sees it): line %d: %s",
                    number,
                    line_number,
                    line,
                )
            if hits:
                flagged[position] = [line_number for line_number, _ in hits]
        return flagged

    def _warn_negated_phrases(
        self,
        plan_entries: list,
        starting_number: int,
        project_context: str,
        excerpts: dict,
    ) -> Dict[int, List[int]]:
        """Warn where a phrase the directive only negates is stated plainly.

        ``excerpts`` is keyed by plan position.
        """
        paths = self._run_milestone_paths(
            plan_entries, starting_number, project_context
        )
        flagged: Dict[int, List[int]] = {}
        for position, text in _sweep_window(paths, _read_whole_for_sweep):
            hits = _unnegated_phrases(text, excerpts.get(position, ""))
            for line_number, phrase in hits:
                logger.warning(
                    "Milestone %d states un-negated a phrase its directive text states "
                    "only after NOT, NEVER or (not (check the line keeps the "
                    "directive's polarity): line %d: %s",
                    starting_number + position,
                    line_number,
                    phrase,
                )
            if hits:
                flagged[position] = [line_number for line_number, _ in hits]
        return flagged

    def _warn_contradicted_signatures(
        self,
        plan_entries: list,
        starting_number: int,
        project_context: str,
        contract_text: str,
    ) -> Dict[int, List[int]]:
        """Warn where a return type differs from every one the directive states."""
        paths = self._run_milestone_paths(
            plan_entries, starting_number, project_context
        )
        flagged: Dict[int, List[int]] = {}
        for position, text in _sweep_window(paths, _read_whole_for_sweep):
            hits = _contradicted_signatures(text, contract_text)
            for line_number, name, annotation, stated in hits:
                logger.warning(
                    "Milestone %d gives %s a return type the directive text never "
                    "states for it (it states %s): line %d: -> %s",
                    starting_number + position,
                    name,
                    " or ".join(stated),
                    line_number,
                    annotation,
                )
            if hits:
                flagged[position] = [hit[0] for hit in hits]
        return flagged

    def _write_milestone(self, num: int, content: str, project_context: str) -> Path:
        """Write milestone ``num``, its heading stamped with that number."""
        content, stamped = _GENERATED_HEADING_RE.subn(
            f"### Milestone {num}:", content, count=1
        )
        if stamped:
            content = _strip_local_label(content)
        else:
            logger.warning(
                f"No '### Milestone' heading found to normalize in milestone {num}"
            )
        path = Path(project_context) / ".ai" / "milestones" / f"MILESTONE_{num}.md"
        path.write_text(content, encoding="utf-8")
        return path

    def _archive_lse_inputs(
        self,
        plan_entries: list,
        plan_text: str,
        excerpts: dict,
        starting_number: int,
        project_context: str,
    ) -> None:
        """Save the persona, each milestone's prompt and the index of them.

        ``excerpts`` is keyed by plan position. The index accumulates across runs.
        """
        archive_dir = Path(project_context) / ".ai" / "synthesis"
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "SYSTEM.md").write_text(self._persona, encoding="utf-8")

        index_path = archive_dir / "INDEX.md"
        rows: Dict[int, str] = {}
        if index_path.exists():
            for line in index_path.read_text(encoding="utf-8").splitlines():
                if match := _INDEX_ROW_RE.match(line):
                    rows[int(match.group(1))] = line

        for index, entry in enumerate(plan_entries):
            number = starting_number + index
            title, description = entry[1], entry[2]
            contract_excerpt = excerpts.get(index, "")
            _, human_content = self._render_milestone_prompt(
                number,
                title,
                description,
                plan_text,
                contract_excerpt=contract_excerpt,
            )
            prompt_path = archive_dir / f"MILESTONE_{number}.prompt.md"
            prompt_path.write_text(human_content, encoding="utf-8")
            found = _MANIFEST_HEADING_RE.finditer(_mask_code(contract_excerpt))
            sections = (
                ", ".join(dict.fromkeys(match.group(1) for match in found))
                or "\N{EM DASH}"
            )
            rows[number] = (
                f"| {number} | {title} | {self._model} | {len(human_content):,} | "
                f"{len(contract_excerpt):,} | {sections} |"
            )

        table = "\n".join([_INDEX_HEADER, *(rows[number] for number in sorted(rows))])
        index_path.write_text(f"{table}\n", encoding="utf-8")
        logger.info(
            f"LSE synthesis inputs archived: {len(plan_entries)} prompts "
            f"\N{RIGHTWARDS ARROW} {archive_dir}"
        )

    async def _generate_milestone(
        self,
        milestone_num: int,
        title: str,
        description: str,
        plan_text: str,
        contract_excerpt: str = "",
    ) -> Tuple[int, str]:
        """Render one milestone's prompt and return ``(number, generated body)``."""
        prompt = self._render_milestone_prompt(
            milestone_num,
            title,
            description,
            plan_text,
            contract_excerpt=contract_excerpt,
        )
        content = await self._generate_with_retry(prompt, milestone_num)
        return (milestone_num, content)

    async def _run_phase2_generation(
        self,
        plan_entries: list,
        plan_text: str,
        excerpts: dict,
        starting_number: int,
        project_context: str,
    ) -> list:
        """Generate every milestone in parallel and write them all, or none.

        ``excerpts`` is keyed by plan position. A failure removes the run's
        window of files and leaves the archived inputs.
        """
        self._archive_lse_inputs(
            plan_entries, plan_text, excerpts, starting_number, project_context
        )
        tasks = [
            self._generate_milestone(
                starting_number + index,
                entry[1],
                entry[2],
                plan_text,
                contract_excerpt=excerpts.get(index, ""),
            )
            for index, entry in enumerate(plan_entries)
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        try:
            missing: List[int] = []
            errors: List[str] = []
            for index, res in enumerate(results):
                if isinstance(res, tuple) and len(res) == 2:
                    continue
                missing.append(starting_number + index)
                errors.append(
                    f"{type(res).__name__}: {res}"
                    if isinstance(res, BaseException)
                    else f"invalid result shape: {res!r}"
                )
            if missing:
                raise RuntimeError(
                    "Incomplete milestone generation: "
                    f"{len(plan_entries) - len(missing)}/{len(plan_entries)} "
                    f"succeeded. Missing milestones: {missing}. Errors: {errors}"
                )
            for index, (_, content) in enumerate(results):
                self._write_milestone(starting_number + index, content, project_context)
        except BaseException:
            for path in self._run_milestone_paths(
                plan_entries, starting_number, project_context
            ):
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
            raise
        return results

    def _check_phase2_results(
        self,
        results: list,
        plan_entries: list,
        starting_number: int,
        project_context: str,
    ) -> None:
        """Raise unless every file of the run's window is on disk.

        On failure the whole window is removed first.
        """
        expected_numbers = {starting_number + i for i in range(len(plan_entries))}
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        realized_numbers = {
            int(match.group(1))
            for path in milestones_dir.glob("MILESTONE_*.md")
            if (match := _MILESTONE_FILE_RE.match(path.name))
        }
        realized_in_window = {
            num for num in realized_numbers if num in expected_numbers
        }
        if realized_in_window != expected_numbers:
            for path in self._run_milestone_paths(
                plan_entries, starting_number, project_context
            ):
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
            raise RuntimeError(
                "Missing expected milestone files: "
                f"{expected_numbers - realized_in_window}"
            )

    async def execute(self, state: GraphState) -> Dict[str, Any]:
        """Synthesize the directive's milestone files and return their paths.

        Raises ``ValueError`` for a missing input. ``state`` is not written to.
        """
        for key in ("directive", "project_context"):
            if not state.get(key):
                raise ValueError(f"LSEAgent.execute requires state['{key}']")
        directive_path = self._directive_path(state)
        project_context = state["project_context"]

        record = _WarningsRecord(project_context, directive_path.name)
        logger.addFilter(record)
        try:
            contract_text, golden_text, plan_text = (
                await self._derive_stage65_sidecars(state)
            )
            plan_entries = _parse_plan(plan_text)
            # Here, on the golden ordinals: _finalize_plan renumbers them.
            _assert_unique_ordinals(plan_entries)
            scope_map = self._compute_scope_map(
                plan_entries, contract_text, golden_text
            )
            excerpts = self._slice_to_excerpts(scope_map, contract_text)
            # From golden ordinal to plan position, while entry[0] is still golden.
            excerpts = {
                index: excerpts.get(entry[0], "")
                for index, entry in enumerate(plan_entries)
            }
            if scope_map:
                dark_sections = _dark_sections(scope_map, contract_text, golden_text)
                if dark_sections:
                    logger.warning(
                        f"contract sections in no milestone slice: {dark_sections} "
                        "\N{EM DASH} prescription the LSE will never see"
                    )
            self._warn_strip_casualties(plan_text, contract_text)
            appendices = _carry_appendices(golden_text, contract_text)
            carried = {
                i: appendices.get(entry[0], "")
                for i, entry in enumerate(plan_entries)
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
            self._warn_false_carried_citations(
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
