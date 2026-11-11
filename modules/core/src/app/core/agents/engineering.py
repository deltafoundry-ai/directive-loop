"""Lead Systems Engineer agent: LLM configuration, persona loading and plan utilities."""
import asyncio
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

import httpx

import app.core.llm_factory as llm_factory
from app.core.config_loader import get_default_gemini_model
from app.core.state import GraphState
from app.core.utils import resolve_blueprints_dir, strip_markdown_fences

logger = logging.getLogger(__name__)

_PROVIDER = "google"
_MAX_OUTPUT_TOKENS = 65536
_LSE_PERSONA_FILENAME = "LEAD_SYSTEMS_ENGINEER.md"
_PLANNING_FORMAT_OVERRIDE = (
    "For this planning step ONLY, output a brief numbered list. "
    "Do NOT generate full milestone specifications."
)
_PLAN_ORDINAL_RE = re.compile(r"^(\d+)\.\s+(.*)$")
_BOLD_RE = re.compile(r'\*\*(.+?)\*\*')

_TITLE_SCOPE_SEPARATOR_RE = re.compile(r"(?:[—–]|:\s)")

_SD_CLASS_RE = re.compile(r"^SD_\d+")

_MILESTONE_FILE_RE = re.compile(r"^MILESTONE_(\d+)\.md$")

_PRECEDENCE_RULE = "Precedence Rule: When Plan Context and Contract disagree on a prescription, follow the Contract."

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

# Split into adjacent literals on purpose: written joined, a directive tag-strip pass cuts them.
_PRODUCES_TAG_RE = re.compile(r"`?@" r"produces:\s*[^\s`]+`?[ \t]?")
_WRAPPED_PRODUCES_TAG_RE = re.compile(
    r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?"
)
_EMPTY_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)?\s*$")

_COVERAGE_MAP_RE = re.compile(r"\(Covers Contract\s+([^)]+)\)")
_GOLDEN_BULLET_RE = re.compile(r"^(\d+)\.\s")
_GLOBAL_SECTIONS_RE = re.compile(r"^\*\*Global sections:\*\*\s*(.+)$", re.MULTILINE)
_SECTION_SEPARATOR_RE = re.compile(r"[+,]")
_RANGE_DASH_RE = re.compile(r"[-–—]")
_SECTION_ID_RE = re.compile(r"\d+(?:\.\d+)*")
_SECTION_TOKEN_RE = re.compile(r"§?\d+(?:\.\d+)*")

_FENCE_RE = re.compile(r"^\s*`{3,}")
_INLINE_CODE_RE = re.compile(r"(`+)([^`]*)\1")
_CONTRACT_HEADING_RE = re.compile(r"^(#{2,4})\s+(\d+(?:\.\d+)*)", re.MULTILINE)

_GATE_SECTIONS_RE = re.compile(r"^\*\*Gate sections:\*\*\s*(.+)$", re.MULTILINE)

_INDEX_ROW_RE = re.compile(r"^\| (\d+) \|")
_MANIFEST_HEADING_RE = re.compile(r"^#{2,4}\s+(\d+(?:\.\d+)*[a-z]?)", re.MULTILINE)
_INDEX_HEADER = (
    "| N | title | model | prompt bytes | excerpt bytes | sections in slice |\n"
    "|---|---|---|---|---|---|\n"
)

_GENERATED_HEADING_RE = re.compile(r"^###\s+Milestone\b[^\n:]*:?", re.MULTILINE)
_LOCAL_LABEL_LEAD_RE = re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+(?=\S)")
_LOCAL_LABEL_TAIL_RE = re.compile(r"(?<=\S)[ \t]*\(M\d+\)[ \t]*$")

_NO_COVERAGE_MAPS_WARNING = (
    "Stage 6.5: a contract is present but the golden path carries no "
    "'(Covers Contract ...)' coverage maps; falling back to the pre-Stage-6.5 shape "
    "and injecting no contract excerpt. An unscoped whole-contract blob is not a "
    "substitute for a scoped one — add coverage maps to the golden path to enable scoping."
)

_COMPLETE_LINE_ENDINGS = (".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|")
_MILESTONE_TRUNCATION_REMEDY = (
    "re-roll; if it truncates again the section is over-capacity and must be split"
)
_MILESTONE_GEN_ATTEMPTS = 3
_TRANSPORT_ERRORS = (httpx.TransportError, ConnectionError, TimeoutError)


class _NoRetryError(RuntimeError):
    """A non-recoverable generation failure that must bypass the retry loop."""


def _load_lse_persona() -> str:
    """Return the LSE persona text; raise RuntimeError naming the path when it is absent."""
    persona_path = resolve_blueprints_dir() / "personas" / _LSE_PERSONA_FILENAME
    if not persona_path.is_file():
        raise RuntimeError(f"LSE persona file not found: {persona_path}")
    return persona_path.read_text(encoding="utf-8")


def _normalize_section_id(token: str) -> str:
    """Strip a leading ``§`` and surrounding whitespace so ``§4.7.1`` equals ``4.7.1``."""
    return token.strip().lstrip("§").strip()


def _mask_code(text: str) -> str:
    """Return a length- and offset-preserving copy of ``text`` with code blanked.

    Fenced blocks (including the fence lines; an unterminated fence masks to the
    end) and inline code spans become spaces; newline characters are kept.
    """
    masked_lines: List[str] = []
    in_fence = False
    for line in text.split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            masked_lines.append(" " * len(line))
        elif in_fence:
            masked_lines.append(" " * len(line))
        else:
            masked_lines.append(
                _INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), line)
            )
    return "\n".join(masked_lines)


