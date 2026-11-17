"""Lead Systems Engineer agent: LLM configuration, persona loading and plan methods."""

import asyncio
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

import httpx

import app.core.llm_factory as llm_factory
from app.core.config_loader import get_default_gemini_model, load_workflow_config
from app.core.state import GraphState
from app.core.utils import resolve_blueprints_dir, strip_markdown_fences

logger = logging.getLogger(__name__)

_PROVIDER: str = "google"
_MAX_OUTPUT_TOKENS: int = 65536
_LSE_PERSONA_FILENAME: str = "LEAD_SYSTEMS_ENGINEER.md"
_PLANNING_FORMAT_OVERRIDE: str = (
    "For this planning step ONLY, output a brief numbered list. "
    "Do NOT generate full milestone specifications."
)
_PLAN_ORDINAL_RE = re.compile(r"^(\d+)\.\s+(.*)$")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_TITLE_SCOPE_SEPARATOR_RE = re.compile(r"(?:[—–]|:\s)")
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
    "- Acceptance-criteria lists (§7.1): carry the contract's acceptance criteria; do "
    "NOT rewrite them into new per-milestone criteria.\n"
    "- Numbered case-ladders: render every path; do NOT merge branches whose outcomes "
    "coincide.\n"
    '- Test-coverage enumerations: an N-case "Tests must cover" list reaches the '
    "milestone as N cases; do NOT compress it to a sentence.\n"
    "- Tables and file inventories: a markdown TABLE is an enumeration; reproduce EVERY "
    "ROW, even when only VERIFYING the listed items.\n"
)
_WRAPPED_PRODUCES_TAG_RE = re.compile(
    r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?"
)
_PRODUCES_TAG_RE = re.compile(r"`?@" r"produces:\s*[^\s`]+`?[ \t]?")
_EMPTY_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)?\s*$")
_SD_CLASS_RE = re.compile(r"^SD_\d+")
_GLOBAL_SECTIONS_RE = re.compile(r"^\*\*Global sections:\*\*\s*(.+)$", re.MULTILINE)
_COVERAGE_MAP_RE = re.compile(r"\(Covers Contract\s+([^)]+)\)")
_GOLDEN_BULLET_RE = re.compile(r"^(\d+)\.\s")
_SECTION_SEPARATOR_RE = re.compile(r"[+,]")
_RANGE_DASH_RE = re.compile(r"[-–—]")
_SECTION_TOKEN_RE = re.compile(r"§?\d+(?:\.\d+)*")
_SECTION_ID_RE = re.compile(r"\d+(?:\.\d+)*")
_CONTRACT_HEADING_RE = re.compile(r"^(#{2,4})\s+(\d+(?:\.\d+)*)", re.MULTILINE)
_FENCE_RE = re.compile(r"^\s*`{3,}")
_INLINE_CODE_RE = re.compile(r"(`+)([^`]*)\1")
_MILESTONE_FILENAME_RE = re.compile(r"^MILESTONE_(\d+)\.md$")
_NO_COVERAGE_MAPS_WARNING = (
    "Stage 6.5: a contract is present but the golden path carries no "
    "'(Covers Contract ...)' coverage maps; falling back to the pre-Stage-6.5 shape "
    "and injecting no contract excerpt. An unscoped whole-contract blob is not a "
    "substitute for a scoped one — add coverage maps to the golden path to enable "
    "scoping."
)
_MILESTONE_GEN_ATTEMPTS: int = 3
_COMPLETE_LINE_ENDINGS: Tuple[str, ...] = (
    ".",
    "!",
    "?",
    ")",
    "]",
    "}",
    '"',
    "'",
    "*",
    "_",
    "`",
    "|",
)
_MILESTONE_TRUNCATION_REMEDY: str = (
    "re-roll; if it truncates again the section is over-capacity and must be split"
)
_TRANSPORT_ERRORS: Tuple[type, ...] = (
    httpx.TransportError,
    ConnectionError,
    TimeoutError,
)
_REGEX_LITERAL_RE = re.compile(r"""re\.compile\(\s*r?(?:"[^"\n]*"|'[^'\n]*')""")
_CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_ABSENCE_AC_RE = re.compile(
    r"(?i)(?:\bcontains?\s+no\b[^\n]{0,40}\b(?:stubs?|declarations?)\b"
    r"|\bdoes\s+not\s+(?:declare|define)\b[^\n]{0,20}`"
    r"|\bno\b[^\n]{0,40}\b(?:method|stub)\b[^\n]{0,30}\b(?:is|are)\s+declared\b"
    r"|\bdoes\s+not\s+contain\b[^\n]{0,40}\bstubs?\b)"
)
_NO_STUB_CLAUSE_RE = re.compile(
    r"(?i)\b(?:do\s+not|must\s+not)\b[^\n]{0,40}?\b(?:declare|stub)\b[^\n]{0,80}?"
    r"`(?:_[A-Za-z]\w*|execute)(?:\(\))?`"
)
_ABSENCE_GUARD_RE = re.compile(
    r"(?i)inspection-only|no test asserts absence|do not assert (?:the )?absence"
    r"|verified by (?:code |review )?inspection"
    r"|\bdo\s+not\b[^\n]{0,40}\bassert\w*\b[^\n]{0,100}\bare\s+absent\b"
)
_PLACEHOLDER_PIN_RE = re.compile(
    r"(?i)\b(?:asserts?|pytest\.raises)\b[^\n]{0,120}\bNotImplementedError\b"
)
_PLACEHOLDER_SCAN_GUARD_RE = re.compile(
    r"(?i)\bno\b[^\n]{0,80}\bplaceholder\b|no_placeholder"
)
_SCOPED_ABSENCE_RE = re.compile(r"(?i)\bverify\s+no\b[^\n]{0,160}\bfor\s+\w")
_BEHAVIOURAL_GUARD_RE = re.compile(r"(?i)\bbehaviou?ral(?:ly)?\b|\bdecoy\b")
_GOLDEN_TEST_NAME_RE = re.compile(r"`(?:Test\w+::)?(test_\w+)`")
_NOT_A_CARRY_RE = re.compile(
    r"(?i)\b(?:do\s+not|must\s+not|never)\s+(?:write|re-?declare|re-?define)\s+(?:the\s+)?`?$"
)
_CARRY_HEADING = "## Carried from the directive"
_CARRY_PREAMBLE = (
    "The text below is the directive's own, copied verbatim. Where it and the "
    "specification above differ, the text below governs."
)
_CARRY_LINE_RE = re.compile(r"^[ \t]*\*Carry:\*[ \t]*(.+?)[ \t]*$")
_CARRY_REF_RE = re.compile(r"^§(\d+(?:\.\d+)*)(?:\s+\[([^\]]+)\])?\s+(\S.*)$")
_CARRY_ITEM_RE = re.compile(r"^(\()?(\d+)(?(1)\))$")
_ITEM_MARKER_RE = re.compile(r"^([ \t]*)(?:(\d+)\.|\((\d+)\))[ \t]")
_GROUP_LEAD_RE = re.compile(r"^[-*][ \t]+\*\*(.+?)\*\*")
_LIST_BREAK_RE = re.compile(r"^[ \t]*(?:#|[-*+][ \t]|\d+\.[ \t]|\(\d+\)[ \t])")
_HISTORY_LABEL_RE = re.compile(r"[ \t]*\((?i:amendments?) #[^()\n]*\)")
_GATE_SECTIONS_RE = re.compile(r"^\*\*Gate sections:\*\*\s*(.+)$", re.MULTILINE)
_MANIFEST_HEADING_RE = re.compile(r"^#{2,4}\s+(\d+(?:\.\d+)*[a-z]?)", re.MULTILINE)
_INDEX_ROW_RE = re.compile(r"^\| (\d+) \|")
_INDEX_HEADER = "| N | title | model | prompt bytes | excerpt bytes | sections in slice |"
_INDEX_SEPARATOR = "|---|---|---|---|---|---|"
_GENERATED_HEADING_RE = re.compile(r"^###\s+Milestone\b[^\n:]*:?", re.MULTILINE)
_LOCAL_LABEL_LEAD_RE = re.compile(r"^[ \t]*M\d+(?:[ \t]+[-–—]|:)[ \t]+(?=\S)")
_LOCAL_LABEL_TAIL_RE = re.compile(r"(?<=\S)[ \t]*\(M\d+\)[ \t]*$")


