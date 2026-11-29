"""The Lead Systems Engineer agent: persona loading, LLM configuration and the planning step.

``LSEAgent`` loads its persona once from ``resolve_blueprints_dir()``, raising when the file is
absent, and builds a streaming Gemini client through the LLM factory. The module-level
functions ``_extract_golden_path`` and ``_parse_plan`` are pure and are called bare by later
stages. ``LSEAgent._render_milestone_prompt`` is the pure per-milestone prompt renderer; it
embeds the verbatim prompt contract ``_PROMPT_CONTRACT`` and, with a contract excerpt, the
``_PRECEDENCE_RULE``. ``LSEAgent._derive_stage65_sidecars`` resolves the contract sidecar and
the plan text across routing tiers 3 (golden sidecar), 4 (embedded Golden Path) and 5 (agile
LLM plan), failing loud for an SD-class directive without its golden sidecar.
``LSEAgent._compute_scope_map`` is the pure Stage-6.5 scoping step: it maps each golden bullet
ordinal carrying a coverage map to its in-scope section ids, using the module-level tokenizer
``_tokenize_sections`` shared with the gate-sections sweep.
``LSEAgent._generate_with_retry`` is the reliable-generation primitive: up to
``_MILESTONE_GEN_ATTEMPTS`` LLM calls, each fence-stripped and checked by the output-budget
detector (which fails fast with ``_NoRetryError``) and the structural-completeness guard.
The run-level warning sweeps (contract §4.3.4.6: strip survival, absence prescriptions,
dropped must-carries, false carried citations) read the window ``_run_milestone_paths``
projects and only log; ``_append_carries`` (contract §4.3.4.7) is the one writer, appending
the directive's own text under ``_CARRY_HEADING``.
``LSEAgent.execute`` (contract §4.3.4.5) is the thin single owner that calls all of the above
in order: it archives the synthesis inputs to ``.ai/synthesis/``, generates one LLM response per
milestone in parallel, writes the window all-or-nothing, and re-globs it before the sweeps.
"""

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

# The tag literals below are written as two adjacent string literals ON PURPOSE: written
# joined, the annotation strip would cut them out of the text that prescribes them.
_PRODUCES_TAG_RE = re.compile(r"`?@" r"produces:\s*[^\s`]+`?[ \t]?")
_WRAPPED_PRODUCES_TAG_RE = re.compile(r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?")
_EMPTY_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)?\s*$")
_PRODUCES_MARKER = "@" "produces"

_SD_CLASS_RE = re.compile(r"^SD_\d+")

# Stage-6.5 scoping grammar (contract §4.3.4.1).
_COVERAGE_MAP_RE = re.compile(r"\(Covers Contract\s+([^)]+)\)")
_GOLDEN_BULLET_RE = re.compile(r"^(\d+)\.\s")
_SECTION_SEPARATOR_RE = re.compile(r"[+,]")
_SECTION_TOKEN_RE = re.compile(r"§?\d+(?:\.\d+)*")
_GLOBAL_SECTIONS_RE = re.compile(r"^\*\*Global sections:\*\*\s*(.+)$", re.MULTILINE)
_RANGE_DASH_RE = re.compile(r"[-–—]")
_SECTION_ID_RE = re.compile(r"\d+(?:\.\d+)*")

# Stage-6.5 contract slicing grammar (contract §4.3.4.2).
_CONTRACT_HEADING_RE = re.compile(r"^(#{2,4})\s+(\d+(?:\.\d+)*)", re.MULTILINE)
_FENCE_RE = re.compile(r"^\s*`{3,}")
_INLINE_CODE_RE = re.compile(r"(`+)([^`]*)\1")

# Milestone filename schema (C-012, contract §4.3.4.3).
_MILESTONE_FILE_RE = re.compile(r"^MILESTONE_(\d+)\.md$")

_NO_COVERAGE_MAP_WARNING = (
    "Stage 6.5: a contract is present but the golden path carries no '(Covers Contract ...)' "
    "coverage maps; falling back to the pre-Stage-6.5 shape and injecting no contract excerpt. "
    "An unscoped whole-contract blob is not a substitute for a scoped one — add coverage maps "
    "to the golden path to enable scoping."
)