def _expand_section_chunk(chunk: str) -> List[str]:
    """Turn one ``[+,]``-separated chunk into section IDs, expanding dash ranges."""
    if _RANGE_DASH_RE.search(chunk) is None:
        return [_normalize_section_id(t) for t in _SECTION_TOKEN_RE.findall(chunk)]

    parts = [p for p in _RANGE_DASH_RE.split(chunk) if p.strip()]
    normalized = [_normalize_section_id(p) for p in parts]
    if len(normalized) != 2:
        return normalized
    start_id, end_id = normalized
    if not (_SECTION_ID_RE.fullmatch(start_id) and _SECTION_ID_RE.fullmatch(end_id)):
        return normalized

    start_parts = start_id.split(".")
    end_parts = end_id.split(".")
    start_head, end_head = start_parts[:-1], end_parts[:-1]
    if end_head and end_head != start_head:
        return normalized
    start_tail, end_tail = int(start_parts[-1]), int(end_parts[-1])
    if end_tail < start_tail:
        return normalized
    prefix = ".".join(start_head)
    return [
        f"{prefix}.{n}" if prefix else str(n)
        for n in range(start_tail, end_tail + 1)
    ]


def _parse_section_payload(payload: str) -> List[str]:
    """Split a section payload on ``[+,]`` and expand every chunk into section IDs."""
    ids: List[str] = []
    for chunk in _SECTION_SEPARATOR_RE.split(payload):
        if chunk.strip():
            ids.extend(_expand_section_chunk(chunk))
    return ids


def _extract_golden_path(directive_text: str) -> str | None:
    """Return the Golden Path body of the Distilled Wisdom section, or None."""
    wisdom = re.search(r"## Distilled Wisdom[^\n]*\n", directive_text)
    if wisdom is None:
        return None
    section = directive_text[wisdom.end() - 1:]
    next_h2 = section.find("\n## ")
    if next_h2 != -1:
        section = section[:next_h2]
    golden = re.search(r"### Golden Path[^\n]*\n", section)
    if golden is None:
        return None
    body = section[golden.end() - 1:]
    next_heading = re.search(r"\n#{1,3} ", body)
    if next_heading is not None:
        body = body[:next_heading.start()]
    return body.strip() or None


def _parse_plan(plan_text: str) -> List[Tuple[int, str, str]]:
    """Parse a numbered plan into ``(ordinal, title, scope)`` tuples."""
    entries: List[Tuple[int, str, str]] = []
    for raw_line in plan_text.splitlines():
        if raw_line[:1].isspace():
            continue
        line = re.sub(r"^[-*]\s+", "", raw_line.strip())
        match = _PLAN_ORDINAL_RE.match(line)
        if match is None:
            continue
        ordinal = int(match.group(1))
        rest = _BOLD_RE.sub(r'\1', match.group(2))
        parts = _TITLE_SCOPE_SEPARATOR_RE.split(rest, maxsplit=1)
        if len(parts) == 1:
            entries.append((ordinal, rest.strip(), ""))
        else:
            entries.append((ordinal, parts[0].strip(), parts[1].strip()))
    return entries


def _strip_produces_tags(text: str) -> str:
    """Remove ``@produces:`` routing tags (single-line and line-wrapped); keep ``@incident:``."""
    if "@" "produces" not in text:
        return text
    text = _WRAPPED_PRODUCES_TAG_RE.sub("\n", text)
    kept: List[str] = []
    for line in text.splitlines():
        if "@" "produces" in line:
            line = _PRODUCES_TAG_RE.sub("", line).rstrip()
            if _EMPTY_LIST_ITEM_RE.match(line):
                continue
        kept.append(line)
    result = "\n".join(kept)
    if text.endswith("\n"):
        result += "\n"
    return result


# --- Step 6c: strip-survival sweep -------------------------------------------------------------

_REGEX_LITERAL_RE = re.compile(r"""re\.compile\(\s*r?(?:"[^"\n]*"|'[^'\n]*')""")
_CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")


def _strip_casualties(text: str) -> List[str]:
    """Return the regex literals in ``text`` that ``_strip_produces_tags`` would alter."""
    if "@" "produces" not in text:
        return []
    stripped = _strip_produces_tags(text)
    return [m.group(0) for m in _REGEX_LITERAL_RE.finditer(text) if m.group(0) not in stripped]


def _span_casualties(text: str) -> List[str]:
    """Return each marker line whose code span holds a tag without being exactly one."""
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


# --- Step 9a: absence prescriptions and placeholder pins ---------------------------------------

