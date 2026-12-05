"""Lead Systems Engineer agent: LLM configuration, persona loading and plan primitives."""
import asyncio
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

import httpx

import app.core.llm_factory as llm_factory
from app.core.config_loader import get_default_gemini_model
from app.core.llm_factory import LLMResult
from app.core.state import GraphState
from app.core.utils import resolve_blueprints_dir, strip_markdown_fences

logger = logging.getLogger(__name__)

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


class _NoRetryError(RuntimeError):
    pass


_PROVIDER: str = "google"
_MAX_OUTPUT_TOKENS: int = 65536
_LSE_PERSONA_FILENAME: str = "LEAD_SYSTEMS_ENGINEER.md"
_PLANNING_FORMAT_OVERRIDE: str = (
    "For this planning step ONLY, output a brief numbered list. "
    "Do NOT generate full milestone specifications."
)
_PLAN_ORDINAL_RE = re.compile(r"^(\d+)\.\s+(.*)$")
_BOLD_RE = re.compile(r'\*\*(.+?)\*\*')
_TITLE_SCOPE_SEP_RE = re.compile(r"(?:[—–]|:\s)")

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
# The tag literals below are two adjacent string literals on purpose, so the tag strip
# run over a planning-time directive cannot cut them.
_PRODUCES_TAG_RE = re.compile(r"`?@" r"produces:\s*[^\s`]+`?[ \t]?")
_WRAPPED_PRODUCES_TAG_RE = re.compile(
    r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?"
)
_EMPTY_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)?\s*$")
_SD_CLASS_RE = re.compile(r"^SD_\d+")

_COVERAGE_MAP_RE = re.compile(r"\(Covers Contract\s+([^)]+)\)")
_GLOBAL_SECTIONS_RE = re.compile(r"^\*\*Global sections:\*\*\s*(.+)$", re.MULTILINE)
_GOLDEN_BULLET_RE = re.compile(r"^(\d+)\.\s")
_SECTION_SEPARATOR_RE = re.compile(r"[+,]")
_RANGE_DASH_RE = re.compile(r"[-–—]")
_SECTION_ID_RE = re.compile(r"\d+(?:\.\d+)*")
_SECTION_TOKEN_RE = re.compile(r"§?\d+(?:\.\d+)*")
_FENCE_RE = re.compile(r"^\s*`{3,}")
_INLINE_CODE_RE = re.compile(r"(`+)([^`]*)\1")

_MILESTONE_FILE_RE = re.compile(r"^MILESTONE_(\d+)\.md$")
_CONTRACT_HEADING_RE =re.compile(r"^(#{2,4})\s+(\d+(?:\.\d+)*)", re.MULTILINE)
_SLICE_SUMMARY_INFO = (
    "Stage 6.5: sliced %d scoped contract excerpt(s) from a %d-heading contract."
)

_NO_COVERAGE_MAPS_WARNING = (
    "Stage 6.5: a contract is present but the golden path carries no "
    "'(Covers Contract ...)' coverage maps; falling back to the pre-Stage-6.5 shape "
    "and injecting no contract excerpt. An unscoped whole-contract blob is not a "
    "substitute for a scoped one — add coverage maps to the golden path to enable scoping."
)
_UNCOVERED_PLAN_DEBUG = (
    "Stage 6.5: plan entries %s carry no coverage map and are generated from plan "
    "context alone."
)
_SCOPE_MAP_SUMMARY_INFO = (
    "Stage 6.5: computed a scope map for %d milestone(s) over %d global section(s)."
)


def _strip_produces_tags(text: str) -> str:
    """Strip produces annotation tags, touching only the lines that held a tag."""
    if "@" "produces" not in text:
        return text
    text = _WRAPPED_PRODUCES_TAG_RE.sub("\n", text)
    out: List[str] = []
    for line in text.splitlines(keepends=True):
        if "@" "produces" not in line:
            out.append(line)
            continue
        body = line.rstrip("\r\n")
        eol = line[len(body):]
        stripped = _PRODUCES_TAG_RE.sub("", body).rstrip()
        if _EMPTY_LIST_ITEM_RE.match(stripped):
            continue
        out.append(stripped + eol)
    return "".join(out)


def _load_lse_persona() -> str:
    """Return the LSE persona text; raise RuntimeError naming the path when it is absent."""
    persona_path = resolve_blueprints_dir() / "personas" / _LSE_PERSONA_FILENAME
    if not persona_path.is_file():
        raise RuntimeError(
            f"LSE persona file not found: {persona_path} — the persona is a protected "
            "runtime asset; its absence means a broken install."
        )
    return persona_path.read_text(encoding="utf-8")


def _normalize_section_id(token: str) -> str:
    """Strip surrounding whitespace and a leading ``§`` from a section token."""
    return token.strip().lstrip("§").strip()


def _mask_code(text: str) -> str:
    """Return a length- and offset-preserving copy of ``text`` with code blanked.

    Fenced blocks (a line starting with three or more backticks toggles the fence;
    an unterminated fence masks to end-of-text) and inline code spans (paired within
    a single line) are replaced by spaces; newline characters are kept.
    """
    out: List[str] = []
    in_fence = False
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        eol = line[len(body):]
        if _FENCE_RE.match(body):
            in_fence = not in_fence
            out.append(" " * len(body) + eol)
        elif in_fence:
            out.append(" " * len(body) + eol)
        else:
            out.append(
                _INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), body) + eol
            )
    return "".join(out)


def _expand_section_chunk(chunk: str) -> List[str]:
    """Expand one separator-free chunk of a section payload into section ids."""
    if _RANGE_DASH_RE.search(chunk) is None:
        return [_normalize_section_id(t) for t in _SECTION_TOKEN_RE.findall(chunk)]
    parts = [p for p in _RANGE_DASH_RE.split(chunk) if p.strip()]
    if len(parts) != 2:
        return [_normalize_section_id(p) for p in parts]
    start_norm = _normalize_section_id(parts[0])
    end_norm = _normalize_section_id(parts[1])
    if not (
        _SECTION_ID_RE.fullmatch(start_norm) and _SECTION_ID_RE.fullmatch(end_norm)
    ):
        return [start_norm, end_norm]
    start_head = ".".join(start_norm.split(".")[:-1])
    end_head = ".".join(end_norm.split(".")[:-1])
    if end_head and end_head != start_head:
        return [start_norm, end_norm]
    start_tail = int(start_norm.split(".")[-1])
    end_tail = int(end_norm.split(".")[-1])
    if end_tail < start_tail:
        return [start_norm, end_norm]
    prefix = f"{start_head}." if start_head else ""
    return [f"{prefix}{n}" for n in range(start_tail, end_tail + 1)]