_PRECEDENCE_RULE = (
    "Precedence Rule: When Plan Context and Contract disagree on a prescription, follow the "
    "Contract."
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

# Reliable-generation primitive (contract §4.3.4.4).
_MILESTONE_GEN_ATTEMPTS = 3
_MILESTONE_TRUNCATION_REMEDY = (
    "re-roll; if it truncates again the section is over-capacity and must be split"
)
_COMPLETE_LINE_ENDINGS = (".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|")
_TRANSPORT_ERRORS = (httpx.TransportError, ConnectionError, TimeoutError)

# Strip-survival sweep, step 6c (contract §4.3.4.6).
_REGEX_LITERAL_RE = re.compile(r"""re\.compile\(\s*r?(?:"[^"\n]*"|'[^'\n]*')""")
_CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")

# Absence and placeholder-pin detectors, step 9a (contract §4.3.4.6).
_ABSENCE_AC_RE = re.compile(r"(?i)(?:\bcontains?\s+no\b[^\n]{0,40}\b(?:stubs?|declarations?)\b|\bdoes\s+not\s+(?:declare|define)\b[^\n]{0,20}`|\bno\b[^\n]{0,40}\b(?:method|stub)\b[^\n]{0,30}\b(?:is|are)\s+declared\b|\bdoes\s+not\s+contain\b[^\n]{0,40}\bstubs?\b)")
_NO_STUB_CLAUSE_RE = re.compile(r"(?i)\b(?:do\s+not|must\s+not)\b[^\n]{0,40}?\b(?:declare|stub)\b[^\n]{0,80}?`(?:_[A-Za-z]\w*|execute)(?:\(\))?`")
_ABSENCE_GUARD_RE = re.compile(r"(?i)inspection-only|no test asserts absence|do not assert (?:the )?absence|verified by (?:code |review )?inspection|\bdo\s+not\b[^\n]{0,40}\bassert\w*\b[^\n]{0,100}\bare\s+absent\b")
_PLACEHOLDER_PIN_RE = re.compile(r"(?i)\b(?:asserts?|pytest\.raises)\b[^\n]{0,120}\bNotImplementedError\b")
_PLACEHOLDER_SCAN_GUARD_RE = re.compile(r"(?i)\bno\b[^\n]{0,80}\bplaceholder\b|no_placeholder")
_SCOPED_ABSENCE_RE = re.compile(r"(?i)\bverify\s+no\b[^\n]{0,160}\bfor\s+\w")
_BEHAVIOURAL_GUARD_RE = re.compile(r"(?i)\bbehaviou?ral(?:ly)?\b|\bdecoy\b")

# Must-carry survival check, step 9b (contract §4.3.4.6).
_GOLDEN_TEST_NAME_RE = re.compile(r"`(?:Test\w+::)?(test_\w+)`")
_NOT_A_CARRY_RE = re.compile(r"(?i)\b(?:do\s+not|must\s+not|never)\s+(?:write|re-?declare|re-?define)\s+(?:the\s+)?`?$")
_CARRY_WINDOW = 40

# The carried text, steps 6d and 9c (contract §4.3.4.7).
_CARRY_HEADING = "## Carried from the directive"
_CARRY_PREAMBLE = (
    "The text below is the directive's own, copied verbatim. Where it and the specification "
    "above differ, the text below governs."
)
_CARRY_LINE_RE = re.compile(r"^[ \t]*\*Carry:\*[ \t]*(.+?)[ \t]*$")
_CARRY_REF_RE = re.compile(r"^§(\d+(?:\.\d+)*)(?:\s+\[([^\]]+)\])?\s+(\S.*)$")
_CARRY_ITEM_RE = re.compile(r"^(\()?(\d+)(?(1)\))$")
_ITEM_MARKER_RE = re.compile(r"^([ \t]*)(?:(\d+)\.|\((\d+)\))[ \t]")
_GROUP_LEAD_RE = re.compile(r"^[-*][ \t]+\*\*(.+?)\*\*")
_LIST_BREAK_RE = re.compile(r"^[ \t]*(?:#|[-*+][ \t]|\d+\.[ \t]|\(\d+\)[ \t])")
_HISTORY_LABEL_RE = re.compile(r"[ \t]*\((?i:amendments?) #[^()\n]*\)")
_CARRIED_FROM_PREFIX = "*From the contract: "

# Carried-citation check, step 9d (contract §4.3.4.6).
_CARRY_CLAIM_RE = re.compile(r"(?i)\bcarried section\b|\bcarried\s+§|\bas carried\b|\bcarried from the directive\b")
_CARRY_PRESCRIBED_RE = re.compile(r"(?i)\b(?:as\s+(?:prescribed|stated|given|listed|specified|pinned|quoted|written)\s+in|see|per)\s+the\s+carried section\b")
_CITED_SECTION_RE = re.compile(r"§(\d+(?:\.\d+)*)(?:\s*\[([^\]\n]+)\])?")
_COVERS_HEADER_RE = re.compile(r"\(Covers Contract[^)\n]*\)")
_MIN_CITED_SPAN = 3

# Coverage-completeness sweep, step 6c (contract §4.3.4.5).
_GATE_SECTIONS_RE = re.compile(r"^\*\*Gate sections:\*\*\s*(.+)$", re.MULTILINE)

# Synthesis input archive (contract §4.3.4.5).
_INDEX_HEADER = (
    "| N | title | model | prompt bytes | excerpt bytes | sections in slice |\n"
    "|---|---|---|---|---|---|"
)
_INDEX_ROW_RE = re.compile(r"^\| (\d+) \|")
_MANIFEST_HEADING_RE = re.compile(r"^#{2,4}\s+(\d+(?:\.\d+)*[a-z]?)", re.MULTILINE)

# Heading stamp and local-label strip (contract §4.3.4.5).
_GENERATED_HEADING_RE = re.compile(r"^###\s+Milestone\b[^\n:]*:?", re.MULTILINE)
_LOCAL_LABEL_LEAD_RE = re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+(?=\S)")
_LOCAL_LABEL_TAIL_RE = re.compile(r"(?<=\S)[ \t]*\(M\d+\)[ \t]*$")


class _NoRetryError(RuntimeError):
    """A generation failure the retry loop must not retry (the output-budget ceiling)."""


def _strip_produces_tags(text: str) -> str:
    """Remove produces-annotation tags from ``text``.

    Tags wrapped across one line break are replaced by a newline first; then each line still
    holding a tag loses its single-line tags and trailing whitespace, and is dropped whole when
    nothing but an (optional) list marker remains. Other lines are left byte-for-byte intact.
    """
    if _PRODUCES_MARKER not in text:
        return text
    text = _WRAPPED_PRODUCES_TAG_RE.sub("\n", text)
    kept: List[str] = []
    for line in text.split("\n"):
        if _PRODUCES_MARKER in line:
            line = _PRODUCES_TAG_RE.sub("", line).rstrip()
            if _EMPTY_LIST_ITEM_RE.match(line):
                continue
        kept.append(line)
    return "\n".join(kept)


def _normalize_section_id(token: str) -> str:
    """Strip surrounding whitespace and a leading ``§`` from a section token."""
    return token.strip().lstrip("§").strip()


def _mask_code(text: str) -> str:
    """Return a length- and offset-preserving copy of ``text`` with code blanked to spaces.

    Lines are scanned in order: a backtick fence line (``_FENCE_RE``) toggles the fenced state
    and is blanked, every line inside a fence is blanked, and an unterminated fence blanks to
    the end of the text. Outside fences, inline code spans are blanked. Newlines are kept, so
    every character index in the result lines up with ``text``.
    """
    masked: List[str] = []
    in_fence = False
    for line in text.split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            masked.append(" " * len(line))
        elif in_fence:
            masked.append(" " * len(line))
        else:
            masked.append(_INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), line))
    return "\n".join(masked)


def _expand_dash_chunk(chunk: str) -> List[str]:
    """Return the section ids of one chunk that holds a range dash.

    The chunk splits on EVERY dash; parts blank before normalising are dropped, so a bare
    ``§`` survives as ``""``. Only exactly two parts form a candidate range, and only when both
    endpoints are whole section ids. The range varies the LAST component; an end without a head
    inherits the start's whole head. A malformed candidate (a different end head, a non-integer
    tail, or end < start) and any other split yield the normalised parts verbatim.
    """
    parts = [_normalize_section_id(p) for p in _RANGE_DASH_RE.split(chunk) if p.strip()]
    if len(parts) != 2:
        return parts
    start, end = parts
    if not (_SECTION_ID_RE.fullmatch(start) and _SECTION_ID_RE.fullmatch(end)):
        return parts
    start_parts = start.split(".")
    end_parts = end.split(".")
    start_head = ".".join(start_parts[:-1])
    if len(end_parts) > 1 and ".".join(end_parts[:-1]) != start_head:
        return parts
    try:
        start_tail = int(start_parts[-1])
        end_tail = int(end_parts[-1])
    except ValueError:
        return parts
    if end_tail < start_tail:
        return parts
    return [
        f"{start_head}.{tail}" if start_head else f"{tail}"
        for tail in range(start_tail, end_tail + 1)
    ]


def _tokenize_sections(payload: str) -> List[str]:
    """Tokenize a ``**Global sections:**`` header or coverage-map payload into section ids.

    Chunks split on ``[+,]``; a chunk with a range dash goes through ``_expand_dash_chunk``,
    any other contributes its ``_SECTION_TOKEN_RE`` matches, normalised. Ids keep declaration
    order, de-duplicated on first appearance, never sorted. Shared with the gate-sections sweep.
    """
    tokens: List[str] = []
    for raw_chunk in _SECTION_SEPARATOR_RE.split(payload):
        chunk = raw_chunk.strip()
        if not chunk:
            continue
        if _RANGE_DASH_RE.search(chunk):
            ids = _expand_dash_chunk(chunk)
        else:
            ids = [_normalize_section_id(t) for t in _SECTION_TOKEN_RE.findall(chunk)]
        for section_id in ids:
            if section_id not in tokens:
                tokens.append(section_id)
    return tokens


