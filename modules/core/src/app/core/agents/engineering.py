"""Lead Systems Engineer agent: LLM configuration, persona loading and plan methods."""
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
_MILESTONE_GEN_ATTEMPTS = 3
_COMPLETE_LINE_ENDINGS = (".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|")
_MILESTONE_TRUNCATION_REMEDY = (
    "re-roll; if it truncates again the section is over-capacity and must be split"
)
_TRANSPORT_ERRORS = (httpx.TransportError, ConnectionError, TimeoutError)
_LSE_PERSONA_FILENAME = "LEAD_SYSTEMS_ENGINEER.md"
_PLANNING_FORMAT_OVERRIDE = (
    "For this planning step ONLY, output a brief numbered list. "
    "Do NOT generate full milestone specifications."
)
_PLAN_ORDINAL_RE = re.compile(r"^(\d+)\.\s+(.*)$")
_BOLD_RE = re.compile(r'\*\*(.+?)\*\*')
_TITLE_SCOPE_SEPARATOR_RE = re.compile(r"(?:[—–]|:\s)")
_LIST_MARKER_RE = re.compile(r"^[-*]\s+")
_SD_CLASS_RE = re.compile(r"^SD_\d+")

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

# Each pattern below is written as two adjacent literals so the strip does not match
# and mangle this very source line.
_WRAPPED_PRODUCES_TAG_RE = re.compile(
    r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?"
)
_PRODUCES_TAG_RE = re.compile(r"`?@" r"produces:\s*[^\s`]+`?[ \t]?")
_EMPTY_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)?\s*$")

_GLOBAL_SECTIONS_RE = re.compile(r"^\*\*Global sections:\*\*\s*(.+)$", re.MULTILINE)
_COVERAGE_MAP_RE = re.compile(r"\(Covers Contract\s+([^)]+)\)")
_GOLDEN_BULLET_RE = re.compile(r"^(\d+)\.\s")
_SECTION_SEPARATOR_RE = re.compile(r"[+,]")
_SECTION_TOKEN_RE = re.compile(r"§?\d+(?:\.\d+)*")
_SECTION_ID_RE = re.compile(r"\d+(?:\.\d+)*")
_RANGE_DASH_RE = re.compile(r"[-–—]")
_FENCE_RE = re.compile(r"^\s*`{3,}")
_INLINE_CODE_RE = re.compile(r"(`+)([^`]*)\1")
_CONTRACT_HEADING_RE = re.compile(r"^(#{2,4})\s+(\d+(?:\.\d+)*)", re.MULTILINE)
_MILESTONE_FILE_RE = re.compile(r"^MILESTONE_(\d+)\.md$")

# Step 6c: coverage-completeness sweep and gate exclusions.
_GATE_SECTIONS_RE = re.compile(r"^\*\*Gate sections:\*\*\s*(.+)$", re.MULTILINE)

# Synthesis archive and milestone heading stamp.
_MANIFEST_HEADING_RE = re.compile(r"^#{2,4}\s+(\d+(?:\.\d+)*[a-z]?)", re.MULTILINE)
_INDEX_ROW_RE = re.compile(r"^\| (\d+) \|")
_INDEX_HEADER = "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"
_INDEX_SEPARATOR = "|---|---|---|---|---|---|"
_GENERATED_HEADING_RE = re.compile(r"^###\s+Milestone\b[^\n:]*:?", re.MULTILINE)
_LOCAL_LABEL_LEAD_RE = re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+(?=\S)")
_LOCAL_LABEL_TAIL_RE = re.compile(r"(?<=\S)[ \t]*\(M\d+\)[ \t]*$")

# Step 6c: strip-survival sweep.
_REGEX_LITERAL_RE = re.compile(r"""re\.compile\(\s*r?(?:"[^"\n]*"|'[^'\n]*')""")
_CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")

# Step 9a: absence prescriptions, placeholder pins and scoped absences.
_ABSENCE_AC_RE = re.compile(r"(?i)(?:\bcontains?\s+no\b[^\n]{0,40}\b(?:stubs?|declarations?)\b|\bdoes\s+not\s+(?:declare|define)\b[^\n]{0,20}`|\bno\b[^\n]{0,40}\b(?:method|stub)\b[^\n]{0,30}\b(?:is|are)\s+declared\b|\bdoes\s+not\s+contain\b[^\n]{0,40}\bstubs?\b)")
_NO_STUB_CLAUSE_RE = re.compile(r"(?i)\b(?:do\s+not|must\s+not)\b[^\n]{0,40}?\b(?:declare|stub)\b[^\n]{0,80}?`(?:_[A-Za-z]\w*|execute)(?:\(\))?`")
_ABSENCE_GUARD_RE = re.compile(r"(?i)inspection-only|no test asserts absence|do not assert (?:the )?absence|verified by (?:code |review )?inspection|\bdo\s+not\b[^\n]{0,40}\bassert\w*\b[^\n]{0,100}\bare\s+absent\b")
_PLACEHOLDER_PIN_RE = re.compile(r"(?i)\b(?:asserts?|pytest\.raises)\b[^\n]{0,120}\bNotImplementedError\b")
_PLACEHOLDER_SCAN_GUARD_RE = re.compile(r"(?i)\bno\b[^\n]{0,80}\bplaceholder\b|no_placeholder")
_SCOPED_ABSENCE_RE = re.compile(r"(?i)\bverify\s+no\b[^\n]{0,160}\bfor\s+\w")
_BEHAVIOURAL_GUARD_RE = re.compile(r"(?i)\bbehaviou?ral(?:ly)?\b|\bdecoy\b")

# Step 9b: golden must-carry survival.
_GOLDEN_TEST_NAME_RE = re.compile(r"`(?:Test\w+::)?(test_\w+)`")
_NOT_A_CARRY_RE = re.compile(r"(?i)\b(?:do\s+not|must\s+not|never)\s+(?:write|re-?declare|re-?define)\s+(?:the\s+)?`?$")