def _tokenize_sections(payload: str) -> List[str]:
    """Split a section payload on ``[+,]`` and expand each chunk (ranges included)."""
    ids: List[str] = []
    for chunk in _SECTION_SEPARATOR_RE.split(payload):
        chunk = chunk.strip()
        if not chunk:
            continue
        ids.extend(_expand_section_chunk(chunk))
    return ids


def _extract_golden_path(directive_text: str) -> str | None:
    """Return the Golden Path body inside the Distilled Wisdom section, or None."""
    wisdom = re.search(r"## Distilled Wisdom[^\n]*\n", directive_text)
    if wisdom is None:
        return None
    section = directive_text[wisdom.end() - 1:]
    next_section = section.find("\n## ")
    if next_section != -1:
        section = section[:next_section]
    golden = re.search(r"### Golden Path[^\n]*\n", section)
    if golden is None:
        return None
    body = section[golden.end() - 1:]
    terminator = re.search(r"\n#{1,3} ", body)
    if terminator is not None:
        body = body[:terminator.start()]
    return body.strip() or None


def _parse_plan(plan_text: str) -> List[Tuple[int, str, str]]:
    """Parse numbered top-level plan entries into ``(ordinal, title, scope)`` tuples."""
    entries: List[Tuple[int, str, str]] = []
    for line in plan_text.splitlines():
        if line[:1] in (" ", "\t"):
            continue
        stripped = re.sub(r"^[-*]\s+", "", line)
        match = _PLAN_ORDINAL_RE.match(stripped)
        if match is None:
            continue
        ordinal = int(match.group(1))
        rest = _BOLD_RE.sub(r'\1', match.group(2))
        parts = _TITLE_SCOPE_SEP_RE.split(rest, maxsplit=1)
        if len(parts) == 2:
            title, scope = parts[0].strip(), parts[1].strip()
        else:
            title, scope = rest.strip(), ""
        entries.append((ordinal, title, scope))
    return entries


# --- Run-level warning sweeps and the carried text (steps 6c, 9a-9d, section 4.3.4.7) ---
# The tag marker is two adjacent literals on purpose: the tag strip must not cut it.
_PRODUCES_MARKER = "@" "produces"

_REGEX_LITERAL_RE = re.compile(r"""re\.compile\(\s*r?(?:"[^"\n]*"|'[^'\n]*')""")
_CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")

_ABSENCE_AC_RE = re.compile(r"(?i)(?:\bcontains?\s+no\b[^\n]{0,40}\b(?:stubs?|declarations?)\b|\bdoes\s+not\s+(?:declare|define)\b[^\n]{0,20}`|\bno\b[^\n]{0,40}\b(?:method|stub)\b[^\n]{0,30}\b(?:is|are)\s+declared\b|\bdoes\s+not\s+contain\b[^\n]{0,40}\bstubs?\b)")
_NO_STUB_CLAUSE_RE = re.compile(r"(?i)\b(?:do\s+not|must\s+not)\b[^\n]{0,40}?\b(?:declare|stub)\b[^\n]{0,80}?`(?:_[A-Za-z]\w*|execute)(?:\(\))?`")
_ABSENCE_GUARD_RE = re.compile(r"(?i)inspection-only|no test asserts absence|do not assert (?:the )?absence|verified by (?:code |review )?inspection|\bdo\s+not\b[^\n]{0,40}\bassert\w*\b[^\n]{0,100}\bare\s+absent\b")
_PLACEHOLDER_PIN_RE = re.compile(r"(?i)\b(?:asserts?|pytest\.raises)\b[^\n]{0,120}\bNotImplementedError\b")
_PLACEHOLDER_SCAN_GUARD_RE = re.compile(r"(?i)\bno\b[^\n]{0,80}\bplaceholder\b|no_placeholder")
_SCOPED_ABSENCE_RE = re.compile(r"(?i)\bverify\s+no\b[^\n]{0,160}\bfor\s+\w")
_BEHAVIOURAL_GUARD_RE = re.compile(r"(?i)\bbehaviou?ral(?:ly)?\b|\bdecoy\b")

_GOLDEN_TEST_NAME_RE = re.compile(r"`(?:Test\w+::)?(test_\w+)`")
_NOT_A_CARRY_RE = re.compile(r"(?i)\b(?:do\s+not|must\s+not|never)\s+(?:write|re-?declare|re-?define)\s+(?:the\s+)?`?$")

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