_ABSENCE_AC_RE = re.compile(r"(?i)(?:\bcontains?\s+no\b[^\n]{0,40}\b(?:stubs?|declarations?)\b|\bdoes\s+not\s+(?:declare|define)\b[^\n]{0,20}`|\bno\b[^\n]{0,40}\b(?:method|stub)\b[^\n]{0,30}\b(?:is|are)\s+declared\b|\bdoes\s+not\s+contain\b[^\n]{0,40}\bstubs?\b)")
_NO_STUB_CLAUSE_RE = re.compile(r"(?i)\b(?:do\s+not|must\s+not)\b[^\n]{0,40}?\b(?:declare|stub)\b[^\n]{0,80}?`(?:_[A-Za-z]\w*|execute)(?:\(\))?`")
_ABSENCE_GUARD_RE = re.compile(r"(?i)inspection-only|no test asserts absence|do not assert (?:the )?absence|verified by (?:code |review )?inspection|\bdo\s+not\b[^\n]{0,40}\bassert\w*\b[^\n]{0,100}\bare\s+absent\b")
_PLACEHOLDER_PIN_RE = re.compile(r"(?i)\b(?:asserts?|pytest\.raises)\b[^\n]{0,120}\bNotImplementedError\b")
_PLACEHOLDER_SCAN_GUARD_RE = re.compile(r"(?i)\bno\b[^\n]{0,80}\bplaceholder\b|no_placeholder")
_SCOPED_ABSENCE_RE = re.compile(r"(?i)\bverify\s+no\b[^\n]{0,160}\bfor\s+\w")
_BEHAVIOURAL_GUARD_RE = re.compile(r"(?i)\bbehaviou?ral(?:ly)?\b|\bdecoy\b")


def _scan_absence_prescriptions(text: str) -> List[str]:
    """Return unguarded R1 lines, then (only when no guard appears anywhere) the first R2 line."""
    lines = text.split("\n")
    hits = [
        line for line in lines
        if _ABSENCE_AC_RE.search(line) and not _ABSENCE_GUARD_RE.search(line)
    ]
    if not _ABSENCE_GUARD_RE.search(text):
        for line in lines:
            if _NO_STUB_CLAUSE_RE.search(line):
                hits.append(line)
                break
    return hits


def _scan_placeholder_pins(text: str) -> List[str]:
    """Return each line pinning a test to ``NotImplementedError`` without the scan guard."""
    return [
        line for line in text.split("\n")
        if _PLACEHOLDER_PIN_RE.search(line) and not _PLACEHOLDER_SCAN_GUARD_RE.search(line)
    ]


def _scan_scoped_absences(text: str) -> List[str]:
    """Return each ``verify no ... for X`` line that is not phrased behaviourally."""
    return [
        line for line in text.split("\n")
        if _SCOPED_ABSENCE_RE.search(line) and not _BEHAVIOURAL_GUARD_RE.search(line)
    ]


# --- Step 9b: golden must-carry survival -------------------------------------------------------

_GOLDEN_TEST_NAME_RE = re.compile(r"`(?:Test\w+::)?(test_\w+)`")
_NOT_A_CARRY_RE = re.compile(r"(?i)\b(?:do\s+not|must\s+not|never)\s+(?:write|re-?declare|re-?define)\s+(?:the\s+)?`?$")


def _carries_test_name(text: str, name: str) -> bool:
    """True when ``name`` appears whole-word in ``text`` outside a "do not write" clause."""
    for match in re.finditer(rf"\b{re.escape(name)}\b", text):
        preceding = text[max(0, match.start() - 40):match.start()]
        if not _NOT_A_CARRY_RE.search(preceding):
            return True
    return False


def _golden_bullet_lines(golden_text: str) -> List[Tuple[int, List[str]]]:
    """Split a golden into ``(ordinal, lines)`` bullets: opening line plus every body line."""
    bullets: List[Tuple[int, List[str]]] = []
    current: List[str] | None = None
    for line in golden_text.split("\n"):
        opening = _GOLDEN_BULLET_RE.match(line)
        if opening is not None:
            current = [line]
            bullets.append((int(opening.group(1)), current))
        elif line.startswith("#") or line.startswith("**["):
            current = None
        elif current is not None:
            current.append(line)
    return bullets


def _golden_must_carry_tests(golden_text: str) -> Dict[int, List[str]]:
    """Map each golden bullet ordinal to the bare test names it cites; the last bullet naming one owns it."""
    owner: Dict[str, int] = {}
    cited: List[Tuple[int, List[str]]] = []
    for ordinal, lines in _golden_bullet_lines(golden_text):
        names: List[str] = []
        for line in lines:
            for name in _GOLDEN_TEST_NAME_RE.findall(line):
                if name not in names:
                    names.append(name)
                owner[name] = ordinal
        cited.append((ordinal, names))
    result: Dict[int, List[str]] = {}
    for ordinal, names in cited:
        kept = [n for n in names if owner[n] == ordinal]
        if kept:
            merged = result.setdefault(ordinal, [])
            merged.extend(n for n in kept if n not in merged)
    return result