# Step 9d: carried citation check.
_CARRY_CLAIM_RE = re.compile(r"(?i)\bcarried section\b|\bcarried\s+§|\bas carried\b|\bcarried from the directive\b")
_CARRY_PRESCRIBED_RE = re.compile(r"(?i)\b(?:(?:as\s+)?(?:prescribed|stated|given|listed|specified|pinned|quoted|written)\s+in|see|per)\s+the\s+carried section\b")
_CITED_SECTION_RE = re.compile(r"§(\d+(?:\.\d+)*)(?:\s*\[([^\]\n]+)\])?")
_COVERS_HEADER_RE = re.compile(r"\(Covers Contract[^)\n]*\)")
_CONTRACT_CITE_RE = re.compile(r"(?i)\b(?:(?:prescribed|specified|cited|defined|given|listed|stated|pinned|quoted|written)\s+in|the\s+(?:exact\s+)?(?:literal|text|values?|list|register|string)\s+in)\s+Contract\s+§(\d+(?:\.\d+)*)")
_CARRY_VALUE_REF_RE = re.compile(r"(?i)\b(?:literal|regex(?:es)?|pattern|warning|log[- ]line|message|string)s?\s+(?:(?:prescribed|specified|stated|given|listed|quoted|written|defined)\s+)?(?:in|from)\s+the\s+(?:log[- ]line\s+register\s+in\s+the\s+)?carried section\b")
_VALUE_FOLLOWS_RE = re.compile(r"\s*[:(]?\s*`")
_HANDOFF_ITEM_RE = re.compile(r"(?i)\b(?:REQUIRED|cases?|items?)\s+\(?(\d+)\)?")
_HANDOFF_LIST_RE = re.compile(r"(?i)\b(?:tests?|propert(?:y|ies)|behaviou?rs?|REQUIRED|cases?)\b")
_HANDOFF_LIST_WINDOW = 40

# §4.3.4.7: carried directive text.
_CARRY_HEADING = "## Carried from the directive"
_CARRY_PREAMBLE = "The text below is the directive's own, copied verbatim. Where it and the specification above differ, the text below governs."
_CARRY_LINE_RE = re.compile(r"^[ \t]*\*Carry:\*[ \t]*(.+?)[ \t]*$")
_CARRY_REF_RE = re.compile(r"^§(\d+(?:\.\d+)*)(?:\s+\[([^\]]+)\])?\s+(\S.*)$")
_CARRY_ITEM_RE = re.compile(r"^(\()?(\d+)(?(1)\))$")
_ITEM_MARKER_RE = re.compile(r"^([ \t]*)(?:(\d+)\.|\((\d+)\))[ \t]")
_GROUP_LEAD_RE = re.compile(r"^[-*][ \t]+\*\*(.+?)\*\*")
_LIST_BREAK_RE = re.compile(r"^[ \t]*(?:#|[-*+][ \t]|\d+\.[ \t]|\(\d+\)[ \t])")
_HISTORY_LABEL_RE = re.compile(r"[ \t]*\((?i:amendments?) #[^()\n]*\)")
_CARRIED_FROM_PREFIX = "*From the contract: "


def _load_lse_persona() -> str:
    """Return the LSE persona text; raise RuntimeError naming the resolved path if absent."""
    persona_path = resolve_blueprints_dir() / "personas" / _LSE_PERSONA_FILENAME
    if not persona_path.is_file():
        raise RuntimeError(f"LSE persona file not found: {persona_path}")
    return persona_path.read_text(encoding="utf-8")


def _normalize_section_id(token: str) -> str:
    """Strip surrounding whitespace and a leading '§' (plus whitespace after it)."""
    stripped = token.strip()
    if stripped.startswith("§"):
        stripped = stripped[1:].lstrip()
    return stripped


def _blank(text: str) -> str:
    """Replace every character except line terminators with a space."""
    return "".join(c if c in "\r\n" else " " for c in text)


def _mask_code(text: str) -> str:
    """Return a same-length copy of text with fenced blocks and inline code blanked."""
    out: List[str] = []
    in_fence = False
    for line in text.splitlines(keepends=True):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            out.append(_blank(line))
        elif in_fence:
            out.append(_blank(line))
        else:
            out.append(_INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), line))
    return "".join(out)


def _expand_section_range(chunk: str) -> List[str]:
    """Expand one dash-bearing chunk into section ids; never raises."""
    parts = [p for p in _RANGE_DASH_RE.split(chunk) if p.strip()]
    if len(parts) != 2:
        return [_normalize_section_id(p) for p in parts]
    start = _normalize_section_id(parts[0])
    end = _normalize_section_id(parts[1])
    if not (_SECTION_ID_RE.fullmatch(start) and _SECTION_ID_RE.fullmatch(end)):
        return [start, end]
    start_parts = start.split(".")
    end_parts = end.split(".")
    start_head = ".".join(start_parts[:-1])
    end_head = ".".join(end_parts[:-1]) if len(end_parts) > 1 else start_head
    start_tail = int(start_parts[-1])
    end_tail = int(end_parts[-1])
    if end_head != start_head or end_tail < start_tail:
        return [start, end]
    prefix = f"{start_head}." if start_head else ""
    return [f"{prefix}{n}" for n in range(start_tail, end_tail + 1)]