def _load_lse_persona() -> str:
    """Return the LSE persona text; raise ``RuntimeError`` naming the path when it is absent."""
    persona_path = resolve_blueprints_dir() / "personas" / _LSE_PERSONA_FILENAME
    if not persona_path.is_file():
        raise RuntimeError(
            f"LSE persona file not found: {persona_path} — the persona is a protected runtime "
            "asset, so its absence is a broken install."
        )
    return persona_path.read_text(encoding="utf-8")


def _extract_golden_path(directive_text: str) -> str | None:
    """Return the ``### Golden Path`` body inside ``## Distilled Wisdom``, or ``None``.

    The Wisdom section ends at the next ``\\n## ``; the Golden Path body ends at the next
    heading of rank 1-3. A missing or whitespace-only body yields ``None``.
    """
    wisdom = re.search(r"## Distilled Wisdom[^\n]*\n", directive_text)
    if wisdom is None:
        return None
    section = directive_text[wisdom.end() - 1:]
    section_end = section.find("\n## ")
    if section_end != -1:
        section = section[:section_end]

    golden = re.search(r"### Golden Path[^\n]*\n", section)
    if golden is None:
        return None
    body = section[golden.end() - 1:]
    body_end = re.search(r"\n#{1,3} ", body)
    if body_end is not None:
        body = body[:body_end.start()]
    return body.strip() or None


def _parse_plan(plan_text: str) -> List[Tuple[int, str, str]]:
    """Parse top-level numbered plan lines into ``(ordinal, title, scope)`` tuples.

    Indented lines are skipped. One leading ``- `` / ``* `` marker is allowed ahead of the
    ordinal. Bold markers are stripped before the text is split at its FIRST title-scope
    separator (em dash, en dash, or a colon followed by whitespace); a line without one keeps
    an empty scope.
    """
    entries: List[Tuple[int, str, str]] = []
    for line in plan_text.splitlines():
        if not line or line[0] in (" ", "\t"):
            continue
        stripped = re.sub(r"^[-*]\s+", "", line.rstrip())
        match = _PLAN_ORDINAL_RE.match(stripped)
        if match is None:
            continue
        rest = _BOLD_RE.sub(r'\1', match.group(2))
        parts = _TITLE_SCOPE_SEPARATOR_RE.split(rest, maxsplit=1)
        title = parts[0].strip()
        scope = parts[1].strip() if len(parts) > 1 else ""
        entries.append((int(match.group(1)), title, scope))
    return entries


# --------------------------------------------------------------------------- warning sweeps


def _synthesized_part(text: str) -> str:
    """Return the part of a milestone file above its carried section (all of it when absent)."""
    return text.split(f"\n{_CARRY_HEADING}\n", 1)[0]


def _read_whole_for_sweep(path: Path) -> str | None:
    """Return ``path``'s whole text, or ``None`` after a warning when it cannot be read."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        logger.warning("Could not read %s for the warning sweep: %s", path, exc)
        return None


def _read_for_sweep(path: Path) -> str | None:
    """Return the synthesized part of ``path``'s text, or ``None`` when it cannot be read."""
    text = _read_whole_for_sweep(path)
    if text is None:
        return None
    return _synthesized_part(text)


def _strip_casualties(text: str) -> List[str]:
    """Return every regex literal in ``text`` that the produces-tag strip would alter."""
    if _PRODUCES_MARKER not in text:
        return []
    stripped = _strip_produces_tags(text)
    return [m.group(0) for m in _REGEX_LITERAL_RE.finditer(text) if m.group(0) not in stripped]


def _span_casualties(text: str) -> List[str]:
    """Return each marker line, stripped and once, holding a code span the strip would alter.

    A span is altered when it is not itself a whole tag but its content holds one; a
    single-backtick span that is exactly a tag is a declaration, never a casualty.
    """
    if _PRODUCES_MARKER not in text:
        return []
    casualties: List[str] = []
    for line in text.split("\n"):
        if _PRODUCES_MARKER not in line:
            continue
        for match in _CODE_SPAN_RE.finditer(line):
            if _PRODUCES_TAG_RE.fullmatch(match.group(0)):
                continue
            if _PRODUCES_TAG_RE.search(match.group(2)):
                name = line.strip()
                if name not in casualties:
                    casualties.append(name)
                break
    return casualties


def _scan_absence_prescriptions(text: str) -> List[str]:
    """Return every unguarded R1 line, then the first R2 line when the guard matches nowhere."""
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
    """Return every line pinning a body to ``NotImplementedError`` outside the no-placeholder scan."""
    return [
        line for line in text.split("\n")
        if _PLACEHOLDER_PIN_RE.search(line) and not _PLACEHOLDER_SCAN_GUARD_RE.search(line)
    ]


def _scan_scoped_absences(text: str) -> List[str]:
    """Return every scoped-absence verification line not already tested behaviourally."""
    return [
        line for line in text.split("\n")
        if _SCOPED_ABSENCE_RE.search(line) and not _BEHAVIOURAL_GUARD_RE.search(line)
    ]


def _golden_must_carry_tests(golden_text: str) -> Dict[int, List[str]]:
    """Map each golden bullet ordinal to the test names it cites, each name to its LAST bullet.

    A bullet opens on an unindented ``_GOLDEN_BULLET_RE`` line and reads every following line,
    indented or not, until the next opening or a raw line starting ``#`` or ``**[``.
    """
    owner: Dict[str, int] = {}
    current: int | None = None
    for line in golden_text.split("\n"):
        if line.startswith("#") or line.startswith("**["):
            current = None
            continue
        bullet = _GOLDEN_BULLET_RE.match(line)
        if bullet is not None:
            current = int(bullet.group(1))
        if current is None:
            continue
        for name in _GOLDEN_TEST_NAME_RE.findall(line):
            owner.pop(name, None)
            owner[name] = current
    carries: Dict[int, List[str]] = {}
    for name, ordinal in owner.items():
        carries.setdefault(ordinal, []).append(name)
    return carries


def _carries_test_name(text: str, name: str) -> bool:
    """Return whether ``text`` mentions ``name`` whole-word other than after "do NOT write"."""
    for match in re.finditer(rf"\b{re.escape(name)}\b", text):
        window = text[max(0, match.start() - _CARRY_WINDOW):match.start()]
        if not _NOT_A_CARRY_RE.search(window):
            return True
    return False


