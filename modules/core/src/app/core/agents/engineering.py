"""The planner agent: model bindings, plan routing, generation and parsing."""

import asyncio
import contextlib
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

import app.core.llm_factory as llm_factory
from app.core.config_loader import get_default_gemini_model, load_workflow_config
from app.core.state import GraphState
from app.core.utils import resolve_blueprints_dir, strip_markdown_fences

logger = logging.getLogger(__name__)

_PROVIDER = "google"
_MAX_OUTPUT_TOKENS = 65536  # Amendment #146
_LSE_PERSONA_FILENAME = "LEAD_SYSTEMS_ENGINEER.md"
_PLANNING_FORMAT_OVERRIDE = (
    "For this planning step ONLY, output a brief numbered list. "
    "Do NOT generate full milestone specifications."
)
_PLAN_ORDINAL_RE = re.compile(r"^(\d+)\.\s+(.*)$")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_SD_CLASS_RE = re.compile(r"^SD_\d+")
_MILESTONE_FILENAME_RE = re.compile(r"^MILESTONE_(\d+)\.md$")

# Stage 6.5 scoping: code masking, golden structure and section lists.
_FENCE_RE = re.compile(r"^\s*`{3,}")
_INLINE_CODE_RE = re.compile(r"(`+)([^`]*)\1")
_GOLDEN_BULLET_RE = re.compile(r"^(\d+)\.\s")
_COVERAGE_MAP_RE = re.compile(r"\(Covers Contract\s+([^)]+)\)")
_GLOBAL_SECTIONS_RE = re.compile(r"^\*\*Global sections:\*\*[ \t]*(\S.*)$", re.MULTILINE)
_SECTION_SEPARATOR_RE = re.compile(r"[+,]")
_RANGE_DASH_RE = re.compile("[-\N{EN DASH}\N{EM DASH}]")
_SECTION_TOKEN_RE = re.compile("\N{SECTION SIGN}?" r"\d+(?:\.\d+)*")
_SECTION_ID_RE = re.compile(r"\d+(?:\.\d+)*")
# A numbered contract heading: group 1 is the `#` run, group 2 the bare section id.
_CONTRACT_HEADING_RE = re.compile(r"^(#{2,4})\s+(\d+(?:\.\d+)*)", re.MULTILINE)
_DEEPEST_HEADING_LEVEL = 4

# Each tag marker is written as two adjacent literals so that stripping tags from
# text that quotes this source cannot cut the pattern itself.
_WRAPPED_PRODUCES_TAG_RE = re.compile(r"[ \t]*`?@" r"produces:[ \t]*\n[ \t]*[A-Za-z0-9_./-]+`?[ \t]?")
_PRODUCES_TAG_RE = re.compile(r"`?@" r"produces:\s*[^\s`]+`?[ \t]?")
_PARENTHESIZED_TAGS_RE = re.compile(r"[ \t]*\((?:[ \t]*`?@" r"produces:\s*[^\s`]+`?,?)+[ \t]*\)")
_EMPTY_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)?\s*$")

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
    "- Acceptance-criteria lists (\N{SECTION SIGN}7.1): carry the contract's acceptance criteria; do "
    "NOT rewrite them into new per-milestone criteria.\n"
    "- Numbered case-ladders: render every path; do NOT merge branches whose outcomes "
    "coincide.\n"
    '- Test-coverage enumerations: an N-case "Tests must cover" list reaches the '
    "milestone as N cases; do NOT compress it to a sentence.\n"
    "- Tables and file inventories: a markdown TABLE is an enumeration; reproduce EVERY "
    "ROW, even when only VERIFYING the listed items.\n"
)

# Reliable generation: attempts per milestone and the structural completeness guard.
_MILESTONE_GEN_ATTEMPTS = 3
_MILESTONE_TRUNCATION_REMEDY = (
    "re-roll; if it truncates again the section is over-capacity and must be split"
)
_COMPLETE_LINE_ENDINGS = (".", "!", "?", ")", "]", "}", '"', "'", "*", "_", "`", "|")
_TRANSPORT_ERRORS = (httpx.TransportError, ConnectionError, TimeoutError)


def _load_lse_persona() -> str:
    """Return the planner persona; raise RuntimeError when the file is absent."""
    persona_path = resolve_blueprints_dir() / "personas" / _LSE_PERSONA_FILENAME
    if not persona_path.is_file():
        raise RuntimeError(f"LSE persona file not found: {persona_path}")
    return persona_path.read_text(encoding="utf-8")


def _normalize_section_id(token: str) -> str:
    """Return `token` without surrounding whitespace or leading section signs."""
    return token.strip().lstrip("\N{SECTION SIGN}").strip()


def _blank(text: str) -> str:
    """Return `text` with every character except line breaks replaced by a space."""
    return re.sub(r"[^\r\n]", " ", text)


def _mask_code(text: str) -> str:
    """Return `text` with fenced blocks and inline code spans blanked.

    Length, offsets and line breaks are kept. An unterminated fence masks to the
    end of the text, and backticks pair within one line only.
    """
    masked = []
    fenced = False
    for line in text.split("\n"):
        if _FENCE_RE.match(line):
            fenced = not fenced
            masked.append(_blank(line))
        elif fenced:
            masked.append(_blank(line))
        else:
            masked.append(_INLINE_CODE_RE.sub(lambda span: _blank(span.group()), line))
    return "\n".join(masked)


def _expand_section_chunk(chunk: str) -> List[str]:
    """Return the section ids of one separator-free chunk of a section list."""
    if not _RANGE_DASH_RE.search(chunk):
        return [_normalize_section_id(token) for token in _SECTION_TOKEN_RE.findall(chunk)]

    # Only a part blank before normalising is dropped: a bare section sign stays, as "".
    ids = [_normalize_section_id(part) for part in _RANGE_DASH_RE.split(chunk) if part.strip()]
    if len(ids) != 2 or not all(_SECTION_ID_RE.fullmatch(part) for part in ids):
        return ids

    start, end = ids
    head, _, first = start.rpartition(".")
    end_head, end_dot, last = end.rpartition(".")
    if end_dot and end_head != head:
        return [start, end]
    prefix = f"{head}." if head else ""
    if int(last) < int(first):
        return [start, f"{prefix}{last}"]
    return [f"{prefix}{number}" for number in range(int(first), int(last) + 1)]


def _parse_section_list(payload: str) -> List[str]:
    """Return the ids a `+`/`,`-separated section list names, in order, ranges expanded."""
    return [
        section
        for chunk in _SECTION_SEPARATOR_RE.split(payload)
        for section in _expand_section_chunk(chunk.strip())
    ]