def _tokenize_sections(raw: str) -> List[str]:
    """Parse a section payload ('§1 + §4.7.1-4.7.3, §5') into section ids, in order."""
    sections: List[str] = []
    for chunk in _SECTION_SEPARATOR_RE.split(raw):
        chunk = chunk.strip()
        if not chunk:
            continue
        if _RANGE_DASH_RE.search(chunk):
            sections.extend(_expand_section_range(chunk))
        else:
            sections.extend(
                _normalize_section_id(t) for t in _SECTION_TOKEN_RE.findall(chunk)
            )
    return sections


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
    boundary = re.search(r"\n#{1,3} ", body)
    if boundary is not None:
        body = body[:boundary.start()]
    return body.strip() or None


def _parse_plan(plan_text: str) -> List[Tuple[int, str, str]]:
    """Parse top-level numbered plan lines into (milestone_num, title, scope) tuples."""
    entries: List[Tuple[int, str, str]] = []
    for line in plan_text.splitlines():
        if line != line.lstrip():
            continue
        stripped = _LIST_MARKER_RE.sub("", line.strip())
        match = _PLAN_ORDINAL_RE.match(stripped)
        if match is None:
            continue
        number = int(match.group(1))
        rest = _BOLD_RE.sub(r"\1", match.group(2))
        parts = _TITLE_SCOPE_SEPARATOR_RE.split(rest, maxsplit=1)
        if len(parts) == 2:
            entries.append((number, parts[0].strip(), parts[1].strip()))
        else:
            entries.append((number, rest.strip(), ""))
    return entries


def _strip_produces_tags(text: str) -> str:
    """Remove produces annotations (wrapped and single-line) from `text`; keep incident tags."""
    if "@produces" not in text:
        return text
    text = _WRAPPED_PRODUCES_TAG_RE.sub("\n", text)
    kept: List[str] = []
    for line in text.splitlines():
        if "@produces" in line:
            line = _PRODUCES_TAG_RE.sub("", line).rstrip()
            if _EMPTY_LIST_ITEM_RE.match(line):
                continue
        kept.append(line)
    result = "\n".join(kept)
    if text.endswith("\n"):
        result += "\n"
    return result


def _strip_casualties(text: str) -> List[str]:
    """Regex literals the produces-tag strip would alter before the planner sees them."""
    if "@produces" not in text:
        return []
    stripped = _strip_produces_tags(text)
    return [m.group(0) for m in _REGEX_LITERAL_RE.finditer(text) if m.group(0) not in stripped]


def _span_casualties(text: str) -> List[str]:
    """Lines whose code span holds a produces tag inside a larger span, stripped once each."""
    if "@produces" not in text:
        return []
    casualties: List[str] = []
    for line in text.splitlines():
        if "@produces" not in line:
            continue
        for match in _CODE_SPAN_RE.finditer(line):
            if _PRODUCES_TAG_RE.fullmatch(match.group(0)):
                continue
            if _PRODUCES_TAG_RE.search(match.group(2)):
                casualties.append(line.strip())
                break
    return casualties


def _scan_absence_prescriptions(text: str) -> List[str]:
    """Lines prescribing an absence without the inspection-only marker (R1, then one R2)."""
    lines = text.splitlines()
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
    """Lines pinning a placeholder body to NotImplementedError (R3), minus the scan guard."""
    return [
        line for line in text.splitlines()
        if _PLACEHOLDER_PIN_RE.search(line) and not _PLACEHOLDER_SCAN_GUARD_RE.search(line)
    ]


def _scan_scoped_absences(text: str) -> List[str]:
    """Lines verifying a scoped absence (R4) that are not already behavioural."""
    return [
        line for line in text.splitlines()
        if _SCOPED_ABSENCE_RE.search(line) and not _BEHAVIOURAL_GUARD_RE.search(line)
    ]


def _golden_must_carry_tests(golden_text: str) -> Dict[int, List[str]]:
    """Map each golden bullet ordinal to the bare test names it cites (last bullet wins)."""
    owner: Dict[str, int] = {}
    for ordinal, body in _golden_bullets(golden_text).items():
        for name in _GOLDEN_TEST_NAME_RE.findall(body):
            owner[name] = ordinal
    result: Dict[int, List[str]] = {}
    for name, ordinal in owner.items():
        result.setdefault(ordinal, []).append(name)
    return result


def _carries_test_name(text: str, name: str) -> bool:
    """True when `name` appears as a whole word not right after 'do not write/redeclare'."""
    for match in re.finditer(rf"\b{re.escape(name)}\b", text):
        window = text[max(0, match.start() - 40):match.start()]
        if not _NOT_A_CARRY_RE.search(window):
            return True
    return False


def _synthesized_part(text: str) -> str:
    """Return the milestone text above the appended carried section."""
    return text.split(f"\n{_CARRY_HEADING}\n", 1)[0]


def _read_whole_for_sweep(path: Path) -> str | None:
    """Read `path` whole for a warning sweep; log and return None when unreadable."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        logger.warning("Could not read %s for the warning sweep: %s", path, exc)
        return None


def _read_for_sweep(path: Path) -> str | None:
    """Guarded read of the synthesized part of `path` (carried section dropped)."""
    text = _read_whole_for_sweep(path)
    return None if text is None else _synthesized_part(text)


def _citation_group(label: str) -> str:
    """Normalize a group label: backticks dropped, whitespace collapsed, case folded."""
    return " ".join(label.replace("`", "").split()).casefold()


def _mask_spans(line: str) -> str:
    """Blank every code span of `line`, keeping its length."""
    return _CODE_SPAN_RE.sub(lambda m: " " * len(m.group(0)), line)


def _block_numbers(spec: str) -> List[int]:
    """Item numbers a carried block's spec names; [] when the spec does not parse."""
    try:
        return _parse_carry_items(spec)[0]
    except ValueError:
        return []