def _golden_bullets(golden_text: str) -> Dict[int, str]:
    """Map each golden bullet ordinal to its full text, blank edge lines dropped.

    Bullet boundaries are ``_golden_must_carry_tests``'s: an unindented ``_GOLDEN_BULLET_RE``
    line opens one, and the next opening or a raw line starting ``#`` or ``**[`` closes it.
    """
    bullets: Dict[int, List[str]] = {}
    current: List[str] | None = None
    for line in golden_text.split("\n"):
        if line.startswith("#") or line.startswith("**["):
            current = None
            continue
        bullet = _GOLDEN_BULLET_RE.match(line)
        if bullet is not None:
            current = []
            bullets[int(bullet.group(1))] = current
        if current is not None:
            current.append(line)
    result: Dict[int, str] = {}
    for ordinal, lines in bullets.items():
        while lines and not lines[-1].strip():
            lines.pop()
        while lines and not lines[0].strip():
            lines.pop(0)
        result[ordinal] = "\n".join(lines)
    return result


def _contract_section(contract_text: str, section: str) -> str | None:
    """Return the body of contract ``section`` below its heading line, or ``None``.

    Headings are found on ``_mask_code(contract_text)``. The body ends at the start of the next
    NUMBERED heading of the same or a higher level; an unnumbered heading stays inside.
    """
    matches = list(_CONTRACT_HEADING_RE.finditer(_mask_code(contract_text)))
    for position, heading in enumerate(matches):
        if heading.group(2) != section:
            continue
        line_end = contract_text.find("\n", heading.end())
        start = len(contract_text) if line_end == -1 else line_end + 1
        end = len(contract_text)
        level = len(heading.group(1))
        for later in matches[position + 1:]:
            if len(later.group(1)) <= level:
                end = later.start()
                break
        return contract_text[start:end]
    return None


def _contract_group(section_text: str, label: str) -> List[str]:
    """Return the lines of the one group in ``section_text`` whose bold lead starts with ``label``.

    A group runs from its lead line to the next group lead or heading line. A label matches at
    the start of the bold lead, followed by neither a word character nor ``-``.
    """
    lines = section_text.split("\n")
    label_re = re.compile(rf"{re.escape(label)}(?![\w-])")
    starts: List[int] = []
    for index, line in enumerate(lines):
        lead = _GROUP_LEAD_RE.match(line)
        if lead is not None and label_re.match(lead.group(1)):
            starts.append(index)
    if len(starts) != 1:
        raise ValueError(f"{len(starts)} groups led by [{label}], not one")
    start = starts[0]
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if _GROUP_LEAD_RE.match(lines[index]) or lines[index].startswith("#"):
            end = index
            break
    return lines[start:end]


def _parse_carry_items(spec: str) -> Tuple[List[int], bool]:
    """Parse a carry item list into ``(numbers, parenthesized)``.

    Parts are comma-separated item numbers or dash ranges, all ``(n)`` or all bare ``n``.
    Numbers keep the order written, each once.
    """
    numbers: List[int] = []
    styles: set[bool] = set()
    for raw_part in spec.split(","):
        part = raw_part.strip()
        pieces = [piece.strip() for piece in _RANGE_DASH_RE.split(part)]
        if len(pieces) > 2:
            raise ValueError(f"{part!r} is not an item number or range")
        values: List[int] = []
        for piece in pieces:
            item = _CARRY_ITEM_RE.match(piece)
            if item is None:
                raise ValueError(f"{part!r} is not an item number or range")
            styles.add(item.group(1) is not None)
            values.append(int(item.group(2)))
        if len(values) == 2:
            if values[1] < values[0]:
                raise ValueError(f"{part!r} runs backwards")
            values = list(range(values[0], values[1] + 1))
        for value in values:
            if value not in numbers:
                numbers.append(value)
    if len(styles) > 1:
        raise ValueError("it mixes (n) and n items")
    return numbers, styles == {True}


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _carry_items(
    block: List[str] | str, parenthesized: bool
) -> Tuple[List[str], Dict[int, str], set[int]]:
    """Return ``(lead_lines, items, lazy)`` for the items of one marker style in ``block``.

    Items are the markers of the chosen style at the indent of the first such marker; the lead
    is every line before it. An item runs over the blank lines and the lines indented deeper
    than its marker, and is those lines joined by ``\\n``, trailing whitespace stripped; the
    first item with a number wins. An item is lazy when the line that ends it follows a
    non-blank item line and does not match ``_LIST_BREAK_RE``.
    """
    lines = block.split("\n") if isinstance(block, str) else list(block)

    def marker_of(line: str) -> Tuple[int, int] | None:
        match = _ITEM_MARKER_RE.match(line)
        if match is None:
            return None
        number = match.group(3) if parenthesized else match.group(2)
        if number is None:
            return None
        return len(match.group(1)), int(number)

    first = next((i for i, line in enumerate(lines) if marker_of(line) is not None), None)
    if first is None:
        return lines, {}, set()
    depth = marker_of(lines[first])[0]  # type: ignore[index]
    lead = lines[:first]
    items: Dict[int, str] = {}
    lazy: set[int] = set()
    index = first
    while index < len(lines):
        marker = marker_of(lines[index])
        if marker is None or marker[0] != depth:
            index += 1
            continue
        number = marker[1]
        end = index + 1
        while end < len(lines) and (
            not lines[end].strip() or _indent_of(lines[end]) > depth
        ):
            end += 1
        if number not in items:
            items[number] = "\n".join(lines[index:end]).rstrip()
            if (
                end < len(lines)
                and lines[end - 1].strip()
                and not _LIST_BREAK_RE.match(lines[end])
            ):
                lazy.add(number)
        index = end
    return lead, items, lazy


def _resolve_carry_ref(ref: str, contract_text: str) -> Tuple[str, List[Tuple[int, int, bool]]]:
    """Resolve one carry reference to ``(text, [(number, line count, lazy), ...])``.

    The text joins the ``*From the contract: <ref>*`` line, a group's lead (a section's intro
    is never copied) and the requested items, each once in the order written and joined by a
    single ``\\n``, by a blank line.
    """
    ref_match = _CARRY_REF_RE.match(ref)
    if ref_match is None:
        raise ValueError("it is not of the form §<section> [<group>] <items>")
    section, group, spec = ref_match.groups()
    body = _contract_section(contract_text, section)
    if body is None:
        raise ValueError(f"the contract has no §{section}")
    block: List[str] | str = _contract_group(body, group) if group else body
    numbers, parenthesized = _parse_carry_items(spec)
    lead_lines, items, lazy = _carry_items(block, parenthesized)
    missing = [number for number in numbers if number not in items]
    if missing:
        raise ValueError(f"no item {', '.join(str(number) for number in missing)} there")
    parts = [f"{_CARRIED_FROM_PREFIX}{ref}*"]
    if group:
        lead = "\n".join(lead_lines).strip("\n").rstrip()
        if lead:
            parts.append(lead)
    parts.append("\n".join(items[number] for number in numbers))
    counts = [(number, items[number].count("\n") + 1, number in lazy) for number in numbers]
    return "\n\n".join(parts), counts


def _carry_resolutions(
    golden_text: str, contract_text: str
) -> Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]]:
    """Map every golden bullet ordinal to its resolved ``(ref, text, items)`` list.

    A bullet routing nothing maps to ``[]``. An unresolvable reference raises ``RuntimeError``.
    """
    resolutions: Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]] = {}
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
                        f"Golden bullet {ordinal} carries an unresolvable reference {ref!r}: "
                        f"{exc}."
                    ) from exc
                resolved.append((ref, text, items))
        resolutions[ordinal] = resolved
    return resolutions


