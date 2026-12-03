# blueprints/contracts/

Canonical home for **interface contracts** — cross-component facts that no
single directive owns.

---

## What Lives Here

`INTERFACE_CONTRACTS.md` — a catalogue of facts that span component
boundaries. Each fact is something one component writes and another
component reads, where the correctness of the system depends on both sides
agreeing on an exact detail.

Typical contract shapes:

- **Process signals** — an exact string one process prints that another
  process greps for (e.g., the foreman's no-milestones termination signal).
- **Interface identifiers** — method names a producer class defines that
  consumer code must call by the same name (e.g., `ThreadRepository.read()`).
- **Wire schemas** — the shape of data a writer emits that a reader must
  deserialize (e.g., flat vs. nested JSONL event structure).
- **Path and filename conventions** — where one component writes a file
  that another component expects to find it.

## What Does NOT Live Here

- **Behavior inside a single module.** That belongs in the module's
  directive (SD-XX) and the milestone specs under it.
- **Agent behavior that applies across all work.** That belongs in the
  relevant persona in `blueprints/personas/`.
- **Universal coding rules.** That belongs in the coding persona,
  `CLAUDE_CODING_AGENT.md` (its Coding Agent Protocol).
- **Speculative contracts.** Only facts that have been observed as gate
  incidents or active regression risk. The file is a postmortem catalogue,
  not a system model.

---

## When to Add an Entry

**Add an entry when EITHER:**

1. A gate incident or hindsight review identifies a bug whose root cause is
   two components disagreeing on a fact neither owns alone, AND the fix in
   code/directives would still leave the fact implicit (i.e., no single file
   would document it canonically); **OR**
2. The Framework Architect **authors** a cross-directive reference — one
   directive's prescription naming a symbol, key or literal another directive
   owns. A declared cross-reference is a concrete fact, not a prediction, and
   it is admissible before it has bitten. This is a widening of *timing*, not
   of ownership: the test below is unchanged.

**The admission test is ownership, not importance:** *does any single directive
own this fact?* If one does, it belongs in that directive — restated or not.

**Do not add an entry when:**

- The fact is fully contained in a single module's directive.
- The rule is about agent behavior across invocations (that is a persona
  concern).
- The fact is a *speculative* risk — a failure imagined rather than a
  cross-reference actually written. Speculative contracts create maintenance
  burden without proven value. (An authored cross-reference under rule 2 is
  not speculative: the reference exists in a directive.)

**One fact per entry.** If you find yourself combining two distinct facts,
split them into two contracts with sequential IDs.

## How an Entry Is Enforced

An entry is not self-enforcing. The LSE never reads this catalogue — the engine
loads exactly one `blueprints/` file, the LSE persona — so a `C-NNN` fact
reaches a milestone **only if its directive restates it**. Two checks close
that gap, and without them an entry is documentation rather than a layer:

- **The Restatement Walk**, by the Framework Architect at a directive's Stable
  transition. For each `C-NNN` whose Producer or Consumer is that directive:
  find every directive that restates the fact, and confirm each restatement
  agrees with the entry in the exact literal, key or shape, not the gist. On
  disagreement the directive is NOT Stable: reconcile the restatement with the
  entry, or amend the entry if the entry is the stale one. On drift the
  directive silently wins at synthesis, because it is the only one the LSE sees.
- **The Adversarial Reviewer** runs the same check per sprint over the
  `C-NNN`s that sprint touches. Both passes are required: the authoring pass
  records a restatement when it is made, and the review pass can only find one
  missing.

Both are performed by hand today. A mechanical form — harvest each entry's
`Fact` literals and check them in every directive that names the `C-id`, the
way `deltactl eval anchors` scores a prescription — is owed to the console and not
yet built. Until it exists, treat the walk as a discipline, not a detector.

### Who actually reads an entry

Three channels, and the LSE is not one of them:

1.  **The Framework Architect, at authoring.** Reads the entry and **restates** the
    fact into the owning directive's `§4`. This is how a `C-NNN` fact reaches
    synthesis at all — indirectly, as directive prose the LSE then carries into a
    milestone. The Restatement Walk exists because this copy can drift.
2.  **The coding agent, at implementation.** Reads the entry **directly**:
    `blueprints/` is mounted at `/app/blueprints` and replicated into every target
    by `init_project`. This is the one read outside its milestone the persona
    authorises, and only for the case where the symbol's source does not exist yet
    (the coding persona's Cross-Module Interface Verification).
3.  **The Adversarial Reviewer, at review.**

**The LSE never reads this file**, and does not need to: its job is to carry the
owning directive's prescription into the milestone, and the restatement is what it
carries. That is also why the catalogue cannot be treated as self-delivering — an
entry nobody restated and nobody read changes nothing about what gets built.

---

## Workflow Placement

Interface contracts are used at three points in the build cycle:

1. **Directive authoring (Framework Architect close packet).** When writing or revising
   a directive's `.contract.md` sidecar, check
   `INTERFACE_CONTRACTS.md` for any contract whose Producer or Consumer
   matches the directive's scope. Restate each relevant fact in the directive
   and cite its ID, since the restatement is what the LSE carries into a
   milestone.
2. **Implementation (Coding Agent).** When writing code that crosses
   component boundaries (calls a method on a class from another module,
   reads a field from a structure another module produces, emits a signal
   another process reads), consult `INTERFACE_CONTRACTS.md` for the
   contract governing that boundary. This is the coding persona's
   Cross-Module Interface Verification.
3. **Gate close (Framework Architect close packet).** When closing a gate, if the gate
   incident involved a cross-component bug, determine whether the fix needs
   a new contract entry or an update to an existing one. Add or revise the
   entry as part of the gate close, not as deferred follow-up.

---

## Entry Schema

Every entry uses this structure, verbatim:

```
### C-NNN — <Short Name>
- **Fact:** <the exact, verbatim thing the contract requires>
- **Producer:** <file path>::<symbol>
- **Consumer(s):** <file path>::<symbol> (one or more)
- **Incident:** <build id> — <one-sentence description>
- **Notes:** <optional — caveats, known inconsistencies, related bugs>
```

- **IDs are monotonically increasing** (`C-001`, `C-002`, ...). Never
  reused.
- **The Fact field must be precise.** "The foreman signals completion" is
  too vague. `print("No unprocessed milestones found. Exiting.")` to stdout
  is precise.
- **Producer/Consumer references must resolve to current code.** If a
  reference becomes stale (file renamed, symbol removed), update the entry
  or retire the contract — do not leave dangling references.

---

## Relationship to Other Artifact Classes

| Artifact | Owns |
|---|---|
| `blueprints/personas/` | Agent behavior across all invocations |
| `scaffold/` (top-level) | What a new target starts with |
| `blueprints/contracts/` (this directory) | **Cross-component facts** |
| `.ai/_directives/SD-XX.md` | Module-internal behavior |
| `.ai/milestones/` | Tactical work units |
| `.ai/RETROSPECTIVE.md` | Build history |

Interface contracts are deliberately narrow — they do not duplicate what
directives or personas already cover. When a constraint fits in more than
one place, the rule of thumb is:

- **Single module's concern?** Directive.
- **Single agent's concern?** Persona.
- **Universally applicable to coding agents?** The coding persona,
  `CLAUDE_CODING_AGENT.md`.
- **Two or more components must agree on a specific fact?** Contract.

---

## Maintenance

The file grows by addition, not revision. When an existing contract is
found to be stale (one side of the contract changed, making the entry
wrong), the correct move is:

1. Update the entry's Fact/Producer/Consumer fields to match current
   reality.
2. Append a **Notes** line recording the revision: what changed and when.
3. Do **not** rewrite the entry's ID or remove its Incident reference —
   the historical link matters for future forensics.

A contract can be retired (e.g., when one side of the boundary is deleted)
by changing its status line: replace the fields with a single `**Retired
<YYYY-MM-DD>:** <reason>` note. Retired contracts remain in the file for
history.