def _false_carried_citations(text: str) -> List[Tuple[int, str]]:
    """(line number, stripped line) of each synthesized line citing carried text not held."""
    synthesized = _synthesized_part(text)
    carried = text[len(synthesized):]
    if not carried:
        return []

    blocks: List[Tuple[str, str | None, str]] = []
    for raw in carried.split("\n"):
        stripped = raw.strip()
        if stripped.startswith(_CARRIED_FROM_PREFIX) and stripped.endswith("*"):
            ref = _CARRY_REF_RE.match(stripped[len(_CARRIED_FROM_PREFIX):-1])
            if ref:
                blocks.append((ref.group(1), ref.group(2), ref.group(3)))
    held_sections = {section for section, _, _ in blocks}
    held_groups = {
        (section, _citation_group(label)) for section, label, _ in blocks if label
    }
    groupless = {section for section, label, _ in blocks if not label}
    for cite in _CITED_SECTION_RE.finditer(_COVERS_HEADER_RE.sub("", carried)):
        held_sections.add(cite.group(1))
        if cite.group(2):
            held_groups.add((cite.group(1), _citation_group(cite.group(2))))

    def group_held(section: str, label: str) -> bool:
        return section in groupless or (section, _citation_group(label)) in held_groups

    def handoff_held(line: str, match: "re.Match[str]") -> bool:
        if _HANDOFF_LIST_RE.search(line[max(0, match.start() - _HANDOFF_LIST_WINDOW):match.start()]):
            return True
        named = {int(m.group(1)) for m in _HANDOFF_ITEM_RE.finditer(line)}
        section = match.group(1)
        return any(
            (section == b_section or section.startswith(b_section + "."))
            and named.intersection(_block_numbers(spec))
            for b_section, _, spec in blocks
        )

    def block_exists(section: str) -> bool:
        return any(section == b or section.startswith(b + ".") for b, _, _ in blocks)

    flagged: List[Tuple[int, str]] = []
    for number, line in enumerate(synthesized.split("\n"), start=1):
        masked = _mask_spans(line)
        claim = bool(_CARRY_CLAIM_RE.search(masked))
        spans = [m.span() for m in _CODE_SPAN_RE.finditer(line)]
        cites = [
            (m.group(1), m.group(2))
            for m in _CITED_SECTION_RE.finditer(line)
            if not any(a <= m.start() < b for a, b in spans)
        ]
        bad = False
        if claim and any(section not in held_sections for section, _ in cites):
            bad = True
        if any(label and not group_held(section, label) for section, label in cites):
            bad = True
        if claim and not cites:
            phrase = _CARRY_PRESCRIBED_RE.search(masked)
            if phrase:
                found = [(m.start(), m.group(2).strip()) for m in _CODE_SPAN_RE.finditer(line)]
                after = [s for start, s in found if start >= phrase.end()]
                checked = after or [s for _, s in found]
                if any(len(s) >= 3 and s not in carried for s in checked):
                    bad = True
            value = _CARRY_VALUE_REF_RE.search(masked)
            if value and not _VALUE_FOLLOWS_RE.match(line, value.end()):
                bad = True
        if not bad:
            for match in _CONTRACT_CITE_RE.finditer(masked):
                if _VALUE_FOLLOWS_RE.match(line, match.end()):
                    continue
                if block_exists(match.group(1)) and handoff_held(masked, match):
                    continue
                bad = True
                break
        if bad:
            flagged.append((number, line.strip()))
    return flagged


def _golden_bullets(golden_text: str) -> Dict[int, str]:
    """Map each golden bullet ordinal to its text (opening line plus continuation lines)."""
    bullets: Dict[int, List[str]] = {}
    current: List[str] | None = None
    for line in golden_text.split("\n"):
        opening = _GOLDEN_BULLET_RE.match(line)
        if opening:
            current = [line]
            bullets[int(opening.group(1))] = current
        elif line.startswith("#") or line.startswith("**["):
            current = None
        elif current is not None:
            current.append(line)
    result: Dict[int, str] = {}
    for ordinal, lines in bullets.items():
        while lines and not lines[0].strip():
            lines = lines[1:]
        while lines and not lines[-1].strip():
            lines = lines[:-1]
        result[ordinal] = "\n".join(lines)
    return result


def _contract_section(contract_text: str, section: str) -> str | None:
    """Body of contract section `section`, up to the next numbered heading of its level or higher."""
    headings = list(_CONTRACT_HEADING_RE.finditer(_mask_code(contract_text)))
    for index, heading in enumerate(headings):
        if heading.group(2) != section:
            continue
        level = len(heading.group(1))
        newline = contract_text.find("\n", heading.end())
        start = len(contract_text) if newline == -1 else newline + 1
        end = len(contract_text)
        for later in headings[index + 1:]:
            if len(later.group(1)) <= level:
                end = later.start()
                break
        return contract_text[start:end] if start < end else ""
    return None


def _contract_group(section_text: str, label: str) -> List[str]:
    """Lines of the one bold-led group whose lead starts with `label`."""
    pattern = re.compile(rf"{re.escape(label)}(?![\w-])")
    lines = section_text.splitlines()
    starts = [
        i for i, line in enumerate(lines)
        if (lead := _GROUP_LEAD_RE.match(line)) and pattern.match(lead.group(1))
    ]
    if len(starts) != 1:
        raise ValueError(f"{len(starts)} groups led by [{label}], not one")
    group = [lines[starts[0]]]
    for line in lines[starts[0] + 1:]:
        if line.strip() and line[0] not in " \t":
            break
        group.append(line)
    return group