class _NoRetryError(RuntimeError):
    """A deterministic generation failure the retry loop must not retry."""


def _load_lse_persona() -> str:
    persona_path = resolve_blueprints_dir() / "personas" / _LSE_PERSONA_FILENAME
    if not persona_path.is_file():
        raise RuntimeError(
            f"LSE persona file not found: {persona_path} — the Lead Systems Engineer "
            "persona is a protected runtime asset; its absence is a broken install."
        )
    return persona_path.read_text(encoding="utf-8")


def _strip_produces_tags(text: str) -> str:
    if "@produces" not in text:
        return text
    text = _WRAPPED_PRODUCES_TAG_RE.sub("\n", text)
    kept: List[str] = []
    for line in text.split("\n"):
        if "@produces" in line:
            line = _PRODUCES_TAG_RE.sub("", line).rstrip()
            if _EMPTY_LIST_ITEM_RE.match(line):
                continue
        kept.append(line)
    return "\n".join(kept)


def _normalize_section_id(token: str) -> str:
    return token.strip().lstrip("§").strip()


def _expand_section_range(chunk: str) -> List[str]:
    parts = [p for p in _RANGE_DASH_RE.split(chunk) if p.strip()]
    normalized = [_normalize_section_id(p) for p in parts]
    if len(normalized) != 2:
        return normalized
    start, end = normalized
    if not (_SECTION_ID_RE.fullmatch(start) and _SECTION_ID_RE.fullmatch(end)):
        return normalized
    start_parts = start.split(".")
    end_parts = end.split(".")
    if len(end_parts) == 1 and len(start_parts) > 1:
        end_parts = start_parts[:-1] + end_parts
    if end_parts[:-1] != start_parts[:-1]:
        return normalized
    start_tail, end_tail = int(start_parts[-1]), int(end_parts[-1])
    if end_tail < start_tail:
        return normalized
    head = start_parts[:-1]
    return [".".join(head + [str(n)]) for n in range(start_tail, end_tail + 1)]


