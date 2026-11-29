# Framework Discipline

Rules whose subject is the framework itself: how directives, code and personas change together.
Readers are the Framework Architect and the Adversarial Reviewer. No code reads this file, and no
build prompt includes it. Section numbers are stable anchors that directives and personas cite;
gaps are retired sections.

---

## 1. Lockstep

### 1.3 Code ↔ Spec Lockstep (Spec-First Discipline)

**Rule.** Any parent-side change to `modules/`, the surface synthesis regenerates, **MUST** carry,
in the same commit or the next one, EITHER (a) the directive amendment that would regenerate it,
OR (b) a row in the ledger's §1.3 remediation table naming the change and the directive most likely
to govern it. A `modules/` commit with neither is an **orphan**. `blueprints/` and `scaffold/` are
parent-authored and replicated whole, so a change there needs no amendment or leaf; a change that
alters agent behaviour is explained in its commit.

**Why.** The spec is canonical and the code is regenerated from it, so a change living only in code
is lost at the next reconstruction. It is inherited by the next target through scaffolding, then
silently undone when the planner re-synthesizes milestones from the unchanged directive.

**The amendment existing is not the amendment working: cite the ledger.** An amendment is a claim,
not a proof, because synthesis is non-deterministic. A change that edits the regenerable artifact,
tightens the directive in lockstep and defers the fixed-point rebuild (an agile leaf) MUST be
recorded in `.ai/AGILE_LEAF_LEDGER.md` and cite it in its commit body. Keep **one ledger per repo,
tracking that repo's own commits**; never record one repo's debt in another's ledger. Never cite a
task number or other instance-bound state: release-gating state must survive an agent-instance
handoff.

**Not in scope:** tooling no directive produces, such as the operator console. It is carried, not
regenerated.

---

## 2. Rule Lifecycle

### 2.2 Retirement Audit

**Rule.** At each promotion, or when a review asks, the FA audits the rule-bearing files (personas,
`CLAUDE.md`, `blueprints/`). For each rule:

1. When did its triggering condition last appear?
2. Has the framework structurally removed that condition, for example by deleting the surface it
   guarded?
3. Does the rule still catch future cases, and does anyone read it?

A rule retires when its condition is structurally gone, or when it has not fired on a real case
across recent generations. A rule that fires repeatedly is not retirable.

**Notation: delete the rule; the commit carries the reasoning.** The retiring commit states what
was removed, why, and what supersedes it. Route any architectural knowledge to the owning
`.architect.md`. Leave no tombstone in the live file: no archived section, no RETIRED-IN-PLACE
marker, no "formerly X" note.

---

## 3. Meta-Process Rules

### 3.3 Every SD Directive Ships a Golden

Every `SD_<n>` directive ships with its `.golden.md` (milestone structure and must-carries),
authored by the FA. `plan.py` refuses an `SD_<n>` directive without one. A directive without one
would otherwise fall to the planner's agile tiers, where the model invents the milestone
structure. That is not a production path. The FA persona carries the golden-authoring mandate.

### 3.6 Regressions Only a Live Gate Can Catch

Unit tests and QA mock the live boundary, so three regression classes are invisible to them:

1. **Live-LLM literal interpretation.** A model or LLM-backed CLI reads a prompt template
   literally, differently from the mock. (cde-38-12: a dropped qualifier made Claude Code refuse
   every tool and exit 0 with nothing written, while 50 mocked tests passed.)
2. **Subprocess divergence.** Mocked tests verify the call's shape; the real subprocess (docker,
   git, the Claude CLI, the Foreman) interprets the command differently.
3. **Environment drift.** Tests inject configuration; the live system reads the real environment
   (a hardcoded fallback shadowed `workflow.yaml`).

Each directive's §7.2 gate exercises its surfaces in these classes live, asserting the observable
artifact, side effect or resolved value; the IE persona carries that coverage rule. The AR checks
gate coverage against these classes. §3.12 Rule 3 is the directive-side twin, and the coding
persona's fourth base-case test is the implementer-side twin.

### 3.9 Retiring a Feature

Retirement needs its own sweep. A directive that still prescribes a retired surface makes the
planner prescribe it and the coding agent rebuild it.

- **Phase A, code.** Remove the surface, its tests and its in-code consumers; the suite passes.
- **Phase B, directives.** Grep every file of every directive (front door, contract, golden,
  architect) for the surface. Remove or rewrite each prescription in the contract and the golden;
  the golden is what reaches every milestone. Record the retirement, and any retired `@produces`
  tag, in the directive's `.architect.md`, never in the contract. Phase B lands with Phase A, or
  before the next plan of each affected directive.