def _parse_carry_items(spec: str) -> Tuple[List[int], bool]:
    """Parse '3, 1–3' / '(2)–(3)' into (item numbers in written order, parenthesized)."""
    numbers: List[int] = []
    styles: set[bool] = set()
    for raw in spec.split(","):
        part = raw.strip()
        bounds = []
        pieces = _RANGE_DASH_RE.split(part)
        for bound in pieces:
            match = _CARRY_ITEM_RE.match(bound.strip())
            if match is None or len(pieces) > 2:
                raise ValueError(f"{part!r} is not an item number or range")
            styles.add(match.group(1) is not None)
            bounds.append(int(match.group(2)))
        if len(bounds) == 2:
            if bounds[0] > bounds[1]:
                raise ValueError(f"{part!r} runs backwards")
            numbers.extend(range(bounds[0], bounds[1] + 1))
        else:
            numbers.append(bounds[0])
    if len(styles) > 1:
        raise ValueError("it mixes (n) and n items")
    return numbers, styles == {True}


def _carry_items(
    block: str | List[str], parenthesized: bool
) -> Tuple[List[str], Dict[int, str], set[int]]:
    """Split a block into (lead lines, {number: item text}, lazy item numbers)."""
    lines = block.split("\n") if isinstance(block, str) else list(block)

    def indent(line: str) -> int:
        return len(line) - len(line.lstrip(" \t"))

    def marker(line: str) -> int | None:
        match = _ITEM_MARKER_RE.match(line)
        if match is None:
            return None
        digits = match.group(3) if parenthesized else match.group(2)
        return None if digits is None else int(digits)

    marked = [indent(line) for line in lines if marker(line) is not None]
    if not marked:
        return lines, {}, set()
    depth = min(marked)
    first = next(i for i, line in enumerate(lines) if marker(line) is not None and indent(line) == depth)
    items: Dict[int, str] = {}
    lazy: set[int] = set()
    i = first
    while i < len(lines):
        number = marker(lines[i])
        if number is None or indent(lines[i]) != depth:
            i += 1
            continue
        j = i + 1
        while j < len(lines) and (not lines[j].strip() or indent(lines[j]) > depth):
            j += 1
        if number not in items:
            items[number] = "\n".join(lines[i:j]).rstrip()
            if j < len(lines) and lines[j - 1].strip() and not _LIST_BREAK_RE.match(lines[j]):
                lazy.add(number)
        i = j
    return lines[:first], items, lazy


def _resolve_carry_ref(
    ref: str, contract_text: str
) -> Tuple[str, List[Tuple[int, int, bool]]]:
    """Resolve one '§<section> [<group>] <items>' ref to (verbatim text, item triples)."""
    match = _CARRY_REF_RE.match(ref)
    if match is None:
        raise ValueError("it is not of the form §<section> [<group>] <items>")
    section, label, spec = match.group(1), match.group(2), match.group(3)
    body = _contract_section(contract_text, section)
    if body is None:
        raise ValueError(f"the contract has no §{section}")
    parts = [f"{_CARRIED_FROM_PREFIX}{ref}*"]
    if label:
        group = _contract_group(body, label)
        numbers, parenthesized = _parse_carry_items(spec)
        lead, items, lazy = _carry_items(group, parenthesized)
        parts.append("\n".join(lead).rstrip())
    else:
        numbers, parenthesized = _parse_carry_items(spec)
        _, items, lazy = _carry_items(body, parenthesized)
    wanted = list(dict.fromkeys(numbers))
    missing = [n for n in wanted if n not in items]
    if missing:
        raise ValueError(f"no item {', '.join(str(n) for n in missing)} there")
    parts.append("\n".join(items[n] for n in wanted))
    triples = [(n, items[n].count("\n") + 1, n in lazy) for n in wanted]
    return "\n\n".join(parts), triples


def _carry_resolutions(
    golden_text: str, contract_text: str
) -> Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]]:
    """Map each golden bullet ordinal to its resolved (ref, text, items) carry references."""
    resolutions: Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]] = {}
    for ordinal, bullet in _golden_bullets(golden_text).items():
        resolved = []
        for line in bullet.split("\n"):
            carry = _CARRY_LINE_RE.match(line)
            if carry is None:
                continue
            for ref in (r.strip() for r in carry.group(1).split(";")):
                if not ref:
                    continue
                try:
                    text, items = _resolve_carry_ref(ref, contract_text)
                except ValueError as exc:
                    raise RuntimeError(
                        f"Golden bullet {ordinal} carries an unresolvable reference {ref!r}: {exc}."
                    ) from None
                resolved.append((ref, text, items))
        resolutions[ordinal] = resolved
    return resolutions


def _carry_appendices(golden_text: str, contract_text: str) -> Dict[int, str]:
    """Map each golden bullet ordinal to the directive text appended to its milestone."""
    bullets = _golden_bullets(golden_text)
    appendices: Dict[int, str] = {}
    for ordinal, resolved in _carry_resolutions(golden_text, contract_text).items():
        text = "\n\n".join([bullets[ordinal]] + [t for _, t, _ in resolved])
        appendices[ordinal] = _HISTORY_LABEL_RE.sub("", _strip_produces_tags(text))
    return appendices


def _strip_local_label(content: str) -> str:
    """Strip a directive-local 'M<n> - ' lead and '(M<n>)' tail from the first heading's title."""
    heading = _GENERATED_HEADING_RE.search(content)
    if heading is None:
        return content
    title_start = heading.end()
    line_end = content.find("\n", title_start)
    if line_end == -1:
        line_end = len(content)
    title = content[title_start:line_end]
    title = _LOCAL_LABEL_LEAD_RE.sub(" ", title, count=1)
    title = _LOCAL_LABEL_TAIL_RE.sub("", title, count=1)
    if not title.strip():
        return content
    return content[:title_start] + title + content[line_end:]


class _NoRetryError(RuntimeError):
    """A non-retryable fatal generation failure (definitive output-budget exhaustion)."""