def _parse_section_list(payload: str) -> List[str]:
    sections: List[str] = []
    for chunk in _SECTION_SEPARATOR_RE.split(payload):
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


def _blank(text: str) -> str:
    return re.sub(r"[^\r]", " ", text)


def _mask_code(text: str) -> str:
    """Blank fenced code blocks and inline code spans, preserving length and offsets."""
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
                _INLINE_CODE_RE.sub(lambda m: _blank(m.group(0)), line)
            )
    return "\n".join(masked)


def _strip_local_label(content: str) -> str:
    """Strip a directive-local ``Mn`` label from the first stamped heading's title."""
    heading = _GENERATED_HEADING_RE.search(content)
    if heading is None:
        return content
    line_end = content.find("\n", heading.end())
    if line_end == -1:
        line_end = len(content)
    title = content[heading.end() : line_end]
    stripped = _LOCAL_LABEL_LEAD_RE.sub(" ", title, count=1)
    stripped = _LOCAL_LABEL_TAIL_RE.sub("", stripped, count=1)
    if not stripped.strip():
        return content
    return content[: heading.end()] + stripped + content[line_end:]


def _extract_golden_path(directive_text: str) -> str | None:
    wisdom = re.search(r"## Distilled Wisdom[^\n]*\n", directive_text)
    if wisdom is None:
        return None
    section = directive_text[wisdom.end() - 1 :]
    section_end = section.find("\n## ")
    if section_end != -1:
        section = section[:section_end]
    golden = re.search(r"### Golden Path[^\n]*\n", section)
    if golden is None:
        return None
    body = section[golden.end() - 1 :]
    heading = re.search(r"\n#{1,3} ", body)
    if heading is not None:
        body = body[: heading.start()]
    return body.strip() or None


def _parse_plan(plan_text: str) -> List[Tuple[int, str, str]]:
    entries: List[Tuple[int, str, str]] = []
    for line in plan_text.splitlines():
        if line[:1].isspace():
            continue
        line = re.sub(r"^[-*]\s+", "", line)
        match = _PLAN_ORDINAL_RE.match(line)
        if match is None:
            continue
        rest = _BOLD_RE.sub(r"\1", match.group(2))
        parts = _TITLE_SCOPE_SEPARATOR_RE.split(rest, maxsplit=1)
        title = parts[0].strip()
        scope = parts[1].strip() if len(parts) > 1 else ""
        entries.append((int(match.group(1)), title, scope))
    return entries


def _strip_casualties(text: str) -> List[str]:
    if "@produces" not in text:
        return []
    stripped = _strip_produces_tags(text)
    return [
        m.group(0) for m in _REGEX_LITERAL_RE.finditer(text) if m.group(0) not in stripped
    ]


def _span_casualties(text: str) -> List[str]:
    if "@produces" not in text:
        return []
    casualties: List[str] = []
    for line in text.split("\n"):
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
    lines = text.split("\n")
    hits = [
        line
        for line in lines
        if _ABSENCE_AC_RE.search(line) and not _ABSENCE_GUARD_RE.search(line)
    ]
    if _ABSENCE_GUARD_RE.search(text) is None:
        for line in lines:
            if _NO_STUB_CLAUSE_RE.search(line):
                hits.append(line)
                break
    return hits