- **Phase C, before each `plan.py` run.** Grep the directive for surfaces retired since it was
  last planned. Grep the retired NAME in prose and the count words around it ("three phases",
  "fourth"), not only the symbols. #220 and #233 each renamed a protocol and left a REQUIRED test
  asserting the old name. If anything turns up, apply Phase B before planning.

### 3.12 Disposition Rules

**Rule 1: pin the interface with the behaviour.** A behaviour amendment that adds a method,
parameter, branch, enum member or out-parameter MUST, in the same amendment, update the interface
pin: the signature block, any enumeration of mutually pinned calls *and its count word*, and the
payload, return or out-parameter contract. Enumerate every write-site of an out-parameter, not the
parameter alone. A count-word bump obligates pinning the new member.

**Rule 2: a fix closed in the contract after the build is re-applied to the new parent.** The
promoted parent's code is the build's, which predates any contract-only disposition made after it.
At promotion, re-apply each such fix to the new parent's code as its first amendment and record it
in the ledger. Otherwise the parent carries the defect for a generation while every record shows it
closed.

**Rule 3: a fix that lands only in §4 has no detector.** Milestone-level test prescriptions are
re-synthesized every build and can soften; §7.1 and §7.2 are carried by the contract and cannot. A
behaviour, recovery or checkpoint fix whose only detectors are milestone-level tests MUST also add
or point to a directive-level acceptance criterion: a §7.1 QA assertion (mocked is acceptable
there) and, where the surface is in a §3.6 class, a §7.2 gate step that exercises the live
boundary.

**Standing detectors.** `delta eval anchors` scores whether each tagged prescription's literals
reach their milestones. `scripts/check_retrospective_integrity.py` checks for one intact
retrospective entry per milestone commit; run it before the AR's Mode-2 pass.

### 3.13 When a Pre-Review Is Done

The Adversarial Reviewer has no "clean" state: when it exhausts a problem set it climbs a level
rather than passing. Deciding when a pre-review is done is therefore the Operator's or the FA's
call, never the AR's. A plan is ready to build when both hold:

1. **The seam and prescription layers have converged.** The mechanical probes (cross-milestone
   signature divergence, count-word and arity checks, elision and hedge scans) come back empty for a
   full round, and prior dispositions re-verify against a fresh plan.
2. **The findings have moved from target defects to framework meta-gaps**, especially gaps that
   are already known or designed.

A plan short of both is ready to build once it is hand-edited: no finding that could ship silently
or fail the parent suite is left open, and every finding is classified and dispositioned by where
its cause lies. The rounds record (`PLAN_WARNINGS_<build>.md`) is where recurrence is read.

| the finding | disposition |
|---|---|
| **Directive-caused:** it appears in two plans, or the directive's own text admits it (a contradiction, a REQUIRED test or proscription stated only in the contract, an unpinned literal a test consumes) | hand-edit it, and amend the directive |
| **Variance:** a first appearance with no directive cause | hand-edit it and record it; no amendment |
| **Engine-side:** stated in the golden as a REQUIRED property, and dropped in two plans anyway | hand-edit it; do NOT reword it again; record it as a case for a planner change that carries it mechanically |

A plan is a sample. A re-plan with no amendment redraws about the same number of drops in other
places, so it tests nothing. Re-plan to test an amendment, and only when the result is needed
before the build: when the hand-edits already carry every fix into the plan, the next plan tests the
amendments. Re-planning past readiness is encouraged while each round carries an amendment that
changes what the planner receives: a re-plan costs minutes, a build hours. Only the fixed-point build
answers whether the parent reproduces itself. **The directives have converged** when a plan's
findings are all variance.

**Negation:** do NOT treat "the AR still returns findings" as not ready; do NOT require a green
pre-review; do NOT re-plan without an amendment; do NOT hand-edit a directive-caused finding without
amending; do NOT keep rewording an engine-side one.

### 3.14 Divergence Disposition — the parent is a review-time oracle, not a pin by default