def _read_window_file(path: Path) -> str | None:
    """Guarded read for the warning sweeps: the synthesized part of ``path``, or None to skip it."""
    try:
        if not path.exists():
            return None
        return _synthesized_part(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Could not read %s for the warning sweep: %s", path, exc)
        return None


# --- Carried text (§4.3.4.7) -------------------------------------------------------------------

_CARRY_HEADING = "## Carried from the directive"
_CARRY_PREAMBLE = "The text below is the directive's own, copied verbatim. Where it and the specification above differ, the text below governs."
_CARRY_LINE_RE = re.compile(r"^[ \t]*\*Carry:\*[ \t]*(.+?)[ \t]*$")
_CARRY_REF_RE = re.compile(r"^§(\d+(?:\.\d+)*)(?:\s+\[([^\]]+)\])?\s+(\S.*)$")
_CARRY_ITEM_RE = re.compile(r"^(\()?(\d+)(?(1)\))$")
_ITEM_MARKER_RE = re.compile(r"^([ \t]*)(?:(\d+)\.|\((\d+)\))[ \t]")
_GROUP_LEAD_RE = re.compile(r"^[-*][ \t]+\*\*(.+?)\*\*")
_LIST_BREAK_RE = re.compile(r"^[ \t]*(?:#|[-*+][ \t]|\d+\.[ \t]|\(\d+\)[ \t])")
_HISTORY_LABEL_RE = re.compile(r"[ \t]*\((?i:amendments?) #[^()\n]*\)")
_HEADING_LINE_RE = re.compile(r"^(#{1,6})\s")


def _synthesized_part(text: str) -> str:
    """Return ``text`` without a carried-text appendix."""
    return text.split(f"\n{_CARRY_HEADING}\n", 1)[0]


def _golden_bullets(golden_text: str) -> Dict[int, str]:
    """Map each golden bullet ordinal to its full text (opening line and body)."""
    result: Dict[int, str] = {}
    for ordinal, lines in _golden_bullet_lines(golden_text):
        result[ordinal] = "\n".join(lines).strip("\n")
    return result


def _contract_section(contract_text: str, section: str) -> str | None:
    """Return the body of contract section ``section`` (heading excluded), or None."""
    lines = contract_text.split("\n")
    masked = _mask_code(contract_text).split("\n")
    for index, masked_line in enumerate(masked):
        heading = _CONTRACT_HEADING_RE.match(masked_line)
        if heading is None or heading.group(2) != section:
            continue
        level = len(heading.group(1))
        end = len(lines)
        for later in range(index + 1, len(lines)):
            other = _HEADING_LINE_RE.match(masked[later])
            if other is not None and len(other.group(1)) <= level:
                end = later
                break
        return "\n".join(lines[index + 1:end])
    return None


def _contract_group(section_text: str, label: str) -> List[str]:
    """Return the lines of the one bold-led group whose lead starts with ``label``."""
    label_re = re.compile(rf"{re.escape(label)}(?![\w-])")
    lines = section_text.split("\n")
    starts = []
    for index, line in enumerate(lines):
        lead = _GROUP_LEAD_RE.match(line)
        if lead is not None and label_re.match(lead.group(1)):
            starts.append(index)
    if len(starts) != 1:
        raise ValueError(f"{len(starts)} groups led by [{label}], not one")
    group = [lines[starts[0]]]
    for line in lines[starts[0] + 1:]:
        if line.strip() and not line[:1].isspace():
            break
        group.append(line)
    return group


def _parse_carry_items(spec: str) -> Tuple[List[int], bool]:
    """Parse ``3, 1-2`` / ``(2)-(3)`` into item numbers and whether they are parenthesized."""
    numbers: List[int] = []
    styles: set[bool] = set()
    for raw_part in spec.split(","):
        part = raw_part.strip()
        bounds = _RANGE_DASH_RE.split(part)
        matches = [_CARRY_ITEM_RE.fullmatch(b.strip()) for b in bounds]
        if len(bounds) > 2 or any(m is None for m in matches):
            raise ValueError(f"{part!r} is not an item number or range")
        for m in matches:
            styles.add(m.group(1) is not None)
        if len(styles) > 1:
            raise ValueError("it mixes (n) and n items")
        low, high = int(matches[0].group(2)), int(matches[-1].group(2))
        if high < low:
            raise ValueError(f"{part!r} runs backwards")
        numbers.extend(range(low, high + 1))
    return numbers, styles == {True}


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _carry_items(
    block: List[str] | str, parenthesized: bool
) -> Tuple[List[str], Dict[int, str], set[int]]:
    """Split ``block`` into its lead lines, numbered items and the set of lazy items."""
    lines = block.split("\n") if isinstance(block, str) else list(block)
    group = 3 if parenthesized else 2
    markers: List[Tuple[int, int, int]] = []
    for index, line in enumerate(lines):
        match = _ITEM_MARKER_RE.match(line)
        if match is not None and match.group(group) is not None:
            markers.append((index, len(match.group(1)), int(match.group(group))))
    if not markers:
        return lines, {}, set()
    depth = min(indent for _, indent, _ in markers)
    openings = [(index, number) for index, indent, number in markers if indent == depth]
    items: Dict[int, str] = {}
    lazy: set[int] = set()
    for start, number in openings:
        stop = len(lines)
        for index in range(start + 1, len(lines)):
            line = lines[index]
            if line.strip() and _indent_of(line) <= depth:
                stop = index
                break
        if number in items:
            continue
        items[number] = "\n".join(lines[start:stop]).rstrip()
        if (
            stop < len(lines)
            and lines[stop - 1].strip()
            and _LIST_BREAK_RE.match(lines[stop]) is None
        ):
            lazy.add(number)
    return lines[:openings[0][0]], items, lazy


def _resolve_carry_ref(
    ref: str, contract_text: str
) -> Tuple[str, List[Tuple[int, int, bool]]]:
    """Resolve one ``§<section> [<group>] <items>`` reference into carried text and item facts."""
    match = _CARRY_REF_RE.match(ref)
    if match is None:
        raise ValueError("it is not of the form §<section> [<group>] <items>")
    section, label, item_spec = match.group(1), match.group(2), match.group(3)
    section_text = _contract_section(contract_text, section)
    if section_text is None:
        raise ValueError(f"the contract has no §{section}")
    block: List[str] | str = _contract_group(section_text, label) if label else section_text
    numbers, parenthesized = _parse_carry_items(item_spec)
    lead, items, lazy = _carry_items(block, parenthesized)
    ordered = list(dict.fromkeys(numbers))
    missing = [n for n in ordered if n not in items]
    if missing:
        raise ValueError(f"no item {', '.join(str(n) for n in missing)} there")
    parts = [f"*From the contract: {ref}*"]
    lead_text = "\n".join(lead).rstrip()
    if label and lead_text.strip():
        parts.append(lead_text)
    parts.append("\n".join(items[n] for n in ordered))
    facts = [(n, items[n].count("\n") + 1, n in lazy) for n in ordered]
    return "\n\n".join(parts), facts


def _carry_resolutions(
    golden_text: str, contract_text: str
) -> Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]]:
    """Map each golden bullet ordinal to its resolved ``(ref, text, items)`` carries."""
    result: Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]] = {}
    for ordinal, bullet in _golden_bullets(golden_text).items():
        resolved: List[Tuple[str, str, List[Tuple[int, int, bool]]]] = []
        for line in bullet.split("\n"):
            carry = _CARRY_LINE_RE.match(line)
            if carry is None:
                continue
            for raw_ref in carry.group(1).split(";"):
                ref = raw_ref.strip()
                if not ref:
                    continue
                try:
                    text, items = _resolve_carry_ref(ref, contract_text)
                except ValueError as exc:
                    raise RuntimeError(
                        f"Golden bullet {ordinal} carries an unresolvable reference {ref!r}: {exc}."
                    ) from None
                resolved.append((ref, text, items))
        result[ordinal] = resolved
    return result