_CARRY_CLAIM_RE = re.compile(r"(?i)\bcarried section\b|\bcarried\s+§|\bas carried\b|\bcarried from the directive\b|\bcarried\s+log[- ]line\s+register\b")
_CARRY_PRESCRIBED_RE = re.compile(r"(?i)\b(?:(?:as\s+)?(?:prescribed|stated|given|listed|specified|pinned|quoted|written)\s+in|see|per)\s+the\s+carried section\b")
_CITED_SECTION_RE = re.compile(r"§(\d+(?:\.\d+)*)(?:\s*\[([^\]\n]+)\])?")
_COVERS_HEADER_RE = re.compile(r"\(Covers Contract[^)\n]*\)")
_CONTRACT_CITE_RE = re.compile(r"(?i)\b(?:(?:prescribed|specified|cited|defined|given|listed|stated|pinned|quoted|written)\s+in|from|the\s+(?:exact\s+)?(?:literal|text|values?|list|register|string)\s+in)\s+(?:[^\n.;:§]{1,60}?\s(?:and|or)\s+)?Contract\s+§(\d+(?:\.\d+)*)")
_CARRY_VALUE_REF_RE = re.compile(r"(?i)\b(?:literal|regex(?:es)?|pattern|warning|log[- ]line|message|string)s?\s+(?:(?:prescribed|specified|stated|given|listed|quoted|written|defined)\s+)?(?:in|from)\s+the\s+(?:(?:log[- ]line\s+register\s+in\s+the\s+)?carried section|carried\s+log[- ]line\s+register)\b")
_EXACT_VALUE_RE = re.compile(r"(?i)\bexact\s+wording\b|\bwith\s+(?:the\s+)?exact\s+(?:messages?|text|strings?)\b")
_VALUE_FOLLOWS_RE = re.compile(r"\s*[:(]?\s*(?:\w+:\s*)?`")
_VALUE_INTRODUCED_RE = re.compile(r"(?:[ \t]*(?:,|\band\b|\bor\b|§\d+(?:\.\d+)*))*[ \t]*:[ \t]*$")
_LIST_ITEM_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+\.|\(\d+\))[ \t]")
_HANDOFF_ITEM_RE = re.compile(r"(?i)\b(?:REQUIRED|cases?|items?)\s+\(?(\d+)\)?")
_HANDOFF_REF_ITEM_RE = re.compile(r"(?i)[ \t]*(?:\[[^\]\n]+\][ \t]*)?(?:(?:tests?|items?|cases?)[ \t]+)?\(?(\d+)\)?")
_HANDOFF_LIST_RE = re.compile(r"(?i)\b(?:tests?|propert(?:y|ies)|behaviou?rs?|REQUIRED|cases?|criteri(?:on|a))\b")
_HANDOFF_LIST_WINDOW = 40


def _synthesized_part(text: str) -> str:
    """Return the text before the carried-text heading (the whole text without one)."""
    return text.split(f"\n{_CARRY_HEADING}\n", 1)[0]


def _read_whole_for_sweep(path: Path) -> str | None:
    """Read ``path`` whole for a warning sweep; log and return None when unreadable."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        logger.warning("Could not read %s for the warning sweep: %s", path, exc)
        return None


def _read_for_sweep(path: Path) -> str | None:
    """Read ``path`` for a warning sweep, keeping the synthesized part only."""
    text = _read_whole_for_sweep(path)
    return None if text is None else _synthesized_part(text)


def _strip_casualties(text: str) -> List[str]:
    """Regex literals in ``text`` the tag strip would alter."""
    if _PRODUCES_MARKER not in text:
        return []
    stripped = _strip_produces_tags(text)
    return [
        m.group(0) for m in _REGEX_LITERAL_RE.finditer(text)
        if m.group(0) not in stripped
    ]


def _span_casualties(text: str) -> List[str]:
    """Stripped lines holding a code span the tag strip would alter."""
    if _PRODUCES_MARKER not in text:
        return []
    out: List[str] = []
    for line in text.splitlines():
        if _PRODUCES_MARKER not in line:
            continue
        stripped = line.strip()
        if stripped in out:
            continue
        for match in _CODE_SPAN_RE.finditer(line):
            if _PRODUCES_TAG_RE.fullmatch(match.group(0)):
                continue
            if _PRODUCES_TAG_RE.search(match.group(2)):
                out.append(stripped)
                break
    return out


def _scan_absence_prescriptions(text: str) -> List[str]:
    """R1 lines without the guard, then (guard nowhere in the text) the first R2 line."""
    lines = text.splitlines()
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
    """Lines pinning a placeholder body to NotImplementedError (R3)."""
    return [
        line for line in text.splitlines()
        if _PLACEHOLDER_PIN_RE.search(line) and not _PLACEHOLDER_SCAN_GUARD_RE.search(line)
    ]


def _scan_scoped_absences(text: str) -> List[str]:
    """Lines verifying a scoped absence without a behavioural guard (R4)."""
    return [
        line for line in text.splitlines()
        if _SCOPED_ABSENCE_RE.search(line) and not _BEHAVIOURAL_GUARD_RE.search(line)
    ]


def _golden_bullet_lines(golden_text: str) -> List[Tuple[int, List[str]]]:
    """Split a golden into ``(ordinal, lines)``: a bullet opens on an unindented numbered
    line and runs, indented or not, to the next opening or a ``#`` / ``**[`` line."""
    bullets: List[Tuple[int, List[str]]] = []
    current: List[str] | None = None
    for line in golden_text.splitlines():
        match = _GOLDEN_BULLET_RE.match(line)
        if match:
            current = [line]
            bullets.append((int(match.group(1)), current))
        elif line.startswith("#") or line.startswith("**["):
            current = None
        elif current is not None:
            current.append(line)
    return bullets


def _golden_must_carry_tests(golden_text: str) -> Dict[int, List[str]]:
    """Map golden bullet ordinals to the bare test names they cite (last bullet wins)."""
    owner: Dict[str, int] = {}
    for ordinal, lines in _golden_bullet_lines(golden_text):
        for line in lines:
            for name in _GOLDEN_TEST_NAME_RE.findall(line):
                owner.pop(name, None)
                owner[name] = ordinal
    carries: Dict[int, List[str]] = {}
    for name, ordinal in owner.items():
        carries.setdefault(ordinal, []).append(name)
    return carries


def _carries_test_name(text: str, name: str) -> bool:
    """True when ``name`` appears as a whole word not right after "do not write"."""
    for match in re.finditer(rf"\b{re.escape(name)}\b", text):
        window = text[max(0, match.start() - 40):match.start()]
        if not _NOT_A_CARRY_RE.search(window):
            return True
    return False


def _golden_bullets(golden_text: str) -> Dict[int, str]:
    """Map golden bullet ordinals to their full bullet text."""
    return {
        ordinal: "\n".join(lines).rstrip()
        for ordinal, lines in _golden_bullet_lines(golden_text)
    }


def _contract_section(contract_text: str, section: str) -> str | None:
    """Text under the numbered heading ``section``, up to the next numbered heading of
    the same or a higher level (unnumbered headings stay inside); None when absent."""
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
        return contract_text[start:end]
    return None