**Status:** Provisional (amendment #253, 2026-09-26; operator direction after the cde-42-9 pre-review). Empirical basis: amendments #235–#252, where "pin the parent's form wherever build and parent diverge" became a close-packet habit with no gradation and began pinning wording nobody consumes.

**The invariant.** The child never reads the parent. The planner reads only the directives, and the coding agent only its milestone spec (the bounding box). The parent's code enters at exactly one point: **review** — the AR's Mode-1 and Mode-2 passes and the FA's promotion preconditions 4–5 compare the plan or the build against it. Whatever that comparison finds returns ONLY through the directives (or, for one cycle, a target hand-edit). The one other place the parent touches a child is as the running tool: the parent's planner plans the child, and #250 F-1 showed that tool can damage the child's input.

**Why a parent fallback exists at all.** The child's own suite and gates verify the child against its own spec. They cannot see where that spec was silent. The parent comparison is the fallback that shows where the directives failed to transmit something that matters. It is a detector of directive silence, not a demand that the child be a copy.

**Grade every divergence before dispositioning it:**

| kind | what it covers | disposition |
|---|---|---|
| **1 — Literal** | anything another component parses or consumes: a regex that reads input, a signature, a file/state/event format, an exit code, a string a tool matches | pin the parent's form in the directive |
| **2 — Property** | behaviour that matters where the wording does not: a prompt's required clauses, an error that must name its file, a log line that must carry a field, an ordering | state the property, leave the wording free; the parent's text may be quoted as a reference, marked non-binding |
| **3 — Free** | private helper and test names, prose, display formatting, log wording nobody parses, `10` vs `10.0` | allowed drift — an observation, NOT a finding; no amendment |
| **4 — Child is better** | the build's choice beats the parent's | adopt it upward: amend the parent's directive and code, pinning interfaces per §3.12 Rule 1; the child's form becomes the pin |

**Before demoting a literal to kind 2 or 3, look for the tools that match on it** (amendment #254 — cde-42-9 AR Mode-2 B-2). A consumer is not always another module: the §7.2 gate harnesses, `scripts/`, stubs and the console match on strings too. `grep` the literal across the directives' §7.2 sections, `scripts/` and the gate reports. #253 demoted the Phase-2 prompt's template to a non-binding reference without that search. The step-17 gate stub matched the template's opening line (`Finalize your work`), cde-42-9 wrote a different opening, and the stub never fired. When a tool matches the string, the string is kind 1 — or, better, repoint the tool at a clause that is already pinned.

**Consequences.** The AR grades kind-3 divergences as observations. The RC bar counts only unresolved kinds 1 and 2. The FA's parent-vs-build diffs (preconditions 4–5) are triage lists, not defect lists. "The parent's test, by name" in a golden is a carry aid (kind 3) unless the name itself is consumed.

**Evolution.** After promotion the child IS the parent: its suite and gates are its verification, and the drift between generations is exactly what the agile-leaf ledger records. Improvements accumulate as leaves on the parent, and kind 4 is how a child's improvement becomes one.

**Negation.** Do NOT pin by default. Do NOT quote a parent string as binding when only its presence or meaning matters. Do NOT file a kind-3 divergence as a finding, and do NOT let one block a release candidate.

### 3.15 Milestone Edge Types — where a split may cut

Every relationship between two milestones that touch the same code is exactly one of four types,
and the type alone decides whether the two can be built in parallel. A *runtime* dependency (one
method calls another) is not a serial *build* dependency: the caller mocks the callee, both build
from the same baseline, and the method-level merge unions them.

| # | Edge type | Example | Build relationship |
|---|-----------|---------|--------------------|
| 1 | **Value seam** — data passed by value between methods | one milestone consumes another's `scope_map`; `_generate_with_retry` returns `content` | **Parallel.** Pin the value's shape; each side builds independently. |
| 2 | **Pinned call seam** — a caller invokes a callee across a pinned signature | `execute() → _compute_scope_map`; the `_generate_milestone` composer `→ _generate_with_retry` primitive | **Parallel.** The caller mocks the callee in its tests; the merge unions the two methods. |
| 3 | **Within-method co-write** — two milestones write statements into one method body | two milestones both editing `execute()` | **Serial floor.** No mechanical merge unions two authors' statements. Fix: move the split to a method boundary. |
| 4 | **Cross-cutting weave** — a concern threaded around a call *inside* a method | generation guards woven around `ainvoke` inside one method | **Serial floor.** The concern has no method to live in. Fix: extract the primitive the concern needs, so the edge becomes type 2. |

**Rules for directive authors:**
- Record every type-1 and type-2 edge in a **Pinned Interface** block (caller, callee, exact
  signature, "mocked in tests"), and give a section with several edges a **Parallelizability map**
  that lists them by type, so its floor count is visible at a glance.
- Cut milestone splits on method or file boundaries. A within-method split is a deliberate purchase
  of a serial edge, and must be stated as one.
- Types 3 and 4 are removable: a type-3 floor by moving the seam, a type-4 floor by introducing
  one. A directive is fully parallel-buildable when every edge in it is type 1 or 2.
- **The taxonomy covers the public surface only.** Private helpers shared by a class spread over
  many milestones (a path helper, a module regex) are a fifth, unpinned edge class: each milestone
  invents its own in its Bounding-Box silence, and they collide on merge once enough milestones
  share the class. "Every public edge is type 1 or 2" is necessary but not sufficient. Pin a
  shared private helper in the directive, or keep it inside one milestone.