def _carry_appendices(golden_text: str, contract_text: str) -> Dict[int, str]:
    """Map each golden bullet ordinal to its appendix: the bullet, then each resolved block.

    Parts are joined by a blank line; produces tags and amendment history labels are stripped.
    """
    resolutions = _carry_resolutions(golden_text, contract_text)
    appendices: Dict[int, str] = {}
    for ordinal, bullet in _golden_bullets(golden_text).items():
        parts = [bullet] + [text for _ref, text, _items in resolutions.get(ordinal, [])]
        appendix = _strip_produces_tags("\n\n".join(parts))
        appendices[ordinal] = _HISTORY_LABEL_RE.sub("", appendix)
    return appendices


def _citation_group(label: str) -> str:
    """Normalize a cited group label: backticks dropped, whitespace collapsed, case folded."""
    return " ".join(label.replace("`", "").split()).casefold()


def _false_carried_citations(text: str) -> List[Tuple[int, str]]:
    """Return ``(line number, line)`` for each synthesized line citing carried text it lacks.

    ``[]`` when ``text`` has no carried section. The carried text holds every citation in it
    outside a ``(Covers Contract ...)`` header, its ``_CARRIED_FROM_PREFIX`` blocks included;
    a group-less citation holds all of its section's groups. Claims and citations are read
    outside code spans.
    """
    separator = f"\n{_CARRY_HEADING}\n"
    if separator not in text:
        return []
    synthesized, carried = text.split(separator, 1)
    carried_body = _COVERS_HEADER_RE.sub("", carried)
    held: set[Tuple[str, str | None]] = set()
    for cite in _CITED_SECTION_RE.finditer(carried_body):
        group = cite.group(2)
        held.add((cite.group(1), _citation_group(group) if group else None))
    held_sections = {section for section, _group in held}

    def group_held(section: str, group: str) -> bool:
        return (section, None) in held or (section, _citation_group(group)) in held

    flagged: List[Tuple[int, str]] = []
    masked_lines = _mask_code(synthesized).split("\n")
    for number, (line, masked) in enumerate(zip(synthesized.split("\n"), masked_lines), 1):
        claims = _CARRY_CLAIM_RE.search(masked) is not None
        cites = [c for c in _CITED_SECTION_RE.finditer(line) if masked[c.start()] == "§"]
        flag = False
        for cite in cites:
            section, group = cite.group(1), cite.group(2)
            if group and not group_held(section, group):
                flag = True
            elif claims and section not in held_sections:
                flag = True
        if not flag and claims and not cites and _CARRY_PRESCRIBED_RE.search(masked):
            for span in _INLINE_CODE_RE.finditer(line):
                value = span.group(2)
                if len(value) >= _MIN_CITED_SPAN and value not in carried:
                    flag = True
                    break
        if flag:
            flagged.append((number, line))
    return flagged


def _strip_local_label(content: str) -> str:
    """Strip a directive-local ``M<n>`` label from the title of the first milestone heading.

    Only the title (the rest of the line after the first ``_GENERATED_HEADING_RE`` match) is
    rewritten: a leading label becomes one space, a trailing ``(M<n>)`` is removed, each once.
    When the title left is blank, ``content`` is returned unchanged.
    """
    heading = _GENERATED_HEADING_RE.search(content)
    if heading is None:
        return content
    line_end = content.find("\n", heading.end())
    if line_end == -1:
        line_end = len(content)
    title = content[heading.end():line_end]
    title = _LOCAL_LABEL_LEAD_RE.sub(" ", title, count=1)
    title = _LOCAL_LABEL_TAIL_RE.sub("", title, count=1)
    if not title.strip():
        return content
    return content[:heading.end()] + title + content[line_end:]


def _slice_sections(excerpt: str) -> str:
    """Return the section ids an excerpt's headings carry, once each in order, or ``"—"``."""
    sections: List[str] = []
    for match in _MANIFEST_HEADING_RE.finditer(_mask_code(excerpt)):
        if match.group(1) not in sections:
            sections.append(match.group(1))
    return ", ".join(sections) if sections else "—"