def _carry_appendices(golden_text: str, contract_text: str) -> Dict[int, str]:
    """Map each golden bullet ordinal to the text appended under the carried heading."""
    bullets = _golden_bullets(golden_text)
    appendices: Dict[int, str] = {}
    for ordinal, resolved in _carry_resolutions(golden_text, contract_text).items():
        joined = "\n\n".join([bullets[ordinal], *(text for _, text, _ in resolved)])
        appendices[ordinal] = _HISTORY_LABEL_RE.sub("", _strip_produces_tags(joined))
    return appendices


def _strip_local_label(content: str) -> str:
    """Strip a milestone-local ``Mn`` label from the first generated heading's title."""
    match = _GENERATED_HEADING_RE.search(content)
    if match is None:
        return content
    line_end = content.find("\n", match.end())
    if line_end == -1:
        line_end = len(content)
    title = content[match.end():line_end]
    title = _LOCAL_LABEL_LEAD_RE.sub(" ", title, count=1)
    title = _LOCAL_LABEL_TAIL_RE.sub("", title, count=1)
    return content[:match.end()] + title + content[line_end:]


class LSEAgent:
    """Lead Systems Engineer agent."""

    def __init__(self, llm_config: Dict[str, Any] | None = None) -> None:
        # llm_config is reserved for future override and currently unused.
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

    async def _derive_stage65_sidecars(self, state: dict) -> tuple[str, str, str]:
        """Resolve ``(contract_text, golden_text, plan_text)`` via the Tier 3/4/5 ladder."""
        directive_text = state["directive"]
        directive_path = Path(state.get("metadata", {}).get("directive_path", ""))
        golden_path_file = directive_path.with_suffix(".golden.md")
        contract_path = directive_path.with_suffix(".contract.md")

        contract_text = ""
        if contract_path.exists():
            contract_text = contract_path.read_text(encoding="utf-8")
            logger.info("Stage 6.5: loaded contract sidecar %s.", contract_path)

        golden_exists = golden_path_file.exists()
        if _SD_CLASS_RE.match(directive_path.stem) is not None and not golden_exists:
            raise RuntimeError(
                f"SD-class directive {directive_path.stem} has no "
                f"{directive_path.stem}.golden.md sidecar; the golden path must be "
                "authored at the Phoenix Architect close packet before planning."
            )

        if golden_exists:
            logger.info(
                "Stage 6.5 Tier 3: routing on golden path sidecar %s.", golden_path_file
            )
            golden_text = golden_path_file.read_text(encoding="utf-8")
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
        self,
        plan_entries: Any,
        contract_text: str,
        golden_text: str,
    ) -> Dict[int, List[str]]:
        """Map each golden bullet ordinal to its in-scope section IDs (globals first)."""
        if not contract_text.strip():
            return {}
        if _COVERAGE_MAP_RE.search(golden_text) is None:
            logger.warning(_NO_COVERAGE_MAPS_WARNING)
            return {}

        global_match = _GLOBAL_SECTIONS_RE.search(golden_text)
        if global_match is None:
            raise RuntimeError(
                "Stage 6.5: the golden path carries '(Covers Contract ...)' coverage "
                "maps but no '**Global sections:**' header; scoping cannot proceed."
            )
        global_sections = _parse_section_payload(global_match.group(1))

        mapped: Dict[int, List[str]] = {}
        current: int | None = None
        for line in golden_text.splitlines():
            if not line[:1].isspace():
                bullet = _GOLDEN_BULLET_RE.match(line)
                if bullet is not None:
                    current = int(bullet.group(1))
            if current is None:
                continue
            for marker in _COVERAGE_MAP_RE.finditer(line):
                mapped.setdefault(current, []).extend(
                    _parse_section_payload(marker.group(1))
                )

        scope_map: Dict[int, List[str]] = {}
        for ordinal, sections in mapped.items():
            scope_map[ordinal] = list(dict.fromkeys(global_sections + sections))

        plan_ordinals: List[int] = []
        for entry in plan_entries or []:
            try:
                plan_ordinals.append(int(entry[0]))
            except (TypeError, ValueError, IndexError, KeyError):
                continue
        uncovered = [o for o in plan_ordinals if o not in scope_map]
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
        """Slice ``contract_text`` into one scoped excerpt per scope-map ordinal."""
        masked = _mask_code(contract_text)
        headings = [
            (m.start(), len(m.group(1)), m.group(2))
            for m in _CONTRACT_HEADING_RE.finditer(masked)
        ]
        index: Dict[str, List[int]] = {}
        for position, (_start, _level, section_id) in enumerate(headings):
            index.setdefault(section_id, []).append(position)

        def full_span(position: int) -> Tuple[int, int]:
            start, level, _ = headings[position]
            for later_start, later_level, _ in headings[position + 1:]:
                if later_level <= level:
                    return start, later_start
            return start, len(contract_text)

        def intro_span(position: int) -> Tuple[int, int]:
            start = headings[position][0]
            if position + 1 < len(headings):
                return start, headings[position + 1][0]
            return start, len(contract_text)

        excerpts: Dict[int, str] = {}
        for ordinal, tokens in scope_map.items():
            listed: List[str] = []
            for token in tokens:
                section_id = _normalize_section_id(token)
                if not section_id or section_id not in index:
                    raise RuntimeError(
                        f"Stage 6.5: scope-map token {token!r} for milestone "
                        f"{ordinal} resolves to no contract heading."
                    )
                listed.append(section_id)

            spans: List[Tuple[int, int]] = []
            for section_id in listed:
                for position in index[section_id]:
                    spans.append(full_span(position))
                parts = section_id.split(".")
                for depth in range(1, len(parts)):
                    ancestor = ".".join(parts[:depth])
                    if ancestor in listed:
                        continue
                    for position in index.get(ancestor, []):
                        spans.append(intro_span(position))

            merged: List[List[int]] = []
            for start, end in sorted(spans):
                if merged and start <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], end)
                else:
                    merged.append([start, end])
            chunks = [contract_text[s:e].strip("\n") for s, e in merged]
            excerpts[ordinal] = "\n\n".join(chunks)

        logger.info(
            "Stage 6.5: sliced %d scoped contract excerpt(s) from a %d-heading contract.",
            len(excerpts),
            len(index),
        )
        return excerpts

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

    def _finalize_plan(self, plan_entries, plan_text, project_context, directive_path) -> int:
        """Renumber ``plan_entries`` in place past existing milestones, persist the plan, return the start."""
        if not plan_entries:
            raise RuntimeError(
                "Milestone plan parsing produced zero entries. Plan text may not match "
                f"expected format. Raw plan text: {plan_text[:500]}"
            )

        milestones_dir = Path(project_context) / ".ai" / "milestones"
        existing_nums: set[int] = set()
        if milestones_dir.is_dir():
            for path in milestones_dir.glob("MILESTONE_*.md"):
                match = _MILESTONE_FILE_RE.match(path.name)
                if match:
                    existing_nums.add(int(match.group(1)))
        starting_number = max(existing_nums) + 1 if existing_nums else 1

        for index, entry in enumerate(plan_entries):
            plan_entries[index] = (starting_number + index, *tuple(entry)[1:])

        milestones_dir.mkdir(parents=True, exist_ok=True)
        plan_file = milestones_dir / f"MILESTONE_PLAN_{Path(directive_path).stem}.md"
        plan_file.write_text(plan_text, encoding="utf-8")

        logger.info(
            "Finalized a %d-milestone plan renumbered from %d; wrote the plan to %s.",
            len(plan_entries),
            starting_number,
            plan_file,
        )
        return starting_number

    def _raise_if_output_budget_exhausted(self, milestone_num: int, result: Any) -> None:
        """Raise ``_NoRetryError`` when the model hit the output-token ceiling."""
        finish_reason = result.finish_reason.upper()
        if finish_reason not in ("MAX_TOKENS", "LENGTH"):
            return
        out = result.output_tokens
        reasoning = result.reasoning_tokens
        raise _NoRetryError(
            f"Milestone {milestone_num} generation exhausted the output budget "
            f"(finish_reason={finish_reason}): {out} output tokens = {reasoning} reasoning "
            f"+ {out - reasoning} content, against max_output_tokens={_MAX_OUTPUT_TOKENS}"
        )

    def _raise_if_milestone_incomplete(self, milestone_num: int, content: str) -> None:
        """Raise ``RuntimeError`` naming every structural problem in ``content``."""
        problems: list[str] = []
        if "Acceptance Criteria" not in content:
            problems.append("no 'Acceptance Criteria' section")
        if "Verification" not in content:
            problems.append("no 'Verification' section")
        non_empty = [line.rstrip() for line in content.splitlines() if line.strip()]
        last_line = non_empty[-1] if non_empty else ""
        if last_line == "" or not last_line.endswith(_COMPLETE_LINE_ENDINGS):
            problems.append(f"last line ends mid-line: {last_line[-60:]!r}")
        if len(non_empty) == 1:
            problems.append("entire body is a single line (a container repr?)")
        if problems:
            raise RuntimeError(
                f"Milestone {milestone_num} generation is structurally incomplete "
                f"({'; '.join(problems)}). Remedy: {_MILESTONE_TRUNCATION_REMEDY}."
            )

    async def _generate_with_retry(self, prompt: Tuple[str, str], milestone_num: int) -> str:
        """Generate one milestone, returning validated content; retry flakes and transport errors."""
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
                last_error = exc
                logger.warning(
                    "Milestone %d generation attempt %d of %d failed: %s",
                    milestone_num,
                    attempt,
                    _MILESTONE_GEN_ATTEMPTS,
                    exc,
                )
        raise RuntimeError(
            f"Milestone {milestone_num} generation failed on all {_MILESTONE_GEN_ATTEMPTS} "
            f"attempts. Last error: {last_error}"
        )

    def _run_milestone_paths(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> List[Path]:
        """Return the unresolved milestone file path of every plan position in the run window."""
        return [
            Path(project_context) / ".ai" / "milestones" / f"MILESTONE_{starting_number + i}.md"
            for i in range(len(plan_entries))
        ]

    def _warn_strip_casualties(self, plan_text: str, contract_text: str) -> None:
        """Warn once per distinct regex literal / code-span line the tag strip would alter."""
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
        """Warn about absence prescriptions, placeholder pins and scoped absences; never raises."""
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for i, path in enumerate(paths):
            text = _read_window_file(path)
            if text is None:
                continue
            number = starting_number + i
            for line in _scan_placeholder_pins(text):
                logger.warning(
                    "Milestone %d pins a placeholder body to NotImplementedError (the milestone "
                    "that fills it in will break the test): %s",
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

    def _warn_dropped_must_carries(
        self,
        must_carries: Dict[int, List[str]],
        plan_entries: list,
        starting_number: int,
        project_context: str,
    ) -> Dict[int, List[str]]:
        """Warn about golden must-carry test names missing from the milestones; return them by position."""
        dropped: Dict[int, List[str]] = {}
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for i, path in enumerate(paths):
            text = _read_window_file(path)
            if text is None:
                continue
            for name in must_carries.get(i, []):
                if _carries_test_name(text, name):
                    continue
                logger.warning(
                    "Milestone %d drops a test its golden bullet names (a must-carry the "
                    "planner did not keep): %s",
                    starting_number + i,
                    name,
                )
                dropped.setdefault(i, []).append(name)
        return dropped

    def _append_carries(
        self,
        carried: Dict[int, str],
        plan_entries: list,
        starting_number: int,
        project_context: str,
    ) -> int:
        """Append the carried text to each window file that has some; unlink the window on any failure."""
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        appended = 0
        try:
            for i, path in enumerate(paths):
                text = carried.get(i)
                if not text or not path.exists():
                    continue
                content = path.read_text(encoding="utf-8").rstrip("\n")
                path.write_text(
                    f"{content}\n\n{_CARRY_HEADING}\n\n{_CARRY_PREAMBLE}\n\n{text}\n",
                    encoding="utf-8",
                )
                appended += 1
        except BaseException:
            for path in paths:
                path.unlink(missing_ok=True)
            raise
        if appended > 0:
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
        """Render one milestone prompt and generate its content."""
        prompt = self._render_milestone_prompt(
            milestone_num, title, description, plan_text, contract_excerpt=contract_excerpt
        )
        content = await self._generate_with_retry(prompt, milestone_num)
        return (milestone_num, content)

    def _archive_lse_inputs(
        self, plan_entries, plan_text, excerpts, starting_number, project_context
    ):
        """Archive the persona, each milestone prompt and the INDEX manifest under ``.ai/synthesis``."""
        archive_dir = Path(project_context) / ".ai" / "synthesis"
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "SYSTEM.md").write_text(self._persona, encoding="utf-8")

        index_path = archive_dir / "INDEX.md"
        rows: Dict[int, str] = {}
        if index_path.exists():
            for line in index_path.read_text(encoding="utf-8").splitlines():
                row = _INDEX_ROW_RE.match(line)
                if row is not None:
                    rows[int(row.group(1))] = line

        for index, (_num, title, description) in enumerate(plan_entries):
            file_num = starting_number + index
            excerpt = excerpts.get(index, "")
            _system, human = self._render_milestone_prompt(
                file_num, title, description, plan_text, contract_excerpt=excerpt
            )
            (archive_dir / f"MILESTONE_{file_num}.prompt.md").write_text(human, encoding="utf-8")
            section_ids = list(
                dict.fromkeys(
                    m.group(1) for m in _MANIFEST_HEADING_RE.finditer(_mask_code(excerpt))
                )
            )
            sections = ", ".join(section_ids) if section_ids else "—"
            rows[file_num] = (
                f"| {file_num} | {title} | {self._model} | {len(human):,} | "
                f"{len(excerpt):,} | {sections} |"
            )

        index_path.write_text(
            _INDEX_HEADER + "".join(f"{rows[n]}\n" for n in sorted(rows)), encoding="utf-8"
        )
        logger.info(
            "LSE synthesis inputs archived: %d prompts → %s", len(plan_entries), archive_dir
        )

    def _write_milestone(self, num: int, content: str, project_context: str | Path) -> Path:
        """Write one milestone file, stamping its heading with ``num``."""
        path = Path(project_context) / ".ai" / "milestones" / f"MILESTONE_{num}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        content, count = _GENERATED_HEADING_RE.subn(f"### Milestone {num}:", content, count=1)
        if count == 0:
            logger.warning("No '### Milestone' heading found to normalize in milestone %d", num)
        else:
            content = _strip_local_label(content)
        path.write_text(content, encoding="utf-8")
        return path

    async def _run_phase2_generation(
        self, plan_entries, plan_text, excerpts, starting_number, project_context
    ) -> List[Any]:
        """Generate every milestone in parallel and write them all, or none."""
        self._archive_lse_inputs(plan_entries, plan_text, excerpts, starting_number, project_context)
        tasks = [
            self._generate_milestone(
                starting_number + index, title, desc, plan_text,
                contract_excerpt=excerpts.get(index, ""),
            )
            for index, (_num, title, desc) in enumerate(plan_entries)
        ]
        try:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            succeeded = 0
            missing_list: List[int] = []
            errors: List[str] = []
            for index, result in enumerate(results):
                if isinstance(result, tuple) and len(result) == 2:
                    succeeded += 1
                    continue
                missing_list.append(starting_number + index)
                if isinstance(result, BaseException):
                    errors.append(f"{type(result).__name__}: {result}")
                else:
                    errors.append(f"invalid result shape: {result!r}")
            if missing_list:
                raise RuntimeError(
                    f"Incomplete milestone generation: {succeeded}/{len(plan_entries)} "
                    f"succeeded. Missing milestones: {missing_list}. Errors: {errors}"
                )
            for milestone_num, content in results:
                self._write_milestone(milestone_num, content, project_context)
            return results
        except BaseException:
            for path in self._run_milestone_paths(plan_entries, starting_number, project_context):
                path.unlink(missing_ok=True)
            raise

    def _check_phase2_results(self, results, plan_entries, starting_number, project_context):
        """Re-glob the milestone directory; unlink the window and raise when a planned file is missing."""
        expected_numbers = {starting_number + i for i in range(len(plan_entries))}
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        globbed_numbers: set[int] = set()
        if milestones_dir.is_dir():
            for path in milestones_dir.iterdir():
                match = _MILESTONE_FILE_RE.match(path.name)
                if match is not None:
                    globbed_numbers.add(int(match.group(1)))
        realized_numbers = {n for n in globbed_numbers if n in expected_numbers}
        if realized_numbers != expected_numbers:
            for path in self._run_milestone_paths(plan_entries, starting_number, project_context):
                path.unlink(missing_ok=True)
            raise RuntimeError(
                f"Missing expected milestone files: {expected_numbers - realized_numbers}"
            )

    async def execute(self, state: GraphState) -> GraphState:
        """Plan and generate every milestone for ``state['directive']``; return the updated state."""
        for key in ("directive", "project_context"):
            if not state.get(key):
                raise ValueError(
                    f"LSEAgent.execute requires state['{key}'] to be present and non-empty."
                )
        directive_path = self._directive_path(state)
        project_context = state["project_context"]

        contract_text, golden_text, plan_text = await self._derive_stage65_sidecars(state)

        plan_entries = _parse_plan(plan_text)
        seen_ordinals: set = set()
        for entry in plan_entries:
            ordinal = entry[0]
            if ordinal in seen_ordinals:
                raise RuntimeError(
                    f"Duplicate milestone ordinal {ordinal} in the parsed plan. "
                    "Two entries would share one contract excerpt; fix the golden path numbering."
                )
            seen_ordinals.add(ordinal)

        scope_map = self._compute_scope_map(plan_entries, contract_text, golden_text)
        excerpts = self._slice_to_excerpts(scope_map, contract_text)
        excerpts = {index: excerpts.get(entry[0], "") for index, entry in enumerate(plan_entries)}
        carries = _golden_must_carry_tests(golden_text)
        must_carries = {i: carries.get(entry[0], []) for i, entry in enumerate(plan_entries)}

        if scope_map:
            headings = {
                m.group(2) for m in _CONTRACT_HEADING_RE.finditer(_mask_code(contract_text))
            }
            covered = {
                _normalize_section_id(t) for tokens in scope_map.values() for t in tokens
            }
            gate_ids: List[str] = []
            gate_match = _GATE_SECTIONS_RE.search(golden_text)
            if gate_match is not None:
                gate_ids = [
                    _normalize_section_id(t) for t in _parse_section_payload(gate_match.group(1))
                ]
            dark_sections = {
                h
                for h in headings
                if not any(h == g or h.startswith(g + ".") for g in gate_ids)
                and not any(s == h or h.startswith(s + ".") or s.startswith(h + ".") for s in covered)
            }
            if dark_sections:
                logger.warning(
                    f"contract sections in no milestone slice: {sorted(dark_sections)} "
                    "— prescription the LSE will never see"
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
        self._warn_dropped_must_carries(must_carries, plan_entries, starting_number, project_context)
        self._warn_absence_prescriptions(plan_entries, starting_number, project_context)

        logger.info(
            "LSE wrote %d milestone file(s) starting at MILESTONE_%d.md.",
            len(plan_entries),
            starting_number,
        )
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        state["agent_name"] = "lead_systems_engineer"
        state["milestones_content"] = [str(p.resolve()) for p in paths]
        return state