def _contract_group(section_text: str, label: str) -> List[str]:
    """The lines of the one group led by ``label``: its lead line, then every blank or
    indented line up to the first unindented non-blank one."""
    lines = section_text.splitlines()
    label_re = re.compile(rf"{re.escape(label)}(?![\w-])")
    starts = []
    for index, line in enumerate(lines):
        lead = _GROUP_LEAD_RE.match(line)
        if lead and label_re.match(lead.group(1)):
            starts.append(index)
    if len(starts) != 1:
        raise ValueError(f"{len(starts)} groups led by [{label}], not one")
    group = [lines[starts[0]]]
    for line in lines[starts[0] + 1:]:
        if line.strip() and line[:1] not in (" ", "\t"):
            break
        group.append(line)
    return group


def _parse_carry_items(spec: str) -> Tuple[List[int], bool]:
    """Parse ``3, 1-3`` / ``(2)-(3)`` into item numbers and whether they are parenthesized."""
    numbers: List[int] = []
    styles: set[bool] = set()
    for raw in spec.split(","):
        part = raw.strip()
        bounds: List[int] = []
        pieces = _RANGE_DASH_RE.split(part)
        if len(pieces) > 2:
            raise ValueError(f"{part!r} is not an item number or range")
        for piece in pieces:
            match = _CARRY_ITEM_RE.match(piece.strip())
            if match is None:
                raise ValueError(f"{part!r} is not an item number or range")
            bounds.append(int(match.group(2)))
            styles.add(match.group(1) is not None)
        if len(bounds) == 2 and bounds[0] > bounds[1]:
            raise ValueError(f"{part!r} runs backwards")
        numbers.extend(range(bounds[0], bounds[-1] + 1))
    if len(styles) > 1:
        raise ValueError("it mixes (n) and n items")
    return numbers, True in styles


def _carry_items(block: str, parenthesized: bool) -> Tuple[List[str], Dict[int, str], set[int]]:
    """Items of one marker style at the shallowest depth, the lines before the first
    item, and the lazy items (ended by a non-break line right after a non-blank line)."""
    lines = block.splitlines()
    style_group = 3 if parenthesized else 2
    depths = []
    for line in lines:
        marker = _ITEM_MARKER_RE.match(line)
        if marker and marker.group(style_group) is not None:
            depths.append(len(marker.group(1)))
    if not depths:
        return list(lines), {}, set()
    depth = min(depths)
    lead: List[str] = []
    items: Dict[int, str] = {}
    lazy: set[int] = set()
    number: int | None = None
    buf: List[str] = []

    def finish(terminator: str | None) -> None:
        text = "\n".join(buf).rstrip()
        if number is not None and number not in items:
            items[number] = text
            if (
                terminator is not None
                and buf[-1].strip()
                and not _LIST_BREAK_RE.match(terminator)
            ):
                lazy.add(number)

    for line in lines:
        marker = _ITEM_MARKER_RE.match(line)
        if (
            marker is not None
            and marker.group(style_group) is not None
            and len(marker.group(1)) == depth
        ):
            if number is not None:
                finish(line)
            number = int(marker.group(style_group))
            buf = [line]
        elif number is not None:
            if not line.strip() or len(line) - len(line.lstrip(" \t")) > depth:
                buf.append(line)
            else:
                finish(line)
                number = None
                buf = []
        elif not items:
            lead.append(line)
    if number is not None:
        finish(None)
    return lead, items, lazy


def _resolve_carry_ref(
    ref: str, contract_text: str
) -> Tuple[str, List[Tuple[int, int, bool]]]:
    """Resolve one ``§<section> [<group>] <items>`` reference into its carried block."""
    match = _CARRY_REF_RE.match(ref)
    if match is None:
        raise ValueError("it is not of the form §<section> [<group>] <items>")
    section, group, spec = match.group(1), match.group(2), match.group(3)
    body = _contract_section(contract_text, section)
    if body is None:
        raise ValueError(f"the contract has no §{section}")
    if group is not None:
        body = "\n".join(_contract_group(body, group))
    numbers, parenthesized = _parse_carry_items(spec)
    lead_lines, items, lazy = _carry_items(body, parenthesized)
    wanted = list(dict.fromkeys(numbers))
    missing = [n for n in wanted if n not in items]
    if missing:
        raise ValueError(f"no item {', '.join(str(n) for n in missing)} there")
    parts = [f"{_CARRIED_FROM_PREFIX}{ref}*"]
    lead = "\n".join(lead_lines).rstrip()
    if group is not None and lead:
        parts.append(lead)
    parts.append("\n".join(items[n] for n in wanted))
    triples = [(n, items[n].count("\n") + 1, n in lazy) for n in wanted]
    return "\n\n".join(parts), triples


def _carry_resolutions(
    golden_text: str, contract_text: str
) -> Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]]:
    """Resolve every ``*Carry:*`` reference of every golden bullet."""
    resolutions: Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]] = {}
    for ordinal, bullet in _golden_bullets(golden_text).items():
        resolved: List[Tuple[str, str, List[Tuple[int, int, bool]]]] = []
        for line in bullet.splitlines():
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
                resolved.append((ref, text, items))
        resolutions[ordinal] = resolved
    return resolutions


def _carry_appendices(golden_text: str, contract_text: str) -> Dict[int, str]:
    """Build each golden bullet's appendix: the bullet, then its resolved references."""
    resolutions = _carry_resolutions(golden_text, contract_text)
    appendices: Dict[int, str] = {}
    for ordinal, bullet in _golden_bullets(golden_text).items():
        parts = [bullet] + [text for _, text, _ in resolutions.get(ordinal, [])]
        appendix = _strip_produces_tags("\n\n".join(parts))
        appendices[ordinal] = _HISTORY_LABEL_RE.sub("", appendix)
    return appendices


def _citation_group(label: str) -> str:
    """Normalize a group label: no backticks, collapsed whitespace, case-folded."""
    return " ".join(label.replace("`", "").split()).casefold()


def _open_fence_line(synthesized: str) -> int | None:
    """1-based line of the last fence line when their count is odd, else None."""
    fences = [
        number for number, line in enumerate(synthesized.splitlines(), 1)
        if _FENCE_RE.match(line)
    ]
    return fences[-1] if len(fences) % 2 else None