def _extract_golden_path(directive_text: str) -> str | None:
    """Return the Golden Path body under Distilled Wisdom, or None if absent or empty."""
    wisdom = re.search(r"## Distilled Wisdom[^\n]*\n", directive_text)
    if wisdom is None:
        return None
    # Keep the heading's newline, so a heading on the very next line still matches.
    section = directive_text[wisdom.end() - 1 :]
    section = section.split("\n## ", 1)[0]

    golden = re.search(r"### Golden Path[^\n]*\n", section)
    if golden is None:
        return None
    body = section[golden.end() - 1 :]
    next_heading = re.search(r"\n#{1,3} ", body)
    if next_heading is not None:
        body = body[: next_heading.start()]
    return body.strip() or None


def _parse_plan(plan_text: str) -> List[Tuple[int, str, str]]:
    """Return `(ordinal, title, scope)` for each top-level numbered entry."""
    entries = []
    for line in plan_text.splitlines():
        if line != line.lstrip():
            continue
        line = re.sub(r"^[-*]\s+", "", line)
        match = _PLAN_ORDINAL_RE.match(line)
        if match is None:
            continue
        remainder = _BOLD_RE.sub(r"\1", match.group(2))
        title, *scope = re.split(r"(?:[\N{EM DASH}\N{EN DASH}]|:\s)", remainder, maxsplit=1)
        entries.append((int(match.group(1)), title.strip(), "".join(scope).strip()))
    return entries


def _strip_produces_tags(text: str) -> str:
    """Return `text` without its `@produces:` tags; all other text is unchanged."""
    if "@produces" not in text:
        return text
    kept = []
    unwrapped = _WRAPPED_PRODUCES_TAG_RE.sub("\n", text)
    for line in unwrapped.splitlines(keepends=True):
        body = line.splitlines()[0]
        if "@produces" in body:
            stripped = _PRODUCES_TAG_RE.sub("", _PARENTHESIZED_TAGS_RE.sub("", body))
            # A line that only mentions the marker held no tag: leave it as it is.
            if stripped != body:
                stripped = stripped.rstrip()
                if _EMPTY_LIST_ITEM_RE.match(stripped):
                    continue
                line = stripped + line[len(body) :]
        kept.append(line)
    return "".join(kept)


# Step 6c, strip survival: what the tag strip must not cut.
_REGEX_LITERAL_RE = re.compile(r"""re\.compile\(\s*r?(?:"[^"\n]*"|'[^'\n]*')""")
_CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")


def _strip_casualties(text: str) -> List[str]:
    """Return the regex literals in `text` that the tag strip would alter."""
    if "@produces" not in text:
        return []
    stripped = _strip_produces_tags(text)
    return [
        match.group(0)
        for match in _REGEX_LITERAL_RE.finditer(text)
        if match.group(0) not in stripped
    ]


def _span_casualties(text: str) -> List[str]:
    """Return each line holding a code span that quotes a tag among other characters.

    A single-backtick span that is exactly a tag is a declaration, not a casualty.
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


# Step 9a: absence prescriptions (R1, R2), placeholder pins (R3), scoped absences (R4).
_ABSENCE_AC_RE = re.compile(r"(?i)(?:\bcontains?\s+no\b[^\n]{0,40}\b(?:stubs?|declarations?)\b|\bdoes\s+not\s+(?:declare|define)\b[^\n]{0,20}`|\bno\b[^\n]{0,40}\b(?:method|stub)\b[^\n]{0,30}\b(?:is|are)\s+declared\b|\bdoes\s+not\s+contain\b[^\n]{0,40}\bstubs?\b)")
_NO_STUB_CLAUSE_RE = re.compile(r"(?i)\b(?:do\s+not|must\s+not)\b[^\n]{0,40}?\b(?:declare|stub)\b[^\n]{0,80}?`(?:_[A-Za-z]\w*|execute)(?:\(\))?`")
_ABSENCE_GUARD_RE = re.compile(r"(?i)inspection-only|no test asserts absence|do not assert (?:the )?absence|verified by (?:code |review )?inspection|\bdo\s+not\b[^\n]{0,40}\bassert\w*\b[^\n]{0,100}\bare\s+absent\b")
_PLACEHOLDER_PIN_RE = re.compile(r"(?i)\b(?:asserts?|pytest\.raises)\b[^\n]{0,120}\bNotImplementedError\b")
_PLACEHOLDER_SCAN_GUARD_RE = re.compile(r"(?i)\bno\b[^\n]{0,80}\bplaceholder\b|no_placeholder")
_SCOPED_ABSENCE_RE = re.compile(r"(?i)\bverify\s+no\b[^\n]{0,160}\bfor\s+\w")
_BEHAVIOURAL_GUARD_RE = re.compile(r"(?i)\bbehaviou?ral(?:ly)?\b|\bdecoy\b")


def _scan_absence_prescriptions(text: str) -> List[str]:
    """Return the unguarded absence lines, then at most one no-stub clause.

    The clause is looked for only when no line of `text` carries the guard.
    """
    lines = text.splitlines()
    hits = [
        line
        for line in lines
        if _ABSENCE_AC_RE.search(line) and not _ABSENCE_GUARD_RE.search(line)
    ]
    if not _ABSENCE_GUARD_RE.search(text):
        hits.extend([line for line in lines if _NO_STUB_CLAUSE_RE.search(line)][:1])
    return hits


def _scan_placeholder_pins(text: str) -> List[str]:
    """Return the lines that have a test expect a placeholder's NotImplementedError."""
    return [
        line
        for line in text.splitlines()
        if _PLACEHOLDER_PIN_RE.search(line) and not _PLACEHOLDER_SCAN_GUARD_RE.search(line)
    ]


def _scan_scoped_absences(text: str) -> List[str]:
    """Return the lines that verify an absence for one use without a behavioural test."""
    return [
        line
        for line in text.splitlines()
        if _SCOPED_ABSENCE_RE.search(line) and not _BEHAVIOURAL_GUARD_RE.search(line)
    ]


# Steps 6d and 9c: the directive's own text, appended to each milestone file.
_CARRY_HEADING = "## Carried from the directive"
_CARRY_PREAMBLE = "The text below is the directive's own, copied verbatim. Where it and the specification above differ, the text below governs. Each numbered case below is a test of every clause it states; a line above that names a case by number points to it and does not restate it."
_CARRY_LINE_RE = re.compile(r"^[ \t]*\*Carry:\*[ \t]*(.+?)[ \t]*$")
_CARRY_REF_RE = re.compile("^\N{SECTION SIGN}" r"(\d+(?:\.\d+)*)(?:\s+\[([^\]]+)\])?\s+(\S.*)$")
_CARRY_ITEM_RE = re.compile(r"^(\()?(\d+)(?(1)\))$")
_ITEM_MARKER_RE = re.compile(r"^([ \t]*)(?:(\d+)\.|\((\d+)\))[ \t]")
_GROUP_LEAD_RE = re.compile(r"^[-*][ \t]+\*\*(.+?)\*\*")
_LIST_BREAK_RE = re.compile(r"^[ \t]*(?:#|[-*+][ \t]|\d+\.[ \t]|\(\d+\)[ \t])")
_HISTORY_LABEL_RE = re.compile(r"[ \t]*\((?i:amendments?) #[^()\n]*\)")
_CARRIED_FROM_PREFIX = "*From the contract: "