def _scan_placeholder_pins(text: str) -> List[str]:
    return [
        line
        for line in text.split("\n")
        if _PLACEHOLDER_PIN_RE.search(line) and not _PLACEHOLDER_SCAN_GUARD_RE.search(line)
    ]


def _scan_scoped_absences(text: str) -> List[str]:
    return [
        line
        for line in text.split("\n")
        if _SCOPED_ABSENCE_RE.search(line) and not _BEHAVIOURAL_GUARD_RE.search(line)
    ]


def _iter_golden_bullets(golden_text: str) -> List[Tuple[int, List[str]]]:
    """Each golden bullet as (ordinal, raw lines), in order of opening."""
    bullets: List[Tuple[int, List[str]]] = []
    current: List[str] | None = None
    for line in golden_text.split("\n"):
        opening = None
        if not line.startswith((" ", "\t")):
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
    owner: Dict[str, int] = {}
    for ordinal, lines in _iter_golden_bullets(golden_text):
        for name in _GOLDEN_TEST_NAME_RE.findall("\n".join(lines)):
            owner[name] = ordinal
    result: Dict[int, List[str]] = {}
    for name, ordinal in owner.items():
        result.setdefault(ordinal, []).append(name)
    return result


def _carries_test_name(text: str, name: str) -> bool:
    for match in re.finditer(rf"\b{re.escape(name)}\b", text):
        preceding = text[max(0, match.start() - 40) : match.start()]
        if _NOT_A_CARRY_RE.search(preceding) is None:
            return True
    return False