def _introduces_value(lines: List[str], index: int, end: int) -> bool:
    """True when the next non-blank line after ``lines[index]`` opens a value block.

    ``end`` (the match end on the line) is part of the call shape; the colon test on
    the line itself is the caller's, through ``_VALUE_INTRODUCED_RE``.
    """
    current = lines[index]
    for nxt in lines[index + 1:]:
        if not nxt.strip():
            continue
        indent = len(nxt) - len(nxt.lstrip(" \t"))
        if indent > len(current) - len(current.lstrip(" \t")):
            return True
        if _FENCE_RE.match(nxt):
            return True
        return bool(_LIST_ITEM_RE.match(nxt)) and not _LIST_ITEM_RE.match(current)
    return False


def _false_carried_citations(text: str) -> List[Tuple[int, str]]:
    """Lines of the synthesized part citing the carried section for text it lacks."""
    synthesized = _synthesized_part(text)
    if len(synthesized) == len(text):
        return []
    carried = text[len(synthesized):]
    clean = _COVERS_HEADER_RE.sub("", carried)
    held_sections = {m.group(1) for m in _CITED_SECTION_RE.finditer(clean)}
    held_groups: set[Tuple[str, str]] = set()
    open_blocks: set[str] = set()
    blocks: List[Tuple[str, set[int]]] = []
    for line in clean.splitlines():
        if not line.startswith(_CARRIED_FROM_PREFIX):
            continue
        inner = line[len(_CARRIED_FROM_PREFIX):].rstrip()
        inner = inner[:-1] if inner.endswith("*") else inner
        ref = _CARRY_REF_RE.match(inner)
        if ref is None:
            continue
        section, group, spec = ref.group(1), ref.group(2), ref.group(3)
        held_sections.add(section)
        if group is None:
            open_blocks.add(section)
        else:
            held_groups.add((section, _citation_group(group)))
        try:
            numbers = set(_parse_carry_items(spec)[0])
        except ValueError:
            numbers = set()
        blocks.append((section, numbers))

    def held(section: str, group: str | None) -> bool:
        if group is None:
            return section in held_sections
        return section in open_blocks or (section, _citation_group(group)) in held_groups

    original = synthesized.splitlines()
    masked = _mask_code(synthesized).splitlines()

    def value_follows(index: int, end: int) -> bool:
        line = original[index]
        if _VALUE_FOLLOWS_RE.match(line, end):
            return True
        return (
            _VALUE_INTRODUCED_RE.match(line, end) is not None
            and _introduces_value(original, index, end)
        )

    def handoff_held(index: int, match: re.Match) -> bool:
        section = match.group(1)
        relevant = [nums for sec, nums in blocks if section == sec or section.startswith(sec + ".")]
        if not relevant:
            return False
        line = original[index]
        carried_items = set().union(*relevant)
        named = {int(n) for n in _HANDOFF_ITEM_RE.findall(line)}
        ref_item = _HANDOFF_REF_ITEM_RE.match(line, match.end())
        if ref_item:
            named.add(int(ref_item.group(1)))
        if named & carried_items:
            return True
        window = line[max(0, match.start() - _HANDOFF_LIST_WINDOW):match.start()]
        return _HANDOFF_LIST_RE.search(window) is not None

    def flagged(index: int) -> bool:
        mline, oline = masked[index], original[index]
        claim = _CARRY_CLAIM_RE.search(mline) is not None
        cites = [
            (m.group(1), _CITED_SECTION_RE.match(oline, m.start()).group(2))
            for m in _CITED_SECTION_RE.finditer(mline)
        ]
        for section, group in cites:
            if not held(section, group) and (claim or group is not None):
                return True
        if claim and not cites:
            phrase = _CARRY_PRESCRIBED_RE.search(mline)
            if phrase is not None:
                spans = [
                    (m.start(), m.group(2).strip()) for m in _INLINE_CODE_RE.finditer(oline)
                    if len(m.group(2).strip()) >= 3
                ]
                after = [s for s in spans if s[0] >= phrase.end()]
                if any(content not in carried for _, content in (after or spans)):
                    return True
            for ref in _CARRY_VALUE_REF_RE.finditer(mline):
                if not value_follows(index, ref.end()):
                    return True
        for cite in _CONTRACT_CITE_RE.finditer(mline):
            before = mline[:cite.start()]
            if cite.group(0)[:4].lower() == "from" and before.count("(") > before.count(")"):
                continue
            if not value_follows(index, cite.end()) and not handoff_held(index, cite):
                return True
        for exact in _EXACT_VALUE_RE.finditer(mline):
            if not value_follows(index, exact.end()):
                return True
        return False

    return [
        (index + 1, original[index].strip())
        for index in range(min(len(original), len(masked)))
        if masked[index].strip() and flagged(index)
    ]


# --- execute(), the composer, the Phase-2 gather and the realized-file check (section 4.3.4.5) ---
_GATE_SECTIONS_RE = re.compile(r"^\*\*Gate sections:\*\*\s*(.+)$", re.MULTILINE)
_INDEX_ROW_RE = re.compile(r"^\| (\d+) \|")
_MANIFEST_HEADING_RE = re.compile(r"^#{2,4}\s+(\d+(?:\.\d+)*[a-z]?)", re.MULTILINE)
_GENERATED_HEADING_RE = re.compile(r"^###\s+Milestone\b[^\n:]*:?", re.MULTILINE)
_STAMPED_HEADING_TITLE_RE = re.compile(r"^(###\s+Milestone\b[^\n:]*:)([^\n]*)", re.MULTILINE)
_LOCAL_LABEL_LEAD_RE = re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+(?=\S)")
_LOCAL_LABEL_TAIL_RE = re.compile(r"(?<=\S)[ \t]*\(M\d+\)[ \t]*$")
_INDEX_HEADER = "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"
_INDEX_SEPARATOR = "|---|---|---|---|---|---|"


def _assert_unique_ordinals(plan_entries: list) -> None:
    """Raise RuntimeError when two parsed plan entries carry the same ordinal."""
    seen: set = set()
    for entry in plan_entries:
        ordinal = entry[0]
        if ordinal in seen:
            raise RuntimeError(
                f"Duplicate milestone ordinal {ordinal} in the parsed plan. Each plan "
                "entry must carry a unique ordinal: a duplicate hands two entries the "
                "same contract excerpt."
            )
        seen.add(ordinal)