def _synthesized_part(text: str) -> str:
    """Return the part of a milestone file that precedes the carried heading line."""
    return text.split(f"\n{_CARRY_HEADING}\n", 1)[0]


def _golden_bullets(golden_text: str) -> Dict[int, str]:
    """Return each golden bullet's text, keyed by the bullet's own ordinal.

    An unindented numbered line opens a bullet, which runs until the next one or
    until a line starting `#` or `**[`.
    """
    bullets: Dict[int, List[str]] = {}
    current: Optional[List[str]] = None
    for line in golden_text.splitlines():
        opening = _GOLDEN_BULLET_RE.match(line)
        if opening is not None:
            current = bullets[int(opening.group(1))] = [line]
        elif line.startswith(("#", "**[")):
            current = None
        elif current is not None:
            current.append(line)

    for lines in bullets.values():
        # The opening line is never blank, so only the tail can be.
        while not lines[-1].strip():
            lines.pop()
    return {ordinal: "\n".join(lines) for ordinal, lines in bullets.items()}


def _contract_section(contract_text: str, section: str) -> str | None:
    """Return the body of the contract heading numbered `section`, or None.

    The body keeps sub-sections and unnumbered headings, and ends at the next
    numbered heading of the same or a higher level.
    """
    # Masking keeps offsets, so these matches index into the original text.
    headings = list(_CONTRACT_HEADING_RE.finditer(_mask_code(contract_text)))
    for index, heading in enumerate(headings):
        if heading.group(2) != section:
            continue
        newline = contract_text.find("\n", heading.end())
        start = len(contract_text) if newline < 0 else newline + 1
        end = next(
            (
                other.start()
                for other in headings[index + 1 :]
                if len(other.group(1)) <= len(heading.group(1))
            ),
            len(contract_text),
        )
        return contract_text[start:end]
    return None


def _contract_group(section_text: str, label: str) -> List[str]:
    """Return the lines of the one group whose bold lead starts with `label`.

    Raises ValueError unless exactly one line of the section leads such a group.
    """
    label_re = re.compile(rf"{re.escape(label)}(?![\w-])")
    lines = section_text.splitlines()
    starts = [
        index
        for index, line in enumerate(lines)
        if (lead := _GROUP_LEAD_RE.match(line)) and label_re.match(lead.group(1))
    ]
    if len(starts) != 1:
        raise ValueError(f"{len(starts)} groups led by [{label}], not one")

    start = starts[0]
    end = next(
        (
            index
            for index in range(start + 1, len(lines))
            if lines[index].strip() and not lines[index].startswith((" ", "\t"))
        ),
        len(lines),
    )
    return lines[start:end]


def _parse_carry_items(spec: str) -> Tuple[List[int], bool]:
    """Return the item numbers `spec` names, as written, and whether they read `(n)`."""
    numbers: List[int] = []
    styles = set()
    for part in (piece.strip() for piece in spec.split(",")):
        bounds = [_CARRY_ITEM_RE.fullmatch(bound.strip()) for bound in _RANGE_DASH_RE.split(part)]
        if len(bounds) > 2 or not all(bounds):
            raise ValueError(f"{part!r} is not an item number or range")
        first, last = int(bounds[0].group(2)), int(bounds[-1].group(2))
        if last < first:
            raise ValueError(f"{part!r} runs backwards")
        styles.update(bound.group(1) is not None for bound in bounds)
        numbers.extend(range(first, last + 1))

    if len(styles) > 1:
        raise ValueError("it mixes (n) and n items")
    return numbers, True in styles


def _carry_items(block: str, parenthesized: bool) -> Tuple[List[str], Dict[int, str], set[int]]:
    """Return `(lead_lines, items, lazy)` for the items of one marker style in `block`.

    `lead_lines` precede the first item. `lazy` numbers the items ended by a plain
    line that follows their text directly.
    """
    lines = block.splitlines()
    style_group = 3 if parenthesized else 2
    markers = [_ITEM_MARKER_RE.match(line) for line in lines]
    depth = min(
        (len(marker.group(1)) for marker in markers if marker and marker.group(style_group)),
        default=0,
    )

    lead: List[str] = []
    found: List[Tuple[int, List[str]]] = []
    lazy: set[int] = set()
    seen: set[int] = set()
    current: Optional[int] = None
    for line, marker in zip(lines, markers):
        indent = len(line) - len(line.lstrip(" \t"))
        if marker and marker.group(style_group) and indent == depth:
            ends_current = True
        else:
            ends_current = bool(line.strip()) and indent <= depth

        if current is not None and ends_current:
            if found[-1][1][-1].strip() and not _LIST_BREAK_RE.match(line):
                lazy.add(current)
            current = None

        if marker and marker.group(style_group) and indent == depth:
            number = int(marker.group(style_group))
            # A repeated number is read past: the first item with it wins.
            current = None if number in seen else number
            if current is not None:
                seen.add(number)
                found.append((number, [line]))
        elif current is not None:
            found[-1][1].append(line)
        elif not seen:
            lead.append(line)

    items = {number: "\n".join(item_lines).rstrip() for number, item_lines in found}
    return lead, items, lazy


def _resolve_carry_ref(ref: str, contract_text: str) -> Tuple[str, List[Tuple[int, int, bool]]]:
    """Return the block one reference routes and its `(number, line count, lazy)` items.

    Raises ValueError when the reference does not name items the contract has.
    """
    match = _CARRY_REF_RE.fullmatch(ref)
    if match is None:
        raise ValueError("it is not of the form \N{SECTION SIGN}<section> [<group>] <items>")
    section, label, spec = match.groups()

    block = _contract_section(contract_text, section)
    if block is None:
        raise ValueError(f"the contract has no \N{SECTION SIGN}{section}")
    if label is not None:
        block = "\n".join(_contract_group(block, label))

    numbers, parenthesized = _parse_carry_items(spec)
    lead, items, lazy = _carry_items(block, parenthesized)
    wanted = list(dict.fromkeys(numbers))
    missing = [str(number) for number in wanted if number not in items]
    if missing:
        raise ValueError(f"no item {', '.join(missing)} there")

    parts = [f"{_CARRIED_FROM_PREFIX}{ref}*"]
    # Only a group has a lead to copy: a section's intro is not routed.
    if label is not None:
        parts.append("\n".join(lead).rstrip())
    parts.append("\n".join(items[number] for number in wanted))
    triples = [(number, items[number].count("\n") + 1, number in lazy) for number in wanted]
    return "\n\n".join(parts), triples