class LSEAgent:
    """Lead Systems Engineer agent bound to a configured Gemini client and persona."""

    def __init__(self, llm_config: Dict[str, Any] | None = None):
        self._model = get_default_gemini_model()
        self._llm = llm_factory.create_llm_client(
            provider=_PROVIDER,
            model=self._model,
            max_output_tokens=_MAX_OUTPUT_TOKENS,
        )
        self._persona = _load_lse_persona()

    def _directive_path(self, state: GraphState) -> Path:
        """Return the directive file path carried in state metadata."""
        return Path(state["metadata"]["directive_path"])

    def _sidecar(self, directive_path: Path, suffix: str) -> Path:
        """Return the sibling path of `directive_path` with its stem plus `suffix`."""
        return directive_path.parent / (directive_path.stem + suffix)

    async def _generate_plan(self, state: GraphState) -> str:
        """Run the LLM in planning mode and return the raw plan text."""
        logger.info("Generating milestone plan in planning mode.")
        human_content = (
            f"# Directive Content\n\n{state['directive']}\n\n"
            f"# Supplementary Context\n\n{_PLANNING_FORMAT_OVERRIDE}\n\n"
            "# Output Instructions\n\n"
            "List each milestone as: N. **MN - Title**: Brief description of scope."
        )
        result = await self._llm.generate(self._persona, human_content)
        return result.text

    async def _derive_stage65_sidecars(self, state) -> Tuple[str, str, str]:
        """Resolve sidecars and route Tiers 3/4/5; return (contract_text, golden_text, plan_text)."""
        directive_text = state["directive"]
        directive_path_raw = state.get("metadata", {}).get("directive_path", "")
        directive_path = Path(directive_path_raw)
        golden_path_file = directive_path.with_suffix(".golden.md")

        contract_path = directive_path.with_suffix(".contract.md")
        if contract_path.exists():
            contract_text = contract_path.read_text(encoding="utf-8")
            logger.info("Stage 6.5: loaded contract sidecar %s.", contract_path)
        else:
            contract_text = ""

        if _SD_CLASS_RE.match(directive_path.stem) and not golden_path_file.exists():
            raise RuntimeError(
                f"SD-class directive {directive_path.stem} has no golden path sidecar "
                f"{directive_path.stem}.golden.md; refusing to plan without it. "
                "Generate the sidecar via the Framework Architect close packet."
            )

        if golden_path_file.exists():
            golden_text = golden_path_file.read_text(encoding="utf-8")
            logger.info(
                "Stage 6.5 Tier 3: routing on golden path sidecar %s.", golden_path_file
            )
            return (contract_text, golden_text, golden_text)

        embedded = _extract_golden_path(directive_text)
        if embedded:
            logger.info(
                "Stage 6.5 Tier 4: routing on the embedded Golden Path in %s.",
                directive_path.name,
            )
            return (contract_text, "", embedded)

        logger.info(
            "Stage 6.5 Tier 5: no golden path for %s; generating a plan.",
            directive_path.name,
        )
        plan_text = await self._generate_plan(state)
        return (contract_text, "", plan_text)

    def _compute_scope_map(
        self, plan_entries: Any, contract_text: str, golden_text: str
    ) -> Dict[int, List[str]]:
        """Map each golden bullet ordinal to its in-scope section ids (globals first)."""
        if not contract_text.strip():
            return {}
        if _COVERAGE_MAP_RE.search(golden_text) is None:
            logger.warning(
                "Stage 6.5: a contract is present but the golden path carries no "
                "'(Covers Contract ...)' coverage maps; falling back to the "
                "pre-Stage-6.5 shape and injecting no contract excerpt. An unscoped "
                "whole-contract blob is not a substitute for a scoped one — add "
                "coverage maps to the golden path to enable scoping."
            )
            return {}
        header = _GLOBAL_SECTIONS_RE.search(golden_text)
        if header is None:
            raise RuntimeError(
                "Stage 6.5: the golden path carries '(Covers Contract ...)' coverage "
                "maps but no '**Global sections:**' header; refusing to scope "
                "without the globals."
            )
        global_sections = _tokenize_sections(header.group(1))

        covered: Dict[int, List[str]] = {}
        ordinal: int | None = None
        for line in golden_text.splitlines():
            bullet = _GOLDEN_BULLET_RE.match(line)
            if bullet is not None:
                ordinal = int(bullet.group(1))
            if ordinal is None:
                continue
            for match in _COVERAGE_MAP_RE.finditer(line):
                covered.setdefault(ordinal, []).extend(_tokenize_sections(match.group(1)))

        scope_map: Dict[int, List[str]] = {}
        for bullet_ordinal, sections in covered.items():
            scope_map[bullet_ordinal] = list(dict.fromkeys(global_sections + sections))

        plan_ordinals: List[int] = []
        for entry in plan_entries or []:
            if isinstance(entry, (str, bytes)):
                continue
            try:
                plan_ordinals.append(int(entry[0]))
            except (TypeError, ValueError, IndexError, KeyError):
                continue
        uncovered = [n for n in plan_ordinals if n not in scope_map]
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
        """Slice the contract into one scoped excerpt per scope-map ordinal."""
        masked = _mask_code(contract_text)
        headings = [
            (m.start(), len(m.group(1)), m.group(2))
            for m in _CONTRACT_HEADING_RE.finditer(masked)
        ]
        # id -> runs of (full_end, intro_end); the start is the heading offset.
        index: Dict[str, List[Tuple[int, int, int]]] = {}
        for i, (start, level, section_id) in enumerate(headings):
            intro_end = headings[i + 1][0] if i + 1 < len(headings) else len(contract_text)
            full_end = len(contract_text)
            for next_start, next_level, _ in headings[i + 1:]:
                if next_level <= level:
                    full_end = next_start
                    break
            index.setdefault(section_id, []).append((start, full_end, intro_end))

        excerpts: Dict[int, str] = {}
        for ordinal, tokens in scope_map.items():
            spans: List[Tuple[int, int]] = []
            for token in tokens:
                section_id = _normalize_section_id(token)
                if section_id not in index:
                    raise RuntimeError(
                        f"Stage 6.5: scope token {token!r} for milestone {ordinal} "
                        "resolves to no numbered heading in the contract."
                    )
                spans.extend((start, full_end) for start, full_end, _ in index[section_id])
                parts = section_id.split(".")
                for depth in range(1, len(parts)):
                    ancestor = ".".join(parts[:depth])
                    spans.extend(
                        (start, intro_end) for start, _, intro_end in index.get(ancestor, [])
                    )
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
            len(index),
        )
        return excerpts

    def _finalize_plan(
        self,
        plan_entries: list,
        plan_text: str,
        project_context: str | Path,
        directive_path: str | Path,
    ) -> int:
        """Renumber ``plan_entries`` in place, persist the plan, return ``starting_number``."""
        if not plan_entries:
            raise RuntimeError(
                "Milestone plan parsing produced zero entries. Plan text may not match "
                f"expected format. Raw plan text: {plan_text[:500]}"
            )
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        milestones_dir.mkdir(parents=True, exist_ok=True)

        # Names only (no is_file() filter): a directory or dangling symlink still counts.
        existing_nums = set()
        for child in milestones_dir.iterdir():
            match = _MILESTONE_FILE_RE.match(child.name)
            if match:
                existing_nums.add(int(match.group(1)))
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

    def _render_milestone_prompt(
        self,
        milestone_num: int,
        title: str,
        description: str,
        plan_text: str,
        contract_excerpt: str = "",
    ) -> Tuple[str, str]:
        """Assemble the (system, human_content) prompt for one milestone; pure, no I/O."""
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
        return (self._persona, human_content)

    def _raise_if_output_budget_exhausted(self, milestone_num: int, result: Any) -> None:
        """Raise _NoRetryError when the provider reports the output ceiling was hit."""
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
        """Raise RuntimeError naming every structural problem found in `content`."""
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
        """Generate one milestone's content, retrying flakes; return validated content."""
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
        """Project the run's window onto unresolved milestone file paths."""
        return [
            Path(project_context) / ".ai" / "milestones" / f"MILESTONE_{starting_number + i}.md"
            for i in range(len(plan_entries))
        ]

    def _warn_strip_casualties(self, plan_text: str, contract_text: str) -> None:
        """Warn once per regex literal or code span the produces strip would alter."""
        seen_literals: set[str] = set()
        seen_spans: set[str] = set()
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
                if line in seen_spans:
                    continue
                seen_spans.add(line)
                logger.warning(
                    "The @produces strip alters a code span before the planner sees it "
                    "(keep the tag outside the span, or split the marker into two adjacent "
                    "literals): %s",
                    line,
                )

    def _warn_absence_prescriptions(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> None:
        """Warn about absence prescriptions, placeholder pins and scoped absences; read-only."""
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for i, path in enumerate(paths):
            if not path.exists():
                continue
            text = _read_for_sweep(path)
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
        """Warn about golden-named tests a milestone lacks; return them by plan position."""
        dropped: Dict[int, List[str]] = {}
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for i, path in enumerate(paths):
            if not path.exists():
                continue
            text = _read_for_sweep(path)
            if text is None:
                continue
            missing = [n for n in must_carries.get(i, []) if not _carries_test_name(text, n)]
            for name in missing:
                logger.warning(
                    "Milestone %d drops a test its golden bullet names (a must-carry the "
                    "planner did not keep): %s",
                    starting_number + i,
                    name,
                )
            if missing:
                dropped[i] = missing
        return dropped

    def _warn_false_carried_citations(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> Dict[int, List[int]]:
        """Warn about lines citing the carried section for text it lacks; return line numbers."""
        flagged: Dict[int, List[int]] = {}
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for i, path in enumerate(paths):
            if not path.exists():
                continue
            text = _read_whole_for_sweep(path)
            if text is None:
                continue
            for line_no, line in _false_carried_citations(text):
                logger.warning(
                    "Milestone %d cites the carried section for text it does not hold "
                    "(the coding agent never sees it): line %d: %s",
                    starting_number + i,
                    line_no,
                    line,
                )
                flagged.setdefault(i, []).append(line_no)
        return flagged

    def _append_carries(
        self,
        carried: Dict[int, str],
        plan_entries: list,
        starting_number: int,
        project_context: str,
    ) -> int:
        """Append each position's directive text to its milestone file; all-or-nothing."""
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
        """Render one milestone's prompt, generate it, and return (milestone_num, content)."""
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
        project_context: str,
    ) -> None:
        """Archive the persona, each rendered prompt and the accumulating INDEX.md."""
        archive_dir = Path(project_context) / ".ai" / "synthesis"
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "SYSTEM.md").write_text(self._persona, encoding="utf-8")

        new_rows: Dict[int, str] = {}
        for index, entry in enumerate(plan_entries):
            number = starting_number + index
            excerpt = excerpts.get(index, "")
            _, human = self._render_milestone_prompt(
                number, entry[1], entry[2], plan_text, contract_excerpt=excerpt
            )
            (archive_dir / f"MILESTONE_{number}.prompt.md").write_text(human, encoding="utf-8")
            section_ids = list(
                dict.fromkeys(_MANIFEST_HEADING_RE.findall(_mask_code(excerpt)))
            )
            sections = ", ".join(section_ids) if section_ids else "—"
            new_rows[number] = (
                f"| {number} | {entry[1]} | {self._model} | {len(human):,} | "
                f"{len(excerpt):,} | {sections} |"
            )

        rows: Dict[int, str] = {}
        index_path = archive_dir / "INDEX.md"
        if index_path.exists():
            for line in index_path.read_text(encoding="utf-8").splitlines():
                match = _INDEX_ROW_RE.match(line)
                if match is not None:
                    rows[int(match.group(1))] = line
        rows.update(new_rows)
        body = [rows[n] for n in sorted(rows)]
        index_path.write_text(
            "\n".join([_INDEX_HEADER, _INDEX_SEPARATOR, *body]) + "\n", encoding="utf-8"
        )
        logger.info(
            "LSE synthesis inputs archived: %d prompts → %s", len(new_rows), archive_dir
        )

    async def _run_phase2_generation(
        self,
        plan_entries: list,
        plan_text: str,
        excerpts: dict,
        starting_number: int,
        project_context: str,
    ) -> list:
        """Archive inputs, generate every milestone concurrently, then write all or none."""
        self._archive_lse_inputs(
            plan_entries, plan_text, excerpts, starting_number, project_context
        )
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        try:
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
            succeeded = 0
            missing: List[int] = []
            errors: List[str] = []
            for index, result in enumerate(results):
                if isinstance(result, tuple) and len(result) == 2:
                    succeeded += 1
                    continue
                missing.append(starting_number + index)
                if isinstance(result, BaseException):
                    errors.append(f"{type(result).__name__}: {result}")
                else:
                    errors.append(f"invalid result shape: {result!r}")
            if missing:
                raise RuntimeError(
                    f"Incomplete milestone generation: {succeeded}/{len(plan_entries)} "
                    f"succeeded. Missing milestones: {missing}. Errors: {errors}"
                )
            for index, (_, content) in enumerate(results):
                self._write_milestone(starting_number + index, content, project_context)
        except BaseException:
            for path in paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        return results

    def _write_milestone(self, num: int, content: str, project_context: str) -> Path:
        """Stamp the first milestone heading with `num`, strip its local label, write the file."""
        content, count = _GENERATED_HEADING_RE.subn(
            f"### Milestone {num}:", content, count=1
        )
        if count == 0:
            logger.warning(
                "No '### Milestone' heading found to normalize in milestone %d", num
            )
        else:
            content = _strip_local_label(content)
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
        project_context: str,
    ) -> None:
        """Verify the run's whole window exists on disk; otherwise remove it and raise."""
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        realized_numbers = set()
        for path in milestones_dir.glob("MILESTONE_*.md"):
            match = _MILESTONE_FILE_RE.match(path.name)
            if match is not None:
                realized_numbers.add(int(match.group(1)))
        expected_numbers = {starting_number + i for i in range(len(plan_entries))}
        realized_in_window = {n for n in realized_numbers if n in expected_numbers}
        if realized_in_window != expected_numbers:
            for path in self._run_milestone_paths(plan_entries, starting_number, project_context):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise RuntimeError(
                f"Missing expected milestone files: {expected_numbers - realized_numbers}"
            )

    def _warn_uncovered_sections(
        self, scope_map: Dict[int, List[str]], contract_text: str, golden_text: str
    ) -> None:
        """Warn about contract headings in no slice, after the covering closure and gates."""
        headings = {
            m.group(2) for m in _CONTRACT_HEADING_RE.finditer(_mask_code(contract_text))
        }
        covered = {
            _normalize_section_id(token)
            for tokens in scope_map.values()
            for token in tokens
        }
        gate_match = _GATE_SECTIONS_RE.search(golden_text)
        gates = (
            [_normalize_section_id(t) for t in _tokenize_sections(gate_match.group(1))]
            if gate_match is not None
            else []
        )
        dark = set()
        for heading in headings:
            if any(heading == g or heading.startswith(g + ".") for g in gates):
                continue
            if any(
                s == heading or heading.startswith(s + ".") or s.startswith(heading + ".")
                for s in covered
            ):
                continue
            dark.add(heading)
        if dark:
            logger.warning(
                "contract sections in no milestone slice: %s — prescription the LSE will "
                "never see",
                sorted(dark),
            )

    async def execute(self, state: GraphState) -> GraphState:
        """Orchestrate the plan→generate pipeline; all logic lives in sibling methods."""
        for key in ("directive", "project_context"):
            if not state.get(key):
                raise ValueError(f"LSEAgent.execute requires state['{key}']")
        project_context = state["project_context"]
        directive_path = self._directive_path(state)

        contract_text, golden_text, plan_text = await self._derive_stage65_sidecars(state)

        plan_entries = _parse_plan(plan_text)
        seen_ordinals: set[int] = set()
        for entry in plan_entries:
            if entry[0] in seen_ordinals:
                raise RuntimeError(
                    f"Duplicate milestone ordinal {entry[0]} in the parsed plan. "
                    "Two entries would share one contract excerpt."
                )
            seen_ordinals.add(entry[0])

        scope_map = self._compute_scope_map(plan_entries, contract_text, golden_text)
        excerpts = self._slice_to_excerpts(scope_map, contract_text)
        excerpts = {
            index: excerpts.get(entry[0], "") for index, entry in enumerate(plan_entries)
        }
        carries = _golden_must_carry_tests(golden_text)
        must_carries = {
            i: carries.get(entry[0], []) for i, entry in enumerate(plan_entries)
        }

        if scope_map:
            self._warn_uncovered_sections(scope_map, contract_text, golden_text)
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
        self._warn_dropped_must_carries(
            must_carries, plan_entries, starting_number, project_context
        )
        self._warn_absence_prescriptions(plan_entries, starting_number, project_context)
        self._warn_false_carried_citations(plan_entries, starting_number, project_context)

        logger.info(
            "LSE wrote %d milestone file(s) starting at MILESTONE_%d.md.",
            len(plan_entries),
            starting_number,
        )
        state["agent_name"] = "lead_systems_engineer"
        state["milestones_content"] = [
            str(p.resolve())
            for p in self._run_milestone_paths(plan_entries, starting_number, project_context)
        ]
        return state