def _unlink_quietly(paths: List[Path]) -> None:
    """Unlink every path, passing over an OSError so removal reaches the next one."""
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _strip_local_label(content: str) -> str:
    """Strip a directive-local ``M<n>`` label from the first heading's title only."""
    match = _STAMPED_HEADING_TITLE_RE.search(content)
    if match is None:
        return content
    title = match.group(2)
    title = _LOCAL_LABEL_LEAD_RE.sub(" ", title, count=1)
    title = _LOCAL_LABEL_TAIL_RE.sub("", title, count=1)
    if not title.strip():
        return content
    return content[:match.start(2)] + title + content[match.end(2):]


class LSEAgent:
    def __init__(self, llm_config: Dict[str, Any] | None = None):
        # llm_config is reserved for future override (amendment #100); unused.
        self._model = get_default_gemini_model()
        self._persona = _load_lse_persona()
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
        directive_text = state["directive"]
        directive_path_str = state.get("metadata", {}).get("directive_path", "")
        directive_path = Path(directive_path_str)
        contract_path = directive_path.with_suffix(".contract.md")
        golden_path_file = directive_path.with_suffix(".golden.md")

        if contract_path.exists():
            contract_text = contract_path.read_text(encoding="utf-8")
            logger.info("Stage 6.5: loaded contract sidecar %s.", contract_path)
        else:
            contract_text = ""

        if _SD_CLASS_RE.match(directive_path.stem) and not golden_path_file.exists():
            raise RuntimeError(
                f"SD-class directive {directive_path.stem} has no golden path sidecar "
                f"{directive_path.stem}.golden.md; the sidecar is produced at the "
                "Framework Architect close packet. Generate it there; routing will not "
                "fall back to an embedded Golden Path or an LLM plan."
            )

        if golden_path_file.exists():
            logger.info(
                "Stage 6.5 Tier 3: routing on golden path sidecar %s.", golden_path_file
            )
            golden_text = golden_path_file.read_text(encoding="utf-8")
            return contract_text, golden_text, golden_text

        embedded_text = _extract_golden_path(directive_text)
        if embedded_text:
            logger.info(
                "Stage 6.5 Tier 4: routing on the embedded Golden Path in %s.",
                directive_path.name,
            )
            return contract_text, "", embedded_text

        logger.info(
            "Stage 6.5 Tier 5: no golden path for %s; generating a plan.",
            directive_path.name,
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

    def _compute_scope_map(
        self,
        plan_entries: list[tuple[int, str, str]] | None,
        contract_text: str,
        golden_text: str,
    ) -> dict[int, list[str]]:
        if not contract_text.strip():
            return {}
        golden = _mask_code(golden_text)
        if _COVERAGE_MAP_RE.search(golden) is None:
            logger.warning(_NO_COVERAGE_MAPS_WARNING)
            return {}
        header = _GLOBAL_SECTIONS_RE.search(golden)
        if header is None:
            raise RuntimeError(
                "Stage 6.5 golden path carries coverage maps but no "
                "'**Global sections:**' header."
            )
        global_sections = list(dict.fromkeys(_tokenize_sections(header.group(1))))

        own_sections: dict[int, list[str]] = {}
        current: int | None = None
        for line in golden.splitlines():
            bullet = _GOLDEN_BULLET_RE.match(line)
            if bullet is not None:
                current = int(bullet.group(1))
            if current is None:
                continue
            for marker in _COVERAGE_MAP_RE.finditer(line):
                own_sections.setdefault(current, []).extend(
                    _tokenize_sections(marker.group(1))
                )

        scope_map: dict[int, list[str]] = {
            ordinal: list(dict.fromkeys(global_sections + own))
            for ordinal, own in own_sections.items()
        }

        uncovered: list[int] = []
        for entry in plan_entries or []:
            try:
                ordinal = int(entry[0])
            except (TypeError, ValueError, IndexError, KeyError):
                continue
            if ordinal not in scope_map:
                uncovered.append(ordinal)
        if uncovered:
            logger.debug(_UNCOVERED_PLAN_DEBUG, uncovered)
        logger.info(_SCOPE_MAP_SUMMARY_INFO, len(scope_map), len(global_sections))
        return scope_map

    def _slice_to_excerpts(
        self,
        scope_map: Dict[int, List[str]],
        contract_text: str,
    ) -> Dict[int, str]:
        masked = _mask_code(contract_text)
        # Each heading: (start offset, level, bare section id), in document order.
        headings: List[Tuple[int, int, str]] = [
            (m.start(), len(m.group(1)), m.group(2))
            for m in _CONTRACT_HEADING_RE.finditer(masked)
        ]
        index: Dict[str, List[int]] = {}
        for pos, (_start, _level, sid) in enumerate(headings):
            index.setdefault(sid, []).append(pos)

        def full_span(pos: int) -> Tuple[int, int]:
            start, level, _sid = headings[pos]
            for nxt in range(pos + 1, len(headings)):
                if headings[nxt][1] <= level:
                    return start, headings[nxt][0]
            return start, len(contract_text)

        def intro_span(pos: int) -> Tuple[int, int]:
            start = headings[pos][0]
            end = headings[pos + 1][0] if pos + 1 < len(headings) else len(contract_text)
            return start, end

        excerpts: Dict[int, str] = {}
        for ordinal, tokens in scope_map.items():
            listed = [_normalize_section_id(t) for t in tokens]
            for token, raw in zip(listed, tokens):
                if token not in index:
                    raise RuntimeError(
                        f"Stage 6.5: scope token {raw!r} for milestone {ordinal} "
                        "resolves to no heading in the contract."
                    )
            listed_set = set(listed)
            spans: List[Tuple[int, int]] = []
            for token in listed_set:
                for pos in index[token]:
                    spans.append(full_span(pos))
                parts = token.split(".")
                for depth in range(1, len(parts)):
                    ancestor = ".".join(parts[:depth])
                    if ancestor in listed_set:
                        continue
                    for pos in index.get(ancestor, []):
                        spans.append(intro_span(pos))
            spans.sort()
            merged: List[List[int]] = []
            for start, end in spans:
                if merged and start <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], end)
                else:
                    merged.append([start, end])
            excerpts[ordinal] = "\n\n".join(
                contract_text[s:e].strip("\n") for s, e in merged
            )
        logger.info(_SLICE_SUMMARY_INFO, len(excerpts), len(headings))
        return excerpts

    def _finalize_plan(self, plan_entries, plan_text, project_context, directive_path) -> int:
        if not plan_entries:
            raise RuntimeError(
                "Milestone plan parsing produced zero entries. Plan text may not match "
                f"expected format. Raw plan text: {plan_text[:500]}"
            )
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        milestones_dir.mkdir(parents=True, exist_ok=True)
        existing_nums: List[int] = []
        for path in milestones_dir.glob("MILESTONE_*.md"):
            match = _MILESTONE_FILE_RE.match(path.name)
            if match:
                existing_nums.append(int(match.group(1)))
        starting_number = max(existing_nums) + 1 if existing_nums else 1
        for index in range(len(plan_entries)):
            plan_entries[index] = (starting_number + index, *tuple(plan_entries[index])[1:])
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
        problems: List[str] = []
        if "Acceptance Criteria" not in content:
            problems.append("no 'Acceptance Criteria' section")
        if "Verification" not in content:
            problems.append("no 'Verification' section")
        non_empty = [line.rstrip() for line in content.splitlines() if line.strip()]
        last_line = non_empty[-1] if non_empty else ""
        if not last_line or not last_line.endswith(_COMPLETE_LINE_ENDINGS):
            problems.append(f"last line ends mid-line: {last_line[-60:]!r}")
        if len(non_empty) == 1:
            problems.append("entire body is a single line (a container repr?)")
        if problems:
            raise RuntimeError(
                f"Milestone {milestone_num} generation is structurally incomplete "
                f"({'; '.join(problems)}). Remedy: {_MILESTONE_TRUNCATION_REMEDY}."
            )

    async def _generate_with_retry(self, prompt: tuple[str, str], milestone_num: int) -> str:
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
                    milestone_num, attempt, _MILESTONE_GEN_ATTEMPTS, exc,
                )
                last_error = exc
        raise RuntimeError(
            f"Milestone {milestone_num} generation failed on all "
            f"{_MILESTONE_GEN_ATTEMPTS} attempts. Last error: {last_error}"
        )

    def _run_milestone_paths(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> List[Path]:
        """The one window projection: the unresolved milestone paths of a plan."""
        return [
            Path(project_context) / ".ai" / "milestones" / f"MILESTONE_{starting_number + i}.md"
            for i in range(len(plan_entries))
        ]

    def _warn_strip_casualties(self, plan_text: str, contract_text: str) -> None:
        """Warn once per distinct regex literal or code span the tag strip would alter."""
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
        """Warn on absence prescriptions, placeholder pins and scoped absences."""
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
                    "Milestone %d pins a placeholder body to NotImplementedError (the "
                    "milestone that fills it in will break the test): %s",
                    number, line,
                )
            for line in _scan_absence_prescriptions(text):
                logger.warning(
                    "Milestone %d prescribes an absence without the inspection-only marker "
                    "(a test may assert a later method is absent): %s",
                    number, line,
                )
            for line in _scan_scoped_absences(text):
                logger.warning(
                    "Milestone %d verifies a scoped absence (test it behaviourally; a "
                    "source grep breaks when a later milestone uses the name for another "
                    "purpose): %s",
                    number, line,
                )

    def _warn_dropped_must_carries(
        self,
        must_carries: Dict[int, List[str]],
        plan_entries: list,
        starting_number: int,
        project_context: str,
    ) -> Dict[int, List[str]]:
        """Warn on golden-bullet test names a milestone file dropped; keyed by position."""
        dropped: Dict[int, List[str]] = {}
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for i, path in enumerate(paths):
            if not path.exists():
                continue
            text = _read_for_sweep(path)
            if text is None:
                continue
            for name in must_carries.get(i, []):
                if _carries_test_name(text, name):
                    continue
                logger.warning(
                    "Milestone %d drops a test its golden bullet names (a must-carry the "
                    "planner did not keep): %s",
                    starting_number + i, name,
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
        """Append each position's carried text to its milestone file; roll back on failure."""
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        appended = 0
        try:
            for i, path in enumerate(paths):
                if not carried.get(i) or not path.exists():
                    continue
                content = path.read_text(encoding="utf-8").rstrip("\n")
                path.write_text(
                    f"{content}\n\n{_CARRY_HEADING}\n\n{_CARRY_PREAMBLE}\n\n{carried[i]}\n",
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
                appended, _CARRY_HEADING,
            )
        return appended

    def _warn_false_carried_citations(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> Dict[int, List[int]]:
        """Warn on lines citing the carried section for text it does not hold."""
        flagged: Dict[int, List[int]] = {}
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for i, path in enumerate(paths):
            if not path.exists():
                continue
            text = _read_whole_for_sweep(path)
            if text is None:
                continue
            number = starting_number + i
            fence_line = _open_fence_line(_synthesized_part(text))
            if fence_line is not None:
                logger.warning(
                    "Milestone %d has an unterminated code fence at line %d: the "
                    "carried-citation check reads nothing after it",
                    number, fence_line,
                )
            hits = _false_carried_citations(text)
            for line_num, line_text in hits:
                logger.warning(
                    "Milestone %d cites the carried section for text it does not hold "
                    "(the coding agent never sees it): line %d: %s",
                    number, line_num, line_text,
                )
            if hits:
                flagged[i] = [line_num for line_num, _ in hits]
        return flagged

    def _warn_uncovered_sections(
        self,
        scope_map: Dict[int, List[str]],
        contract_text: str,
        golden_text: str,
    ) -> None:
        """Warn on contract headings no slice covers (ancestor/descendant closure, gates skipped)."""
        if not scope_map:
            return
        covered = {
            _normalize_section_id(token)
            for tokens in scope_map.values()
            for token in tokens
        }
        gate_header = _GATE_SECTIONS_RE.search(_mask_code(golden_text))
        gates = (
            [_normalize_section_id(t) for t in _tokenize_sections(gate_header.group(1))]
            if gate_header is not None
            else []
        )
        headings = {m.group(2) for m in _CONTRACT_HEADING_RE.finditer(_mask_code(contract_text))}
        dark_sections = set()
        for heading in headings:
            if any(heading == g or heading.startswith(g + ".") for g in gates):
                continue
            if any(
                heading == c or heading.startswith(c + ".") or c.startswith(heading + ".")
                for c in covered
            ):
                continue
            dark_sections.add(heading)
        if dark_sections:
            logger.warning(
                f"contract sections in no milestone slice: {sorted(dark_sections)} "
                "— prescription the LSE will never see"
            )

    async def execute(self, state: GraphState) -> Dict[str, Any]:
        for key in ("directive", "project_context"):
            if not state.get(key):
                raise ValueError(
                    f"LSEAgent.execute requires state['{key}'] to be present and non-empty."
                )
        directive_path = self._directive_path(state)
        project_context = state["project_context"]

        contract_text, golden_text, plan_text = await self._derive_stage65_sidecars(state)

        plan_entries = _parse_plan(plan_text)
        _assert_unique_ordinals(plan_entries)

        scope_map = self._compute_scope_map(plan_entries, contract_text, golden_text)
        excerpts = self._slice_to_excerpts(scope_map, contract_text)

        # Step 6b: re-key by plan position and by position-keyed must-carries, both
        # BEFORE _finalize_plan rewrites every entry[0] to a file number.
        excerpts = {index: excerpts.get(entry[0], "") for index, entry in enumerate(plan_entries)}
        carries = _golden_must_carry_tests(golden_text)
        must_carries = {i: carries.get(entry[0], []) for i, entry in enumerate(plan_entries)}

        # Step 6c: run-level sweeps over the whole contract.
        self._warn_uncovered_sections(scope_map, contract_text, golden_text)
        self._warn_strip_casualties(plan_text, contract_text)

        # Step 6d: carried text, resolved before _finalize_plan and any LLM call.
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
            len(plan_entries), starting_number,
        )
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
        prompt = self._render_milestone_prompt(
            milestone_num, title, description, plan_text, contract_excerpt=contract_excerpt
        )
        content = await self._generate_with_retry(prompt, milestone_num)
        return (milestone_num, content)

    def _archive_lse_inputs(
        self,
        plan_entries: list,
        plan_text: str,
        excerpts: Dict[int, str],
        starting_number: int,
        project_context: str,
    ) -> None:
        archive_dir = Path(project_context) / ".ai" / "synthesis"
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "SYSTEM.md").write_text(self._persona, encoding="utf-8")

        index_path = archive_dir / "INDEX.md"
        rows: Dict[int, str] = {}
        if index_path.exists():
            for line in index_path.read_text(encoding="utf-8").splitlines():
                match = _INDEX_ROW_RE.match(line)
                if match:
                    rows[int(match.group(1))] = line

        written = 0
        for index, entry in enumerate(plan_entries):
            number = starting_number + index
            title, scope = entry[1], entry[2]
            excerpt = excerpts.get(index, "")
            _system, human = self._render_milestone_prompt(
                number, title, scope, plan_text, contract_excerpt=excerpt
            )
            (archive_dir / f"MILESTONE_{number}.prompt.md").write_text(human, encoding="utf-8")
            sections = ", ".join(
                dict.fromkeys(_MANIFEST_HEADING_RE.findall(_mask_code(excerpt)))
            ) or "—"
            rows[number] = (
                f"| {number} | {title} | {self._model} | {len(human):,} | "
                f"{len(excerpt):,} | {sections} |"
            )
            written += 1

        lines = [_INDEX_HEADER, _INDEX_SEPARATOR] + [rows[n] for n in sorted(rows)]
        index_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        logger.info(f"LSE synthesis inputs archived: {written} prompts → {archive_dir}")

    def _write_milestone(self, num: int, content: str, project_context: str) -> Path:
        stamped, count = _GENERATED_HEADING_RE.subn(f"### Milestone {num}:", content, count=1)
        if count == 0:
            logger.warning(
                "No '### Milestone' heading found to normalize in milestone %d", num
            )
        else:
            content = _strip_local_label(stamped)
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        milestones_dir.mkdir(parents=True, exist_ok=True)
        path = milestones_dir / f"MILESTONE_{num}.md"
        path.write_text(content, encoding="utf-8")
        return path

    async def _run_phase2_generation(
        self,
        plan_entries: list,
        plan_text: str,
        excerpts: Dict[int, str],
        starting_number: int,
        project_context: str,
    ) -> list:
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
        try:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            failed: List[int] = []
            errors: List[str] = []
            for index, result in enumerate(results):
                if isinstance(result, tuple) and len(result) == 2:
                    continue
                failed.append(starting_number + index)
                if isinstance(result, BaseException):
                    errors.append(f"{type(result).__name__}: {result}")
                else:
                    errors.append(f"invalid result shape: {result!r}")
            if failed:
                raise RuntimeError(
                    f"Incomplete milestone generation: {len(plan_entries) - len(failed)}/"
                    f"{len(plan_entries)} succeeded. Missing milestones: {failed}. "
                    f"Errors: {errors}"
                )
            for index, (_num, content) in enumerate(results):
                self._write_milestone(starting_number + index, content, project_context)
        except BaseException:
            _unlink_quietly(
                self._run_milestone_paths(plan_entries, starting_number, project_context)
            )
            raise
        return results

    def _check_phase2_results(
        self,
        results: list,
        plan_entries: list,
        starting_number: int,
        project_context: str,
    ) -> None:
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        realized_numbers: set[int] = set()
        for path in milestones_dir.glob("MILESTONE_*.md"):
            match = _MILESTONE_FILE_RE.match(path.name)
            if match:
                realized_numbers.add(int(match.group(1)))
        expected_numbers = {starting_number + i for i in range(len(plan_entries))}
        filtered_realized = {n for n in realized_numbers if n in expected_numbers}
        if filtered_realized != expected_numbers:
            _unlink_quietly(
                self._run_milestone_paths(plan_entries, starting_number, project_context)
            )
            raise RuntimeError(
                f"Missing expected milestone files: {expected_numbers - realized_numbers}"
            )