def _carry_resolutions(
    golden_text: str, contract_text: str
) -> Dict[int, List[Tuple[str, str, List[Tuple[int, int, bool]]]]]:
    """Return `(ref, text, items)` for every reference of every golden bullet.

    Raises RuntimeError naming the bullet and the first reference that fails.
    """
    resolutions = {}
    for ordinal, bullet in _golden_bullets(golden_text).items():
        resolved = []
        for line in bullet.split("\n"):
            carry = _CARRY_LINE_RE.match(line)
            if carry is None:
                continue
            for ref in (piece.strip() for piece in carry.group(1).split(";")):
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
    """Return each golden bullet's appendix: the bullet, then what its references route."""
    bullets = _golden_bullets(golden_text)
    appendices = {}
    for ordinal, resolved in _carry_resolutions(golden_text, contract_text).items():
        appendix = "\n\n".join([bullets[ordinal], *(text for _, text, _ in resolved)])
        appendices[ordinal] = _HISTORY_LABEL_RE.sub("", _strip_produces_tags(appendix))
    return appendices


def _read_for_sweep(path: Path) -> str | None:
    """Return the synthesized part of a milestone file, or None when it cannot be read."""
    text = _read_whole_for_sweep(path)
    return None if text is None else _synthesized_part(text)


def _read_whole_for_sweep(path: Path) -> str | None:
    """Return a whole milestone file, or None, with a warning, when it cannot be read."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        logger.warning("Could not read %s for the warning sweep: %s", path, exc)
        return None


# Step 9e: a phrase the directive states only negated.
_NEGATION_MARK_RE = re.compile(r"(?:\bNOT\b|\bNEVER\b|\(not\b)[ \t]+")
_PHRASE_END_RE = re.compile(r"[.,;:()\[\]" "\N{EM DASH}\N{EN DASH}" r"!?]|\s-\s|$")
_NEGATED_BEFORE_RE = re.compile(r"(?i)(?:\bnot\b|\bnever\b|\bno\b|n't\b|\bwithout\b|\brather than\b|\binstead of\b|\bnor\b)[^.;:!?]*$")
_NEGATED_PHRASE_WORDS = 3


def _negated_phrases(text: str) -> List[str]:
    """Return the first words of each run that follows a negation mark."""
    phrases: Dict[str, str] = {}
    for line in text.splitlines():
        for mark in _NEGATION_MARK_RE.finditer(line):
            end = _PHRASE_END_RE.search(line, mark.end())
            words = line[mark.end() : end.start()].split()
            if len(words) >= _NEGATED_PHRASE_WORDS:
                phrase = " ".join(words[:_NEGATED_PHRASE_WORDS])
                phrases.setdefault(phrase.casefold(), phrase)
    return list(phrases.values())


def _phrase_re(phrase: str) -> re.Pattern:
    """Return the pattern that finds `phrase` as whole words outside a code span edge."""
    words = r"\s+".join(re.escape(word) for word in phrase.split())
    return re.compile(rf"(?i)(?<![\w`]){words}(?![\w`])")


def _unnegated_lines(text: str, pattern: re.Pattern) -> List[int]:
    """Return the numbers of the lines that state `pattern` with no negation before it."""
    return [
        number
        for number, line in enumerate(text.splitlines(), start=1)
        if any(
            not _NEGATED_BEFORE_RE.search(line[: match.start()])
            for match in pattern.finditer(line)
        )
    ]


def _unnegated_phrases(text: str, excerpt: str) -> List[Tuple[int, str]]:
    """Return `(line, phrase)` where the synthesized part drops a carried negation.

    A phrase the carried part or the contract excerpt also states un-negated is skipped.
    """
    synthesized, *carried_parts = text.split(f"\n{_CARRY_HEADING}\n", 1)
    if not carried_parts:
        return []
    carried = carried_parts[0]

    hits = []
    for phrase in _negated_phrases(carried):
        pattern = _phrase_re(phrase)
        if _unnegated_lines(carried, pattern) or _unnegated_lines(excerpt, pattern):
            continue
        hits.extend((line, phrase) for line in _unnegated_lines(synthesized, pattern))
    return sorted(hits, key=lambda hit: hit[0])


# Step 9f: a return type the directive text never states for that name.
_SIGNATURE_NAME_RE = re.compile(r"(?<![\w.])(?:def\s+)?([A-Za-z_]\w*)\(")
_ARROW_RE = re.compile(r"\s*->\s*")
_UNION_BAR_RE = re.compile(r"\s*\|\s*(?=[A-Za-z_])")
_SIGNATURE_SPAN = 600
_TYPING_ALIASES = {"Dict": "dict", "List": "list", "Tuple": "tuple", "Set": "set", "FrozenSet": "frozenset", "Type": "type"}
_BUILTIN_TYPES = frozenset({"dict", "list", "tuple", "set", "frozenset", "str", "int", "float", "bool", "bytes", "None", "object", "type", "complex", "bytearray"})
_DOTTED_NAME_RE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")


def _close_paren(text: str, start: int) -> int:
    """Return the index of the `)` closing the `(` at `start`, or -1.

    A backtick, or a close beyond the signature span, gives -1.
    """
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
    """Return the annotation after the `->` at `pos`, or None when there is no whole one."""
    arrow = _ARROW_RE.match(text, pos)
    if arrow is None:
        return None

    end = arrow.end()
    while True:
        name = _DOTTED_NAME_RE.match(text, end)
        if name is None:
            return None
        end = name.end()
        if text.startswith("[", end):
            depth = 0
            while end < len(text):
                char = text[end]
                if char in "`\n":
                    return None
                depth += (char == "[") - (char == "]")
                end += 1
                if depth == 0:
                    break
            if depth:
                return None
        bar = _UNION_BAR_RE.match(text, end)
        if bar is None:
            return text[arrow.end() : end]
        end = bar.end()


def _signatures(text: str) -> List[Tuple[int, str, str]]:
    """Return `(line, name, return type)` for each `name(...) -> T` in `text`."""
    found = []
    for match in _SIGNATURE_NAME_RE.finditer(text):
        close = _close_paren(text, match.end() - 1)
        if close < 0:
            continue
        annotation = _return_type(text, close + 1)
        if annotation is not None:
            found.append((text.count("\n", 0, match.start(1)) + 1, match.group(1), annotation))
    return found


def _split_top(text: str, sep: str) -> List[str]:
    """Split `text` on the character `sep` wherever no bracket or parenthesis is open."""
    parts = []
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
    return parts


def _type_origins(annotation: str) -> frozenset | None:
    """Return the outer types `annotation` allows, or None when it is not a type."""
    members = _split_top(annotation, "|")
    if len(members) == 1:
        head, bracket, rest = annotation.strip().partition("[")
        name = head.strip().rsplit(".", 1)[-1]
        name = _TYPING_ALIASES.get(name, name)
        if name in ("Optional", "Union") and bracket:
            members = [part for part in _split_top(rest.removesuffix("]"), ",") if part.strip()]
            if name == "Optional":
                members.append("None")
        else:
            if name in _BUILTIN_TYPES:
                return frozenset({name})
            bare = name.lstrip("_")
            # A typevar or a variable's name is not a type.
            if len(bare) <= 1 or not bare[0].isupper():
                return None
            return frozenset({name})

    origins = [_type_origins(member) for member in members]
    if not origins or None in origins:
        return None
    return frozenset().union(*origins)


def _contradicted_signatures(text: str, contract_text: str) -> List[Tuple[int, str, str, List[str]]]:
    """Return `(line, name, annotation, stated)` for synthesized return types in conflict.

    The stated types are those of the whole contract and of the carried part.
    """
    synthesized, *carried_parts = text.split(f"\n{_CARRY_HEADING}\n", 1)
    if not carried_parts:
        return []

    stated: Dict[str, Dict[frozenset, str]] = {}
    for source in (contract_text, carried_parts[0]):
        for _, name, annotation in _signatures(source):
            origins = _type_origins(annotation)
            if origins is not None:
                stated.setdefault(name, {}).setdefault(origins, annotation)

    hits = []
    for line, name, annotation in _signatures(synthesized):
        origins = _type_origins(annotation)
        known = stated.get(name)
        if origins is not None and known and origins not in known:
            hits.append((line, name, annotation, sorted(known.values())))
    return hits


# Step 1b: the run's warnings record.
_WARNINGS_FILENAME = "WARNINGS.md"


class _WarningsRecord(logging.Filter):
    """Copies the run's warnings to `.ai/synthesis/WARNINGS.md` as they are logged.

    A filter rather than a handler, so that a handler-less logger keeps its
    last-resort terminal output.
    """

    def __init__(self, project_context: str | Path, directive_name: str) -> None:
        super().__init__()
        self._path = Path(project_context) / ".ai" / "synthesis" / _WARNINGS_FILENAME
        self._count = 0
        self._write(f"## {directive_name}\n\n")

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            try:
                message = record.getMessage()
            except Exception:
                message = f"{record.msg}"
            self._count += 1
            indented = message.replace("\n", "\n  ")
            self._write(f"- {indented}\n")
        return True

    def close(self, exc: BaseException | None = None) -> None:
        """Write the closing line: the count, and what stopped the run if anything did."""
        separator = "\n" if self._count else ""
        if exc is None:
            closing = f"{self._count} warning(s)."
        else:
            closing = f"Stopped by {type(exc).__name__} after {self._count} warning(s)."
        self._write(f"{separator}{closing}\n\n")

    def _write(self, text: str) -> None:
        # The record is a diagnostic: it must never change the run's outcome.
        with contextlib.suppress(OSError, ValueError):
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(text)


# Step 4: two entries with one ordinal would be handed the same excerpt.
def _assert_unique_ordinals(plan_entries: List[Tuple[int, str, str]]) -> None:
    """Raise RuntimeError at the first ordinal that two plan entries share."""
    seen: set[int] = set()
    for entry in plan_entries:
        ordinal = entry[0]
        if ordinal in seen:
            raise RuntimeError(
                f"Duplicate milestone ordinal {ordinal} in the parsed plan. "
                "Each golden bullet needs its own number."
            )
        seen.add(ordinal)


# Step 6c: contract sections that no slice and no gate accounts for.
_GATE_SECTIONS_RE = re.compile(r"^\*\*Gate sections:\*\*[ \t]*(\S.*)$", re.MULTILINE)


def _dark_sections(
    scope_map: Dict[int, List[str]], contract_text: str, golden_text: str
) -> List[str]:
    """Return the sorted ids of the contract headings that are in no slice and no gate.

    A listed section covers its ancestors and descendants. A gate covers itself and
    its descendants only.
    """
    listed = {_normalize_section_id(token) for tokens in scope_map.values() for token in tokens}
    gate_line = _GATE_SECTIONS_RE.search(_mask_code(golden_text))
    gates = _parse_section_list(gate_line.group(1)) if gate_line else []
    headings = {match.group(2) for match in _CONTRACT_HEADING_RE.finditer(_mask_code(contract_text))}

    def accounted(heading: str) -> bool:
        return any(
            heading == section
            or heading.startswith(f"{section}.")
            or section.startswith(f"{heading}.")
            for section in listed
        ) or any(heading == gate or heading.startswith(f"{gate}.") for gate in gates)

    return sorted(heading for heading in headings if not accounted(heading))


# Phase 2: the synthesis index and the milestone heading.
_INDEX_HEADER = (
    "| N | title | model | prompt bytes | excerpt bytes | sections in slice |\n"
    "|---|---|---|---|---|---|"
)
_INDEX_ROW_RE = re.compile(r"^\| (\d+) \|")
# Keeps a letter suffix, which `_CONTRACT_HEADING_RE` drops.
_MANIFEST_HEADING_RE = re.compile(r"^#{2,4}\s+(\d+(?:\.\d+)*[a-z]?)", re.MULTILINE)
_GENERATED_HEADING_RE = re.compile(r"^###\s+Milestone\b[^\n:]*:?", re.MULTILINE)
# A directive-local label (`M1 - ` or `(M6)`) that would contradict the file's number.
_LOCAL_LABEL_LEAD_RE = re.compile(
    r"^[ \t]*M\d+(?:[ \t]+" "[-\N{EN DASH}\N{EM DASH}]" r"|:)[ \t]+(?=\S)"
)
_LOCAL_LABEL_TAIL_RE = re.compile(r"(?<=\S)[ \t]*\(M\d+\)[ \t]*$")


def _strip_local_label(content: str) -> str:
    """Return `content` with no local label in the title of its first milestone heading.

    The content is returned unchanged when no title would be left.
    """
    heading = _GENERATED_HEADING_RE.search(content)
    if heading is None:
        return content
    start = heading.end()
    newline = content.find("\n", start)
    end = len(content) if newline < 0 else newline
    title = _LOCAL_LABEL_LEAD_RE.sub(" ", content[start:end], count=1)
    title = _LOCAL_LABEL_TAIL_RE.sub("", title, count=1)
    if not title.strip():
        return content
    return content[:start] + title + content[end:]


class _NoRetryError(RuntimeError):
    """A deterministic capacity failure that another attempt cannot cure."""


class LSEAgent:
    """The Lead Systems Engineer: the one LLM agent the framework runs."""

    def __init__(self, llm_config: Dict[str, Any] | None = None) -> None:
        # `llm_config` is reserved and currently unused (amendment #100).
        self._model = get_default_gemini_model()
        self._llm = llm_factory.create_llm_client(
            provider=_PROVIDER, model=self._model, max_output_tokens=_MAX_OUTPUT_TOKENS
        )
        self._persona = _load_lse_persona()

    def _directive_path(self, state: GraphState) -> Path:
        return Path(state["metadata"]["directive_path"])

    def _sidecar(self, directive_path: Path, suffix: str) -> Path:
        return directive_path.parent / (directive_path.stem + suffix)

    async def _generate_plan(self, state: GraphState) -> str:
        """Ask the model for a brief numbered milestone list for the directive."""
        human_content = (
            f"# Directive Content\n\n{state['directive']}\n\n"
            f"# Supplementary Context\n\n{_PLANNING_FORMAT_OVERRIDE}\n\n"
            "# Output Instructions\n\n"
            "List each milestone as: N. **MN - Title**: Brief description of scope."
        )
        logger.info("Generating milestone plan in planning mode.")
        result = await self._llm.generate(self._persona, human_content)
        return result.text

    async def _derive_stage65_sidecars(self, state: GraphState) -> Tuple[str, str, str]:
        """Return `(contract_text, golden_text, plan_text)` for the directive.

        The plan comes from the first tier that applies: (3) the golden sidecar,
        (4) the Golden Path embedded in the directive, (5) the model.
        """
        # The directive is markdown content, never a path.
        directive = state["directive"]
        directive_path = Path(state.get("metadata", {}).get("directive_path", ""))
        # An empty path has no name, so `with_suffix` raises ValueError here.
        contract_path = directive_path.with_suffix(".contract.md")
        golden_path_file = directive_path.with_suffix(".golden.md")

        contract_text = ""
        if contract_path.exists():
            contract_text = contract_path.read_text(encoding="utf-8")
            logger.info("Stage 6.5: loaded contract sidecar %s.", contract_path)

        if _SD_CLASS_RE.match(directive_path.stem) and not golden_path_file.exists():
            raise RuntimeError(
                f"SD-class directive has no golden sidecar {directive_path.stem}.golden.md; "
                "it is written at the Framework Architect close packet."
            )

        if golden_path_file.exists():
            golden_text = golden_path_file.read_text(encoding="utf-8")
            logger.info("Stage 6.5 Tier 3: routing on golden path sidecar %s.", golden_path_file)
            return contract_text, golden_text, golden_text

        plan_text = _extract_golden_path(directive)
        if plan_text:
            logger.info(
                "Stage 6.5 Tier 4: routing on the embedded Golden Path in %s.", directive_path.name
            )
            return contract_text, "", plan_text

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
        """Return `(system, human_content)` for one milestone; no I/O, no model call."""
        clean_plan = _strip_produces_tags(plan_text)
        clean_contract = _strip_produces_tags(contract_excerpt)

        context = (
            f"Milestone Number: {milestone_num}\n"
            f"Milestone Title: {title}\n"
            f"Milestone Description: {description}\n"
        )
        if clean_contract:
            context += (
                "\n## Contract\n\n"
                "In-scope Contract Excerpt \N{EM DASH} the authoritative source for every "
                "prescription below:\n\n"
                "```markdown\n"
                f"{clean_contract}\n"
                "```\n\n"
                f"{_PRECEDENCE_RULE}\n"
            )
        human_content = (
            "# Directive Content\n\n"
            f"{clean_plan}\n\n"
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
        plan_entries: List[Tuple[int, str, str]] | None,
        contract_text: str,
        golden_text: str,
    ) -> Dict[int, List[str]]:
        """Return the in-scope contract section ids of each mapped golden bullet.

        Keys are the golden's own bullet ordinals. Each list holds the global
        sections, then the bullet's covered sections. Raises RuntimeError when the
        golden has coverage maps but no global-sections header.
        """
        if not contract_text.strip():
            return {}

        # A map, header or numbered line inside code is an example, not structure.
        golden = _mask_code(golden_text)
        if _COVERAGE_MAP_RE.search(golden) is None:
            logger.warning(
                "Stage 6.5: a contract is present but the golden path carries no "
                "'(Covers Contract ...)' coverage maps; falling back to the pre-Stage-6.5 "
                "shape and injecting no contract excerpt. An unscoped whole-contract blob "
                "is not a substitute for a scoped one \N{EM DASH} add coverage maps to the "
                "golden path to enable scoping."
            )
            return {}

        header = _GLOBAL_SECTIONS_RE.search(golden)
        if header is None:
            raise RuntimeError(
                "Stage 6.5: the golden path carries coverage maps but no "
                "'**Global sections:**' header with its payload on the same line, "
                "outside code."
            )
        global_sections = list(dict.fromkeys(_parse_section_list(header.group(1))))

        covered: Dict[int, List[str]] = {}
        ordinal = None
        for line in golden.split("\n"):
            bullet = _GOLDEN_BULLET_RE.match(line)
            if bullet is not None:
                ordinal = int(bullet.group(1))
            if ordinal is None:
                continue
            for coverage in _COVERAGE_MAP_RE.finditer(line):
                sections = _parse_section_list(coverage.group(1))
                covered.setdefault(ordinal, []).extend(sections)

        scope_map = {
            number: list(dict.fromkeys(global_sections + sections))
            for number, sections in covered.items()
        }

        uncovered = [
            entry[0]
            for entry in plan_entries or []
            if isinstance(entry, (list, tuple))
            and entry
            and isinstance(entry[0], int)
            and entry[0] not in scope_map
        ]
        if uncovered:
            logger.debug(
                "Stage 6.5: plan entries %s carry no coverage map and are generated from "
                "plan context alone.",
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
        """Return each mapped ordinal's excerpt of `contract_text`.

        An excerpt holds the listed sections with their sub-sections, plus the intro of
        each ancestor section; all other text is left out. Raises RuntimeError when a
        listed token matches no contract heading.
        """
        # Masking keeps offsets, so these matches index into the original text.
        headings = list(_CONTRACT_HEADING_RE.finditer(_mask_code(contract_text)))
        heading_index: Dict[str, List[re.Match[str]]] = {}
        for match in headings:
            heading_index.setdefault(match.group(2), []).append(match)

        def span_from(heading: re.Match[str], boundary_level: int) -> Tuple[int, int]:
            """Span to the next numbered heading of `boundary_level` or shallower."""
            end = next(
                (
                    other.start()
                    for other in headings
                    if other.start() > heading.start() and len(other.group(1)) <= boundary_level
                ),
                len(contract_text),
            )
            return heading.start(), end

        excerpts: Dict[int, str] = {}
        for ordinal, tokens in scope_map.items():
            spans = []
            for token in tokens:
                section_id = _normalize_section_id(token)
                if section_id not in heading_index:
                    raise RuntimeError(
                        f"Stage 6.5: milestone {ordinal} lists section {token!r}, "
                        "which matches no contract heading."
                    )
                spans.extend(
                    span_from(heading, len(heading.group(1)))
                    for heading in heading_index[section_id]
                )
                parts = section_id.split(".")
                for depth in range(1, len(parts)):
                    spans.extend(
                        span_from(heading, _DEEPEST_HEADING_LEVEL)
                        for heading in heading_index.get(".".join(parts[:depth]), [])
                    )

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
            "Stage 6.5: sliced %d scoped contract excerpt(s) from a %d-heading contract.",
            len(excerpts),
            len(headings),
        )
        return excerpts

    def _finalize_plan(
        self,
        plan_entries: List[Tuple[int, str, str]],
        plan_text: str,
        project_context: str,
        directive_path: str | Path,
    ) -> int:
        """Renumber `plan_entries` in place, save the plan and return the starting number.

        The plan file holds `plan_text` as given, with its original numbering. Raises
        RuntimeError, before touching the filesystem, when there are no entries.
        """
        if not plan_entries:
            raise RuntimeError(
                "Milestone plan parsing produced zero entries. Plan text may not match "
                f"expected format. Raw plan text: {plan_text[:500]}"
            )

        milestones_dir = Path(project_context) / ".ai" / "milestones"
        milestones_dir.mkdir(parents=True, exist_ok=True)
        # Names only: a directory or a dangling symlink still takes its number.
        matches = (_MILESTONE_FILENAME_RE.fullmatch(entry.name) for entry in milestones_dir.iterdir())
        existing_nums = [int(match.group(1)) for match in matches if match]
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

    def _raise_if_output_budget_exhausted(
        self, milestone_num: int, result: llm_factory.LLMResult
    ) -> None:
        """Raise _NoRetryError when the model stopped at the output token ceiling."""
        if result.finish_reason is None:
            return None
        finish_reason = result.finish_reason.upper()
        if finish_reason not in ("MAX_TOKENS", "LENGTH"):
            return None

        out = result.output_tokens
        reasoning = result.reasoning_tokens
        raise _NoRetryError(
            f"Milestone {milestone_num} generation exhausted the output budget "
            f"(finish_reason={finish_reason}): {out} output tokens = {reasoning} reasoning + "
            f"{out - reasoning} content, against max_output_tokens={_MAX_OUTPUT_TOKENS}"
        )

    def _raise_if_milestone_incomplete(self, milestone_num: int, content: str) -> None:
        """Raise RuntimeError naming every sign that `content` is not a whole milestone."""
        problems = []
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

    async def _generate_with_retry(self, prompt: Tuple[str, str], milestone_num: int) -> str:
        """Return one validated milestone body for `(system, human_content)`.

        Incomplete content and transport failures are retried; an exhausted output
        budget raises _NoRetryError at once. Writes no files.
        """
        last_error: Optional[BaseException] = None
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
        """Return the unresolved file paths of this run's milestone window."""
        return [
            Path(project_context) / ".ai" / "milestones" / f"MILESTONE_{starting_number + i}.md"
            for i in range(len(plan_entries))
        ]

    def _warn_strip_casualties(self, plan_text: str, contract_text: str) -> None:
        """Warn once per regex literal and code-span line that the tag strip alters."""
        seen_literals: set[str] = set()
        seen_lines: set[str] = set()
        for text in (plan_text, contract_text):
            for literal in _strip_casualties(text):
                if literal not in seen_literals:
                    seen_literals.add(literal)
                    logger.warning(
                        "The @produces strip alters a regex literal before the planner sees it "
                        "(write it as two adjacent literals): %s",
                        literal,
                    )
            for line in _span_casualties(text):
                if line not in seen_lines:
                    seen_lines.add(line)
                    logger.warning(
                        "The @produces strip alters a code span before the planner sees it "
                        "(keep the tag outside the span, or split the marker into two adjacent "
                        "literals): %s",
                        line,
                    )

    def _warn_absence_prescriptions(
        self, plan_entries: list, starting_number: int, project_context: str
    ) -> None:
        """Warn on each synthesized line that could leave a later milestone's tests red."""
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for number, path in enumerate(paths, start=starting_number):
            if not path.exists():
                continue
            text = _read_for_sweep(path)
            if text is None:
                continue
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

    def _append_carries(
        self, carried: dict, plan_entries: list, starting_number: int, project_context: str
    ) -> int:
        """Append the carried section to each milestone file and return how many got it.

        `carried` is keyed by plan position. Any failure removes the whole window of
        files before it is re-raised.
        """
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        appended = 0
        try:
            for index, path in enumerate(paths):
                if not carried.get(index) or not path.exists():
                    continue
                content = path.read_text(encoding="utf-8").rstrip("\n")
                path.write_text(
                    f"{content}\n\n{_CARRY_HEADING}\n\n{_CARRY_PREAMBLE}\n\n{carried[index]}\n",
                    encoding="utf-8",
                )
                appended += 1
        except BaseException:
            for path in paths:
                with contextlib.suppress(OSError):
                    path.unlink()
            raise

        if appended:
            logger.info(
                "Appended the directive's own text to %d milestone file(s) under '%s'.",
                appended,
                _CARRY_HEADING,
            )
        return appended

    def _warn_negated_phrases(
        self, plan_entries: list, starting_number: int, project_context: str, excerpts: dict
    ) -> Dict[int, List[int]]:
        """Warn where a milestone states a negated directive phrase without its negation.

        Returns the flagged line numbers by plan position.
        """
        flagged: Dict[int, List[int]] = {}
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for index, path in enumerate(paths):
            if not path.exists():
                continue
            text = _read_whole_for_sweep(path)
            if text is None:
                continue
            for line, phrase in _unnegated_phrases(text, excerpts.get(index, "")):
                logger.warning(
                    "Milestone %d states un-negated a phrase its directive text states only "
                    "after NOT, NEVER or (not (check the line keeps the directive's polarity): "
                    "line %d: %s",
                    starting_number + index,
                    line,
                    phrase,
                )
                flagged.setdefault(index, []).append(line)
        return flagged

    async def _generate_milestone(
        self,
        milestone_num: int,
        title: str,
        description: str,
        plan_text: str,
        contract_excerpt: str = "",
    ) -> Tuple[int, str]:
        """Render one milestone's prompt and return `(milestone_num, content)`."""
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
        """Save what the model is about to receive under `.ai/synthesis/`.

        `excerpts` is keyed by plan position. `INDEX.md` accumulates over plan runs:
        a row replaces an earlier one with the same milestone number.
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

        for index, entry in enumerate(plan_entries):
            number = starting_number + index
            title, description = entry[1], entry[2]
            excerpt = excerpts.get(index, "")
            _, human_content = self._render_milestone_prompt(
                number, title, description, plan_text, contract_excerpt=excerpt
            )
            prompt_path = archive_dir / f"MILESTONE_{number}.prompt.md"
            prompt_path.write_text(human_content, encoding="utf-8")

            sections = dict.fromkeys(_MANIFEST_HEADING_RE.findall(_mask_code(excerpt)))
            manifest = ", ".join(sections) or "\N{EM DASH}"
            rows[number] = (
                f"| {number} | {title} | {self._model} | "
                f"{len(human_content.encode('utf-8')):,} | {len(excerpt.encode('utf-8')):,} | "
                f"{manifest} |"
            )

        table = "\n".join([_INDEX_HEADER, *(rows[number] for number in sorted(rows))])
        index_path.write_text(f"{table}\n", encoding="utf-8")
        logger.info(
            "LSE synthesis inputs archived: %d prompts \N{RIGHTWARDS ARROW} %s",
            len(plan_entries),
            str(archive_dir),
        )

    def _write_milestone(self, num: int, content: str, project_context: str | Path) -> Path:
        """Stamp `num` on the milestone's heading, write the file and return its path."""
        stamped, count = _GENERATED_HEADING_RE.subn(f"### Milestone {num}:", content, count=1)
        if count:
            content = _strip_local_label(stamped)
        else:
            logger.warning("No '### Milestone' heading found to normalize in milestone %d", num)

        milestones_dir = Path(project_context) / ".ai" / "milestones"
        milestones_dir.mkdir(parents=True, exist_ok=True)
        path = milestones_dir / f"MILESTONE_{num}.md"
        path.write_text(content, encoding="utf-8")
        return path

    async def _run_phase2_generation(
        self,
        plan_entries: list,
        plan_text: str,
        excerpts: dict,
        starting_number: int,
        project_context: str | Path,
    ) -> list:
        """Generate every milestone in parallel, then write them all or none.

        The inputs are archived first and are kept when the run fails.
        """
        self._archive_lse_inputs(
            plan_entries, plan_text, excerpts, starting_number, project_context
        )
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

            missing_list = []
            errors = []
            for index, result in enumerate(results):
                if isinstance(result, tuple) and len(result) == 2:
                    continue
                missing_list.append(starting_number + index)
                if isinstance(result, BaseException):
                    errors.append(f"{type(result).__name__}: {result}")
                else:
                    errors.append(f"invalid result shape: {result!r}")
            if missing_list:
                raise RuntimeError(
                    f"Incomplete milestone generation: "
                    f"{len(plan_entries) - len(missing_list)}/{len(plan_entries)} succeeded. "
                    f"Missing milestones: {missing_list}. Errors: {errors}"
                )

            # The file number comes from the plan position, never from the result.
            for index, (_, content) in enumerate(results):
                self._write_milestone(starting_number + index, content, project_context)
        except BaseException:
            for path in self._run_milestone_paths(plan_entries, starting_number, project_context):
                with contextlib.suppress(OSError):
                    path.unlink()
            raise
        return results

    def _check_phase2_results(
        self,
        results: list,
        plan_entries: list,
        starting_number: int,
        project_context: str | Path,
    ) -> None:
        """Check on disk that every planned milestone file exists.

        When one is missing, remove the run's files and raise RuntimeError naming it.
        """
        milestones_dir = Path(project_context) / ".ai" / "milestones"
        matches = (
            _MILESTONE_FILENAME_RE.fullmatch(path.name)
            for path in milestones_dir.glob("MILESTONE_*.md")
        )
        expected = {starting_number + index for index in range(len(plan_entries))}
        realized = {int(match.group(1)) for match in matches if match} & expected
        if realized != expected:
            for path in self._run_milestone_paths(plan_entries, starting_number, project_context):
                with contextlib.suppress(OSError):
                    path.unlink()
            raise RuntimeError(f"Missing expected milestone files: {expected - realized}")

    async def execute(self, state: GraphState) -> Dict[str, Any]:
        """Plan the directive and write its milestone files, all of them or none.

        Returns the agent's name and the absolute paths of the files; `state` is
        not changed.
        """
        for key in ("directive", "project_context"):
            if not state.get(key):
                raise ValueError(
                    f"LSEAgent.execute requires state['{key}'] to be present and non-empty."
                )
        project_context = state["project_context"]
        directive_path = self._directive_path(state)

        record = _WarningsRecord(project_context, directive_path.name)
        logger.addFilter(record)
        try:
            contract_text, golden_text, plan_text = await self._derive_stage65_sidecars(state)

            plan_entries = _parse_plan(plan_text)
            # Must stay ahead of `_finalize_plan`, which makes every ordinal unique.
            _assert_unique_ordinals(plan_entries)

            scope_map = self._compute_scope_map(plan_entries, contract_text, golden_text)
            excerpts = self._slice_to_excerpts(scope_map, contract_text)
            # Golden ordinal to plan position, while the entries still hold the ordinals.
            excerpts = {
                index: excerpts.get(entry[0], "") for index, entry in enumerate(plan_entries)
            }

            if scope_map:
                dark_sections = _dark_sections(scope_map, contract_text, golden_text)
                if dark_sections:
                    logger.warning(
                        "contract sections in no milestone slice: %s \N{EM DASH} prescription "
                        "the LSE will never see",
                        dark_sections,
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

        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        return {
            "agent_name": "lead_systems_engineer",
            "milestones_content": [str(path.resolve()) for path in paths],
        }

    def _warn_contradicted_signatures(
        self, plan_entries: list, starting_number: int, project_context: str, contract_text: str
    ) -> Dict[int, List[int]]:
        """Warn where a milestone gives a name a return type the directive text never does.

        Returns the flagged line numbers by plan position.
        """
        flagged: Dict[int, List[int]] = {}
        paths = self._run_milestone_paths(plan_entries, starting_number, project_context)
        for index, path in enumerate(paths):
            if not path.exists():
                continue
            text = _read_whole_for_sweep(path)
            if text is None:
                continue
            for line, name, annotation, stated in _contradicted_signatures(text, contract_text):
                logger.warning(
                    "Milestone %d gives %s a return type the directive text never states for it "
                    "(it states %s): line %d: -> %s",
                    starting_number + index,
                    name,
                    " or ".join(stated),
                    line,
                    annotation,
                )
                flagged.setdefault(index, []).append(line)
        return flagged