def _read_for_sweep(path: Path) -> str | None:
    """Guarded read of a window file; None when missing or unreadable."""
    try:
        if not path.exists():
            return None
        return _synthesized_part(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Could not read %s for the warning sweep: %s", path, exc)
        return None


def _synthesized_part(text: str) -> str:
    return text.split(f"\n{_CARRY_HEADING}\n", 1)[0]


def _drop_blank_edges(lines: List[str]) -> List[str]:
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


def _golden_bullets(golden_text: str) -> Dict[int, str]:
    return {
        ordinal: "\n".join(_drop_blank_edges(lines))
        for ordinal, lines in _iter_golden_bullets(golden_text)
    }


def _contract_section(contract_text: str, section: str) -> str | None:
    masked = _mask_code(contract_text)
    headings = list(_CONTRACT_HEADING_RE.finditer(masked))
    for position, heading in enumerate(headings):
        if heading.group(2) != section:
            continue
        newline = contract_text.find("\n", heading.end())
        if newline == -1:
            return ""
        end = len(contract_text)
        for later in headings[position + 1 :]:
            if len(later.group(1)) <= len(heading.group(1)):
                end = later.start()
                break
        return contract_text[newline + 1 : end]
    return None


def _contract_group(section_text: str, label: str) -> List[str]:
    lines = section_text.split("\n")
    label_re = re.compile(rf"{re.escape(label)}(?![\w-])")
    starts = []
    for index, line in enumerate(lines):
        lead = _GROUP_LEAD_RE.match(line)
        if lead is not None and label_re.match(lead.group(1)):
            starts.append(index)
    if len(starts) != 1:
        raise ValueError(f"{len(starts)} groups led by [{label}], not one")
    group = [lines[starts[0]]]
    for line in lines[starts[0] + 1 :]:
        if line.strip() and not line.startswith((" ", "\t")):
            break
        group.append(line)
    return group


def _parse_carry_items(spec: str) -> Tuple[List[int], bool]:
    numbers: List[int] = []
    styles: set[bool] = set()
    for part in spec.split(","):
        part = part.strip()
        tokens = [t.strip() for t in _RANGE_DASH_RE.split(part)]
        matches = [_CARRY_ITEM_RE.fullmatch(t) for t in tokens]
        if len(tokens) > 2 or any(m is None for m in matches):
            raise ValueError(f"{part!r} is not an item number or range")
        for match in matches:
            styles.add(match.group(1) is not None)
        if len(styles) > 1:
            raise ValueError("it mixes (n) and n items")
        bounds = [int(m.group(2)) for m in matches]
        if len(bounds) == 2 and bounds[1] < bounds[0]:
            raise ValueError(f"{part!r} runs backwards")
        numbers.extend(range(bounds[0], bounds[-1] + 1))
    return numbers, styles == {True}


def _carry_items(
    block: str, parenthesized: bool
) -> Tuple[List[str], Dict[int, str], set[int]]:
    lines = block.split("\n")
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
    at_depth = [m for m in markers if m[1] == depth]
    items: Dict[int, str] = {}
    lazy: set[int] = set()
    for index, _, number in at_depth:
        stop = index + 1
        while stop < len(lines):
            line = lines[stop]
            if line.strip() and len(line) - len(line.lstrip(" \t")) <= depth:
                break
            stop += 1
        if number in items:
            continue
        items[number] = "\n".join(_drop_blank_edges(lines[index:stop]))
        if (
            stop < len(lines)
            and lines[stop - 1].strip()
            and _LIST_BREAK_RE.match(lines[stop]) is None
        ):
            lazy.add(number)
    return lines[: at_depth[0][0]], items, lazy


def _resolve_carry_ref(
    ref: str, contract_text: str
) -> Tuple[str, List[Tuple[int, int, bool]]]:
    match = _CARRY_REF_RE.match(ref)
    if match is None:
        raise ValueError("it is not of the form §<section> [<group>] <items>")
    section, label, spec = match.group(1), match.group(2), match.group(3)
    numbers, parenthesized = _parse_carry_items(spec)
    body = _contract_section(contract_text, section)
    if body is None:
        raise ValueError(f"the contract has no §{section}")
    lead = ""
    block = body
    if label is not None:
        group = _contract_group(body, label)
        block = "\n".join(group)
    lead_lines, items, lazy = _carry_items(block, parenthesized)
    if label is not None:
        lead = "\n".join(_drop_blank_edges(lead_lines))
    wanted = list(dict.fromkeys(numbers))
    missing = [n for n in wanted if n not in items]
    if missing:
        raise ValueError(f"no item {', '.join(str(n) for n in missing)} there")
    parts = [f"*From the contract: {ref}*"]
    if lead.strip():
        parts.append(lead)
    parts.append("\n".join(items[n] for n in wanted))
    triples = [(n, items[n].count("\n") + 1, n in lazy) for n in wanted]
    return "\n\n".join(parts), triples


def _carry_resolutions(
    golden_text: str, contract_text: str
) -> Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]]:
    resolutions: Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]] = {}
    for ordinal, bullet in _golden_bullets(golden_text).items():
        resolved: List[Tuple[str, str, List[Tuple[int, int, bool]]]] = []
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
                        f"Golden bullet {ordinal} carries an unresolvable "
                        f"reference {ref!r}: {exc}."
                    ) from None
                resolved.append((ref, text, items))
        resolutions[ordinal] = resolved
    return resolutions


def _carry_appendices(golden_text: str, contract_text: str) -> Dict[int, str]:
    bullets = _golden_bullets(golden_text)
    resolutions = _carry_resolutions(golden_text, contract_text)
    appendices: Dict[int, str] = {}
    for ordinal, bullet in bullets.items():
        parts = [bullet] + [text for _, text, _ in resolutions.get(ordinal, [])]
        appendix = "\n\n".join(parts)
        appendices[ordinal] = _HISTORY_LABEL_RE.sub("", _strip_produces_tags(appendix))
    return appendices