class LSEAgent:
    """The Lead Systems Engineer: plans milestones from a directive with a Gemini client."""

    def __init__(self, llm_config: Dict[str, Any] | None = None) -> None:
        # ``llm_config`` is reserved for forward compatibility and is not used.
        self._persona = _load_lse_persona()
        self._model = get_default_gemini_model()
        self._llm = llm_factory.create_llm_client(
            provider=_PROVIDER,
            model=self._model,
            max_output_tokens=_MAX_OUTPUT_TOKENS,
        )

    def _directive_path(self, state: GraphState) -> Path:
        """Return the directive path the state's metadata carries."""
        return Path(state["metadata"]["directive_path"])

    def _sidecar(self, directive_path: Path, suffix: str) -> Path:
        """Return the sibling of ``directive_path`` named ``<stem><suffix>``."""
        return directive_path.parent / (directive_path.stem + suffix)

    async def _generate_plan(self, state: GraphState) -> str:
        """Ask the LLM for a brief numbered milestone plan and return its text unchanged."""
        human_content = (
            f"# Directive Content\n\n{state['directive']}\n\n"
            f"# Supplementary Context\n\n{_PLANNING_FORMAT_OVERRIDE}\n\n"
            "# Output Instructions\n\n"
            "List each milestone as: N. **MN - Title**: Brief description of scope."
        )
        logger.info("Generating milestone plan in planning mode.")
        result = await self._llm.generate(self._persona, human_content)
        return result.text

    async def _derive_stage65_sidecars(self, state: dict) -> Tuple[str, str, str]:
        """Resolve ``(contract_text, golden_text, plan_text)`` across routing tiers 3, 4 and 5.

        ``state["directive"]`` is markdown content and is never treated as a path; the
        directive path comes only from ``state["metadata"]["directive_path"]``, and an absent
        or empty one raises ``ValueError`` before any sidecar is read. An SD-class directive
        (stem matching ``^SD_\\d+``) without a ``.golden.md`` sidecar raises ``RuntimeError``.
        The first matching tier wins: golden sidecar (3), embedded Golden Path (4), then an
        agile LLM plan (5).
        """
        directive_text: str = state["directive"]
        directive_path = Path(state.get("metadata", {}).get("directive_path", ""))
        golden_path_file = directive_path.with_suffix(".golden.md")
        contract_path = directive_path.with_suffix(".contract.md")

        contract_text = ""
        if contract_path.exists():
            contract_text = contract_path.read_text(encoding="utf-8")
            logger.info("Stage 6.5: loaded contract sidecar %s.", contract_path)

        golden_exists = golden_path_file.exists()
        if _SD_CLASS_RE.match(directive_path.stem) and not golden_exists:
            raise RuntimeError(
                f"SD-class directive {directive_path.name} has no golden path sidecar: "
                f"{directive_path.stem}.golden.md is missing. An SD-class directive must ship "
                "its .golden.md with the Framework Architect close packet; there is no agile "
                "fallback for it."
            )

        if golden_exists:
            golden_text = golden_path_file.read_text(encoding="utf-8")
            logger.info("Stage 6.5 Tier 3: routing on golden path sidecar %s.", golden_path_file)
            return contract_text, golden_text, golden_text

        embedded = _extract_golden_path(directive_text)
        if embedded:
            logger.info(
                "Stage 6.5 Tier 4: routing on the embedded Golden Path in %s.",
                directive_path.name,
            )
            return contract_text, "", embedded

        logger.info(
            "Stage 6.5 Tier 5: no golden path for %s; generating a plan.", directive_path.name
        )
        plan_text = await self._generate_plan(state)
        return contract_text, "", plan_text

    def _compute_scope_map(
        self, plan_entries: Any, contract_text: str, golden_text: str
    ) -> Dict[int, List[str]]:
        """Return the Stage-6.5 scope map: golden bullet ordinal -> in-scope section ids.

        Stage 6.5 fires iff ``contract_text.strip()`` is non-empty AND a coverage map occurs
        anywhere in ``golden_text``. A contract without maps warns and returns ``{}``; maps
        without a ``**Global sections:**`` header raise ``RuntimeError``. Maps are read per raw
        line and attributed to the last unindented golden bullet above them; each mapped
        ordinal gets the globals first, then its own sections, de-duplicated, never sorted.
        """
        if not contract_text.strip():
            return {}
        if _COVERAGE_MAP_RE.search(golden_text) is None:
            logger.warning(_NO_COVERAGE_MAP_WARNING)
            return {}

        header = _GLOBAL_SECTIONS_RE.search(golden_text)
        if header is None:
            raise RuntimeError(
                "Stage 6.5: the golden path carries '(Covers Contract ...)' coverage maps but "
                "no '**Global sections:**' header; scoping cannot proceed without the globals."
            )
        global_sections = _tokenize_sections(header.group(1))

        covered: Dict[int, List[str]] = {}
        current_ordinal: int | None = None
        for line in golden_text.splitlines():
            if line and line[0] not in (" ", "\t"):
                bullet = _GOLDEN_BULLET_RE.match(line)
                if bullet is not None:
                    current_ordinal = int(bullet.group(1))
            for coverage in _COVERAGE_MAP_RE.finditer(line):
                if current_ordinal is None:
                    continue
                sections = covered.setdefault(current_ordinal, [])
                for section_id in _tokenize_sections(coverage.group(1)):
                    if section_id not in sections:
                        sections.append(section_id)

        scope_map: Dict[int, List[str]] = {}
        for ordinal, sections in covered.items():
            scope = list(global_sections)
            for section_id in sections:
                if section_id not in scope:
                    scope.append(section_id)
            scope_map[ordinal] = scope

        plan_ordinals: List[int] = []
        for entry in plan_entries or []:
            if isinstance(entry, (str, bytes)):
                continue
            try:
                plan_ordinals.append(int(entry[0]))
            except (TypeError, ValueError, IndexError, KeyError):
                continue
        uncovered = [ordinal for ordinal in plan_ordinals if ordinal not in scope_map]
        if uncovered:
            logger.debug(
                "Stage 6.5: plan entries %s carry no coverage map and are generated from plan "
                "context alone.",
                uncovered,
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
        """Return ordinal -> scoped contract excerpt for every entry of ``scope_map``.

        Headings are found on ``_mask_code(contract_text)``, so a ``#`` inside code is never a
        heading. A listed section runs from its heading to the next numbered heading of the
        same or a shallower level; each unlisted ancestor present in the contract contributes
        its intro (heading up to the next numbered heading of any level). Spans are merged in
        contract order, stripped of edge newlines and joined by a blank line. Any token that
        resolves to no heading raises ``RuntimeError`` before anything is extracted.
        """
        masked = _mask_code(contract_text)
        matches = list(_CONTRACT_HEADING_RE.finditer(masked))
        index: Dict[str, List[re.Match[str]]] = {}
        for match in matches:
            index.setdefault(match.group(2), []).append(match)
        position_of = {match.start(): position for position, match in enumerate(matches)}

        normalized: Dict[int, List[str]] = {}
        for ordinal, tokens in scope_map.items():
            section_ids: List[str] = []
            for token in tokens:
                section_id = _normalize_section_id(token)
                if not section_id or section_id not in index:
                    raise RuntimeError(
                        f"Stage 6.5: scope-map token {token!r} for milestone {ordinal} "
                        "resolves to no contract heading; refusing to slice a partial excerpt."
                    )
                section_ids.append(section_id)
            normalized[ordinal] = section_ids

        text_end = len(contract_text)

        def section_end(heading: re.Match[str]) -> int:
            level = len(heading.group(1))
            for later in matches[position_of[heading.start()] + 1:]:
                if len(later.group(1)) <= level:
                    return later.start()
            return text_end

        def intro_end(heading: re.Match[str]) -> int:
            following = position_of[heading.start()] + 1
            if following < len(matches):
                return matches[following].start()
            return text_end

        excerpts: Dict[int, str] = {}
        for ordinal, section_ids in normalized.items():
            listed = set(section_ids)
            spans: List[Tuple[int, int]] = []
            for section_id in section_ids:
                for heading in index[section_id]:
                    spans.append((heading.start(), section_end(heading)))
                parts = section_id.split(".")
                for depth in range(1, len(parts)):
                    ancestor = ".".join(parts[:depth])
                    if ancestor in listed:
                        continue
                    for heading in index.get(ancestor, []):
                        spans.append((heading.start(), intro_end(heading)))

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

    def _render_milestone_prompt(
        self,
        milestone_num: int,
        title: str,
        description: str,
        plan_text: str,
        contract_excerpt: str = "",
    ) -> Tuple[str, str]:
        """Return ``(system, human_content)`` for one milestone's synthesis call.

        Pure: no LLM call, no file read or write. ``system`` is the persona loaded once in
        ``__init__``. Both ``plan_text`` and ``contract_excerpt`` lose their produces tags; the
        Contract block and the precedence rule appear only when the excerpt is non-empty, and
        the prompt contract closes the message.
        """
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

    def _finalize_plan(
        self,
        plan_entries: List[Any],
        plan_text: str,
        project_context: str | Path,
        directive_path: str | Path,
    ) -> int:
        """Finalize the parsed plan and return the bare ``starting_number``.

        Raises ``RuntimeError`` before touching disk when ``plan_entries`` is empty. Otherwise
        scans ``<project_context>/.ai/milestones/`` for names matching ``_MILESTONE_FILE_RE``
        (name only, so directories and dangling symlinks count), sets ``starting_number`` to
        ``max(existing_nums) + 1`` (``1`` when none exist), renumbers ``plan_entries`` in place
        as tuples ``(starting_number + index, *rest)``, and writes the original, un-renumbered
        ``plan_text`` to ``MILESTONE_PLAN_{Path(directive_path).stem}.md`` in that directory.
        """
        if not plan_entries:
            raise RuntimeError(
                "Milestone plan parsing produced zero entries. Plan text may not match "
                f"expected format. Raw plan text: {plan_text[:500]}"
            )

        milestones_dir = Path(project_context) / ".ai" / "milestones"
        milestones_dir.mkdir(parents=True, exist_ok=True)

        existing_nums: List[int] = []
        for candidate in milestones_dir.glob("MILESTONE_*.md"):
            match = _MILESTONE_FILE_RE.match(candidate.name)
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

    def _raise_if_milestone_incomplete(self, milestone_num: int, content: str) -> None:
        """Raise ``RuntimeError`` naming every structural problem in ``content``.

        Four checks, in order: an exact-case ``Acceptance Criteria`` substring, an exact-case
        ``Verification`` substring, a last non-empty line ending in a ``_COMPLETE_LINE_ENDINGS``
        character (``""`` for empty content, which fails), and a body of more than one
        non-empty line.
        """
        problems: List[str] = []
        if "Acceptance Criteria" not in content:
            problems.append("no 'Acceptance Criteria' section")
        if "Verification" not in content:
            problems.append("no 'Verification' section")
        lines = [line.rstrip() for line in content.splitlines() if line.strip()]
        last_line = lines[-1] if lines else ""
        if not last_line.endswith(_COMPLETE_LINE_ENDINGS):
            problems.append(f"last line ends mid-line: {last_line[-60:]!r}")
        if len(lines) == 1:
            problems.append("entire body is a single line (a container repr?)")
        if problems:
            raise RuntimeError(
                f"Milestone {milestone_num} generation is structurally incomplete "
                f"({'; '.join(problems)}). Remedy: {_MILESTONE_TRUNCATION_REMEDY}."
            )

    def _raise_if_output_budget_exhausted(self, milestone_num: int, result: Any) -> None:
        """Raise ``_NoRetryError`` when ``result`` stopped on the output-token ceiling.

        A no-op unless ``result.finish_reason`` upper-cased is ``MAX_TOKENS`` or ``LENGTH``.
        """
        if result.finish_reason is None:
            return
        finish_reason = result.finish_reason.upper()
        if finish_reason not in ("MAX_TOKENS", "LENGTH"):
            return
        out = result.output_tokens
        reasoning = result.reasoning_tokens
        raise _NoRetryError(
            f"Milestone {milestone_num} generation exhausted the output budget "
            f"(finish_reason={finish_reason}): {out} output tokens = {reasoning} reasoning + "
            f"{out - reasoning} content, against max_output_tokens={_MAX_OUTPUT_TOKENS}"
        )

    async def _generate_with_retry(self, prompt: Tuple[str, str], milestone_num: int) -> str:
        """Generate one milestone's content from ``prompt`` and return it validated.

        Each of up to ``_MILESTONE_GEN_ATTEMPTS`` attempts runs ``generate`` →
        ``strip_markdown_fences`` → ``_raise_if_output_budget_exhausted`` →
        ``_raise_if_milestone_incomplete``. ``_NoRetryError`` propagates at once;
        ``RuntimeError``, ``ValueError`` and transport errors are logged and retried; any
        other exception propagates. After the last failed attempt a ``RuntimeError`` names
        the last error.
        """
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
                if attempt < _MILESTONE_GEN_ATTEMPTS:
                    continue
        raise RuntimeError(
            f"Milestone {milestone_num} generation failed on all {_MILESTONE_GEN_ATTEMPTS} "
            f"attempts. Last error: {last_error}"
        )

    def _run_milestone_paths(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> List[Path]:
        """Return the run's window of milestone paths, unresolved (contract §4.3.4.6)."""
        return [
            Path(project_context) / ".ai" / "milestones" / f"MILESTONE_{starting_number + i}.md"
            for i in range(len(plan_entries))
        ]

    def _warn_strip_casualties(self, plan_text: str, contract_text: str) -> None:
        """Warn once per distinct regex literal and code-span line the produces strip alters."""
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
                    "The @produces strip alters a code span before the planner sees it (keep "
                    "the tag outside the span, or split the marker into two adjacent "
                    "literals): %s",
                    line,
                )

    def _warn_absence_prescriptions(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> None:
        """Warn per placeholder pin, un-annotated absence and scoped absence in the window."""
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
                    "Milestone %d prescribes an absence without the inspection-only marker (a "
                    "test may assert a later method is absent): %s",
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
        """Warn per golden must-carry test name a milestone dropped; return them by position.

        ``must_carries`` is keyed by plan position. A missing or unreadable file is skipped,
        never recorded as dropped; no file is edited or removed.
        """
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
        """Append each position's carried text under ``_CARRY_HEADING``; return the count.

        ``carried`` is keyed by plan position. On any exception every window file is unlinked
        and the exception re-raised.
        """
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        count = 0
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
                count += 1
        except BaseException:
            for path in paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("Could not remove %s after a failed append: %s", path, exc)
            raise
        if count > 0:
            logger.info(
                "Appended the directive's own text to %d milestone file(s) under '%s'.",
                count,
                _CARRY_HEADING,
            )
        return count

    def _warn_false_carried_citations(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> Dict[int, List[int]]:
        """Warn per line citing carried text the file does not hold; return line numbers."""
        flagged: Dict[int, List[int]] = {}
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for i, path in enumerate(paths):
            if not path.exists():
                continue
            text = _read_whole_for_sweep(path)
            if text is None:
                continue
            for line_num, line_str in _false_carried_citations(text):
                logger.warning(
                    "Milestone %d cites the carried section for text it does not hold (the "
                    "coding agent never sees it): line %d: %s",
                    starting_number + i,
                    line_num,
                    line_str,
                )
                flagged.setdefault(i, []).append(line_num)
        return flagged

    # ----------------------------------------------------------------- orchestration (§4.3.4.5)

    def _warn_uncovered_sections(
        self, scope_map: Dict[int, List[str]], contract_text: str, golden_text: str
    ) -> None:
        """Warn the contract sections no slice covers; skipped when nothing was sliced.

        A heading is covered when a scoped id equals it, is its ancestor or is its descendant
        (dotted-id prefix). A heading that is a ``**Gate sections:**`` id or lies below one is
        never reported.
        """
        if not scope_map:
            return
        covered = {_normalize_section_id(t) for tokens in scope_map.values() for t in tokens}
        gate_line = _GATE_SECTIONS_RE.search(golden_text)
        gates = (
            {_normalize_section_id(t) for t in _tokenize_sections(gate_line.group(1))}
            if gate_line is not None
            else set()
        )
        dark_sections: set[str] = set()
        for heading in _CONTRACT_HEADING_RE.finditer(_mask_code(contract_text)):
            section = heading.group(2)
            if any(s == section or section.startswith(s + ".") or s.startswith(section + ".")
                   for s in covered):
                continue
            if any(section == g or section.startswith(g + ".") for g in gates):
                continue
            dark_sections.add(section)
        if dark_sections:
            logger.warning(
                "contract sections in no milestone slice: %s — prescription the LSE will never see",
                sorted(dark_sections),
            )

    async def _generate_milestone(
        self,
        milestone_num: int,
        title: str,
        description: str,
        plan_text: str,
        contract_excerpt: str = "",
    ) -> Tuple[int, str]:
        """Render one milestone's prompt, generate it with the primitive, and pair the number."""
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
        """Archive the synthesis inputs to ``.ai/synthesis/``: persona, prompts and ``INDEX.md``.

        ``INDEX.md`` accumulates across runs: rows merge by milestone number (a new row
        replaces an old one) and are sorted numerically.
        """
        archive_dir = Path(project_context) / ".ai" / "synthesis"
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "SYSTEM.md").write_text(self._persona, encoding="utf-8")

        index_path = archive_dir / "INDEX.md"
        rows: Dict[int, str] = {}
        if index_path.exists():
            for line in index_path.read_text(encoding="utf-8").split("\n"):
                row = _INDEX_ROW_RE.match(line)
                if row is not None:
                    rows[int(row.group(1))] = line

        for i, (_orig_num, title, desc) in enumerate(plan_entries):
            number = starting_number + i
            excerpt = excerpts.get(i, "")
            _, human_content = self._render_milestone_prompt(
                number, title, desc, plan_text, contract_excerpt=excerpt
            )
            (archive_dir / f"MILESTONE_{number}.prompt.md").write_text(
                human_content, encoding="utf-8"
            )
            rows[number] = (
                f"| {number} | {title} | {self._model} | {len(human_content):,} | "
                f"{len(excerpt):,} | {_slice_sections(excerpt)} |"
            )

        body = "\n".join(rows[number] for number in sorted(rows))
        index_path.write_text(f"{_INDEX_HEADER}\n{body}\n", encoding="utf-8")
        logger.info(
            "LSE synthesis inputs archived: %d prompts → %s", len(plan_entries), str(archive_dir)
        )

    def _write_milestone(self, num: int, content: str, project_context: str) -> Path:
        """Stamp the first ``### Milestone`` heading with ``num`` and write the file."""
        new_content, count = _GENERATED_HEADING_RE.subn(
            f"### Milestone {num}:", content, count=1
        )
        if count == 0:
            logger.warning("No '### Milestone' heading found to normalize in milestone %d", num)
        else:
            content = _strip_local_label(new_content)
        path = Path(project_context) / ".ai" / "milestones" / f"MILESTONE_{num}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    async def _run_phase2_generation(
        self,
        plan_entries: list,
        plan_text: str,
        excerpts: Dict[int, str],
        starting_number: int,
        project_context: str,
    ) -> List[Tuple[int, str]]:
        """Generate every milestone in parallel and write all of them, or none.

        Any failure — a failed generation, a malformed result, a write that raises, or any
        ``BaseException`` — unlinks the run's whole window and re-raises. ``.ai/synthesis/`` is
        never swept.
        """
        self._archive_lse_inputs(plan_entries, plan_text, excerpts, starting_number, project_context)
        tasks = []
        for i, (_num, title, desc) in enumerate(plan_entries):
            milestone_file_num = starting_number + i
            tasks.append(
                self._generate_milestone(
                    milestone_file_num, title, desc, plan_text,
                    contract_excerpt=excerpts.get(i, ""),
                )
            )
        results = await asyncio.gather(*tasks, return_exceptions=True)
        try:
            succeeded = 0
            missing_list: List[int] = []
            errors: List[str] = []
            for i, result in enumerate(results):
                if isinstance(result, tuple) and len(result) == 2:
                    succeeded += 1
                    continue
                missing_list.append(starting_number + i)
                if isinstance(result, BaseException):
                    errors.append(f"{type(result).__name__}: {result}")
                else:
                    errors.append(f"invalid result shape: {result!r}")
            if len(missing_list) > 0:
                raise RuntimeError(
                    f"Incomplete milestone generation: {succeeded}/{len(plan_entries)} "
                    f"succeeded. Missing milestones: {missing_list}. Errors: {errors}"
                )
            for number, content in results:
                self._write_milestone(number, content, project_context)
        except BaseException:
            for path in self._run_milestone_paths(plan_entries, starting_number, project_context):
                path.unlink(missing_ok=True)
            raise
        return results

    def _check_phase2_results(
        self,
        results: List[Tuple[int, str]],
        plan_entries: list,
        starting_number: int,
        project_context: str,
    ) -> None:
        """Re-glob the milestones directory; the window's realized set must equal the expected.

        On a mismatch every window file is unlinked and ``RuntimeError`` names the missing
        numbers.
        """
        expected_numbers = {starting_number + i for i in range(len(plan_entries))}
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        globbed_numbers = set()
        for candidate in milestones_dir.glob("MILESTONE_*.md"):
            match = _MILESTONE_FILE_RE.match(candidate.name)
            if match is not None:
                globbed_numbers.add(int(match.group(1)))
        realized_numbers = {n for n in globbed_numbers if n in expected_numbers}
        if realized_numbers != expected_numbers:
            for path in self._run_milestone_paths(plan_entries, starting_number, project_context):
                path.unlink(missing_ok=True)
            raise RuntimeError(
                f"Missing expected milestone files: {expected_numbers - realized_numbers}"
            )

    async def execute(self, state: dict) -> dict:
        """Plan and synthesize a directive's milestones; return the updated state.

        A thin orchestrator: every scoping, slicing, routing, finalizing and sweeping step is
        a sibling method or module function it calls in the pinned order.
        """
        for key in ("directive", "project_context"):
            if not state.get(key):
                raise ValueError(
                    f"LSEAgent.execute requires state['{key}'] to be present and non-empty."
                )
        directive_path = self._directive_path(state)
        project_context: str = state["project_context"]

        contract_text, golden_text, plan_text = await self._derive_stage65_sidecars(state)

        plan_entries = _parse_plan(plan_text)
        seen_ordinals: set[int] = set()
        for entry in plan_entries:
            if entry[0] in seen_ordinals:
                raise RuntimeError(
                    f"Duplicate milestone ordinal {entry[0]} in the parsed plan. Each golden "
                    "bullet must carry its own ordinal; a duplicate would hand two milestones "
                    "the same contract excerpt."
                )
            seen_ordinals.add(entry[0])

        scope_map = self._compute_scope_map(plan_entries, contract_text, golden_text)
        excerpts = self._slice_to_excerpts(scope_map, contract_text)

        # Step 6b: re-key from golden ordinal to plan position while both are in hand.
        excerpts = {index: excerpts.get(entry[0], "") for index, entry in enumerate(plan_entries)}
        carries = _golden_must_carry_tests(golden_text)
        must_carries = {i: carries.get(entry[0], []) for i, entry in enumerate(plan_entries)}

        # Step 6c: pre-generation run-level sweeps.
        self._warn_uncovered_sections(scope_map, contract_text, golden_text)
        self._warn_strip_casualties(plan_text, contract_text)

        # Step 6d: resolve the carried text before any write or LLM call.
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