class LSEAgent:
    def __init__(self, llm_config: Dict[str, Any] | None = None):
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

    async def _derive_stage65_sidecars(self, state: GraphState) -> Tuple[str, str, str]:
        directive_text = state["directive"]
        directive_path = Path(state.get("metadata", {}).get("directive_path", ""))

        contract_path = directive_path.with_suffix(".contract.md")
        contract_text = ""
        if contract_path.exists():
            contract_text = contract_path.read_text(encoding="utf-8")
            logger.info("Stage 6.5: loaded contract sidecar %s.", contract_path)

        golden_path_file = directive_path.with_suffix(".golden.md")
        if _SD_CLASS_RE.match(directive_path.stem) and not golden_path_file.exists():
            raise RuntimeError(
                f"SD-class directive {directive_path.stem} has no "
                f"{directive_path.stem}.golden.md sidecar; refusing to plan from the "
                "directive body. Generate the golden sidecar via the Phoenix Architect "
                "close packet before planning."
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

    def _compute_scope_map(
        self,
        plan_entries: Any,
        contract_text: str,
        golden_text: str,
    ) -> Dict[int, List[str]]:
        if not contract_text.strip():
            return {}
        if _COVERAGE_MAP_RE.search(golden_text) is None:
            logger.warning(_NO_COVERAGE_MAPS_WARNING)
            return {}

        globals_match = _GLOBAL_SECTIONS_RE.search(golden_text)
        if globals_match is None:
            raise RuntimeError(
                "Stage 6.5 scoping requires a '**Global sections:**' header when "
                "coverage maps are present."
            )
        global_sections = _parse_section_list(globals_match.group(1))

        covered: Dict[int, List[str]] = {}
        current: int | None = None
        for line in golden_text.splitlines():
            if not line.startswith(" ") and not line.startswith("\t"):
                bullet = _GOLDEN_BULLET_RE.match(line)
                if bullet is not None:
                    current = int(bullet.group(1))
            if current is None:
                continue
            for marker in _COVERAGE_MAP_RE.finditer(line):
                covered.setdefault(current, []).extend(
                    _parse_section_list(marker.group(1))
                )

        scope_map: Dict[int, List[str]] = {}
        for ordinal, sections in covered.items():
            scope_map[ordinal] = list(dict.fromkeys(global_sections + sections))

        uncovered: List[int] = []
        try:
            for entry in plan_entries or []:
                if isinstance(entry, (str, bytes)):
                    continue
                try:
                    ordinal = int(entry[0])
                except (TypeError, ValueError, IndexError, KeyError):
                    continue
                if ordinal not in scope_map:
                    uncovered.append(ordinal)
        except TypeError:
            pass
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
        self,
        scope_map: Dict[int, List[str]],
        contract_text: str,
    ) -> Dict[int, str]:
        headings: List[Tuple[int, int, str]] = []
        for match in _CONTRACT_HEADING_RE.finditer(_mask_code(contract_text)):
            headings.append((match.start(), len(match.group(1)), match.group(2)))

        full_ends: List[int] = []
        intro_ends: List[int] = []
        for position, (_, level, _) in enumerate(headings):
            intro_ends.append(
                headings[position + 1][0]
                if position + 1 < len(headings)
                else len(contract_text)
            )
            end = len(contract_text)
            for later_start, later_level, _ in headings[position + 1 :]:
                if later_level <= level:
                    end = later_start
                    break
            full_ends.append(end)

        index: Dict[str, List[int]] = {}
        for position, (_, _, section_id) in enumerate(headings):
            index.setdefault(section_id, []).append(position)

        excerpts: Dict[int, str] = {}
        for ordinal, tokens in scope_map.items():
            listed: List[str] = []
            for token in tokens:
                section_id = _normalize_section_id(token)
                if section_id not in index:
                    raise RuntimeError(
                        f"Stage 6.5: scope-map token {token!r} for milestone "
                        f"{ordinal} resolves to no contract heading."
                    )
                listed.append(section_id)
            listed_set = set(listed)

            spans: List[Tuple[int, int]] = []
            for section_id in listed:
                for position in index[section_id]:
                    spans.append((headings[position][0], full_ends[position]))
            for section_id in listed:
                parts = section_id.split(".")
                for depth in range(1, len(parts)):
                    ancestor = ".".join(parts[:depth])
                    if ancestor in listed_set:
                        continue
                    for position in index.get(ancestor, []):
                        spans.append((headings[position][0], intro_ends[position]))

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

    def _finalize_plan(self, plan_entries, plan_text, project_context, directive_path) -> int:
        if not plan_entries:
            raise RuntimeError(
                "Milestone plan parsing produced zero entries. Plan text may not "
                f"match expected format. Raw plan text: {plan_text[:500]}"
            )

        milestones_dir = Path(project_context) / ".ai" / "milestones"
        milestones_dir.mkdir(parents=True, exist_ok=True)

        existing_nums = set()
        for path in milestones_dir.glob("MILESTONE_*.md"):
            match = _MILESTONE_FILENAME_RE.match(path.name)
            if match:
                existing_nums.add(int(match.group(1)))

        starting_number = max(existing_nums) + 1 if existing_nums else 1
        for index in range(len(plan_entries)):
            plan_entries[index] = (
                starting_number + index,
                *tuple(plan_entries[index])[1:],
            )

        plan_file = milestones_dir / f"MILESTONE_PLAN_{Path(directive_path).stem}.md"
        plan_file.write_text(plan_text, encoding="utf-8")

        logger.info(
            "Finalized a %d-milestone plan renumbered from %d; wrote the plan to %s.",
            len(plan_entries),
            starting_number,
            plan_file,
        )
        return starting_number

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

    def _raise_if_output_budget_exhausted(self, milestone_num: int, result: Any) -> None:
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
        lines = [line.rstrip() for line in content.splitlines() if line.strip()]
        problems: List[str] = []
        if "Acceptance Criteria" not in content:
            problems.append("no 'Acceptance Criteria' section")
        if "Verification" not in content:
            problems.append("no 'Verification' section")
        last_line = lines[-1] if lines else ""
        if not last_line or not last_line.endswith(_COMPLETE_LINE_ENDINGS):
            problems.append(f"last line ends mid-line: {last_line[-60:]!r}")
        if len(lines) == 1:
            problems.append("entire body is a single line (a container repr?)")
        if problems:
            raise RuntimeError(
                f"Milestone {milestone_num} generation is structurally incomplete "
                f"({'; '.join(problems)}). Remedy: {_MILESTONE_TRUNCATION_REMEDY}."
            )

    async def _generate_with_retry(self, prompt: Tuple[str, str], milestone_num: int) -> str:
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
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> List[Path]:
        return [
            Path(project_context) / ".ai" / "milestones" / f"MILESTONE_{starting_number + i}.md"
            for i in range(len(plan_entries))
        ]

    def _warn_strip_casualties(self, plan_text: str, contract_text: str) -> None:
        seen_literals: set[str] = set()
        seen_lines: set[str] = set()
        for text in (plan_text, contract_text):
            for literal in _strip_casualties(text):
                if literal in seen_literals:
                    continue
                seen_literals.add(literal)
                logger.warning(
                    "The @produces strip alters a regex literal before the planner "
                    "sees it (write it as two adjacent literals): %s",
                    literal,
                )
            for line in _span_casualties(text):
                if line in seen_lines:
                    continue
                seen_lines.add(line)
                logger.warning(
                    "The @produces strip alters a code span before the planner sees "
                    "it (keep the tag outside the span, or split the marker into two "
                    "adjacent literals): %s",
                    line,
                )

    def _warn_absence_prescriptions(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> None:
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for i, path in enumerate(paths):
            number = starting_number + i
            text = _read_for_sweep(path)
            if text is None:
                continue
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

    def _warn_dropped_must_carries(
        self,
        must_carries: Dict[int, List[str]],
        plan_entries: list,
        starting_number: int,
        project_context: str,
    ) -> Dict[int, List[str]]:
        dropped: Dict[int, List[str]] = {}
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for i, path in enumerate(paths):
            names = must_carries.get(i, [])
            if not names:
                continue
            text = _read_for_sweep(path)
            if text is None:
                continue
            missing = [name for name in names if not _carries_test_name(text, name)]
            for name in missing:
                logger.warning(
                    "Milestone %d drops a test its golden bullet names (a must-carry "
                    "the planner did not keep): %s",
                    starting_number + i,
                    name,
                )
            if missing:
                dropped[i] = missing
        return dropped

    def _append_carries(
        self,
        carried: Dict[int, str],
        plan_entries: list,
        starting_number: int,
        project_context: str,
    ) -> int:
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
                path.unlink(missing_ok=True)
            raise
        if appended:
            logger.info(
                "Appended the directive's own text to %d milestone file(s) under '%s'.",
                appended,
                _CARRY_HEADING,
            )
        return appended

    def _archive_lse_inputs(
        self,
        plan_entries: list,
        plan_text: str,
        excerpts: Dict[int, str],
        starting_number: int,
        project_context: str,
    ) -> Path:
        archive_dir = Path(project_context) / ".ai" / "synthesis"
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "SYSTEM.md").write_text(self._persona, encoding="utf-8")

        rows: Dict[int, str] = {}
        index_path = archive_dir / "INDEX.md"
        if index_path.exists():
            for line in index_path.read_text(encoding="utf-8").splitlines():
                existing = _INDEX_ROW_RE.match(line)
                if existing is not None:
                    rows[int(existing.group(1))] = line

        for index, entry in enumerate(plan_entries):
            number = starting_number + index
            title, description = entry[1], entry[2]
            excerpt = excerpts.get(index, "")
            _, human = self._render_milestone_prompt(
                number, title, description, plan_text, contract_excerpt=excerpt
            )
            (archive_dir / f"MILESTONE_{number}.prompt.md").write_text(
                human, encoding="utf-8"
            )
            seen: List[str] = []
            for section in _MANIFEST_HEADING_RE.findall(_mask_code(excerpt)):
                if section not in seen:
                    seen.append(section)
            sections = ", ".join(seen) if seen else "—"
            rows[number] = (
                f"| {number} | {title} | {self._model} | {len(human):,} | "
                f"{len(excerpt):,} | {sections} |"
            )

        table = [_INDEX_HEADER, _INDEX_SEPARATOR] + [rows[n] for n in sorted(rows)]
        index_path.write_text("\n".join(table) + "\n", encoding="utf-8")
        logger.info(
            "LSE synthesis inputs archived: %d prompts → %s", len(plan_entries), archive_dir
        )
        return archive_dir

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

    def _write_milestone(self, number: int, content: str, project_context: str) -> Path:
        path = Path(project_context) / ".ai" / "milestones" / f"MILESTONE_{number}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        new_content, count = _GENERATED_HEADING_RE.subn(
            f"### Milestone {number}:", content, count=1
        )
        if count == 0:
            logger.warning(
                "No '### Milestone' heading found to normalize in milestone %d", number
            )
            new_content = content
        else:
            new_content = _strip_local_label(new_content)
        path.write_text(new_content, encoding="utf-8")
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
        results = await asyncio.gather(*tasks, return_exceptions=True)
        try:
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
            for number, content in results:
                self._write_milestone(number, content, project_context)
        except BaseException:
            for path in self._run_milestone_paths(
                plan_entries, starting_number, project_context
            ):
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
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        expected_numbers = {starting_number + i for i in range(len(plan_entries))}
        globbed: set[int] = set()
        for path in milestones_dir.glob("MILESTONE_*.md"):
            match = _MILESTONE_FILENAME_RE.match(path.name)
            if match is not None:
                globbed.add(int(match.group(1)))
        realized_numbers = {n for n in globbed if n in expected_numbers}
        if expected_numbers - realized_numbers:
            for path in self._run_milestone_paths(
                plan_entries, starting_number, project_context
            ):
                path.unlink(missing_ok=True)
            raise RuntimeError(
                f"Missing expected milestone files: {expected_numbers - realized_numbers}"
            )

    def _warn_dark_sections(
        self, scope_map: Dict[int, List[str]], contract_text: str, golden_text: str
    ) -> None:
        if not scope_map:
            return
        headings = [
            match.group(2)
            for match in _CONTRACT_HEADING_RE.finditer(_mask_code(contract_text))
        ]
        covered = {
            _normalize_section_id(token)
            for tokens in scope_map.values()
            for token in tokens
        }
        gates: List[str] = []
        gate_match = _GATE_SECTIONS_RE.search(golden_text)
        if gate_match is not None:
            gates = [
                _normalize_section_id(t) for t in _parse_section_list(gate_match.group(1))
            ]
        dark: set[str] = set()
        for heading in headings:
            if any(heading == g or heading.startswith(g + ".") for g in gates):
                continue
            if (
                heading in covered
                or any(heading.startswith(s + ".") for s in covered)
                or any(s.startswith(heading + ".") for s in covered)
            ):
                continue
            dark.add(heading)
        if dark:
            logger.warning(
                "contract sections in no milestone slice: %s — prescription the LSE "
                "will never see",
                sorted(dark),
            )

    async def execute(self, state: GraphState) -> GraphState:
        for key in ("directive", "project_context"):
            if not state.get(key):
                raise ValueError(
                    f"LSEAgent.execute requires state['{key}'] to be present and non-empty"
                )
        project_context = state["project_context"]
        directive_path = self._directive_path(state)

        contract_text, golden_text, plan_text = await self._derive_stage65_sidecars(state)
        plan_entries = _parse_plan(plan_text)

        seen_ordinals: set[int] = set()
        for entry in plan_entries:
            if entry[0] in seen_ordinals:
                raise RuntimeError(
                    f"Duplicate milestone ordinal {entry[0]} in the parsed plan. "
                    "Each golden bullet must carry a unique ordinal: a duplicate hands "
                    "two milestones the same scoped excerpt."
                )
            seen_ordinals.add(entry[0])

        scope_map = self._compute_scope_map(plan_entries, contract_text, golden_text)
        excerpts = self._slice_to_excerpts(scope_map, contract_text)
        excerpts = {
            index: excerpts.get(entry[0], "") for index, entry in enumerate(plan_entries)
        }
        carries = _golden_must_carry_tests(golden_text)
        must_carries = {i: carries.get(entry[0], []) for i, entry in enumerate(plan_entries)}

        self._warn_dark_sections(scope_map, contract_text, golden_text)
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
