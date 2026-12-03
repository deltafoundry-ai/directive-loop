# `@produces` / `@incident`: the tag convention

Authoring rules for the two tags in directive contracts. The Framework Architect applies them when
writing or amending a directive, and the Adversarial Reviewer checks them. No engine-run agent reads
this file. Cross-component facts are a separate layer, `blueprints/contracts/INTERFACE_CONTRACTS.md`.

## `@produces`: the carry index

- **A `§4` prescription carries `@produces: SD-NN/<symbol>`** to mark it load-bearing enough that
  its survival through synthesis is measured. `SD-NN` is the prescription's **own** directive. The
  tag labels the prescription; it is not a pointer to another directive.
- **The tag's work is done in the directive.** `deltactl eval anchors` reads it from the contract,
  routes the prescription through the golden's coverage map to the milestone(s) that should
  receive it, and scores whether the prescription's distinctive *literals* arrived.
- **Measure the literals, never the tag.** The tag is not delivered to the LSE and is not expected
  in a milestone. Tag survival measures nothing: carry is decided per contract section, so a tag
  rides its region rather than steering it.
- **Name a retired tag in the architect sidecar, never in the contract.** `deltactl eval anchors`
  reads any `@produces:` line in a contract as a use, so a retirement note carrying one
  re-introduces the orphan it retires.

## `@incident`

`@incident: <build-id> <directive-id>` names where the problem a prescription closes was first
observed, such as `@incident: cde-36-4 SD-03`. It is forensic linkage for a human reader;
nothing reads it mechanically.

## No code-level tags

Never prescribe a tag in source, a docstring or a test. A tag there has no reader and cannot help
the coding agent. Where a prescription needs verifying, prescribe a test that exercises the
behaviour. The coding persona tells the agent that tags are annotations, not implementation
requirements. The parent's older code tags are inert and left in place.

## Cross-milestone dependencies: name the surface, not the number

A cross-milestone dependency MUST reference the `@produces` surface it depends on, never a bare
milestone number `M<n>`. This covers any constraint that makes one milestone depend on another's
output: "consume the helper M18 built", "the class M10 created; do NOT re-author", "preserve all
keys from M21–M23". If the number is wrong, the build depends on, re-authors or preserves the
wrong milestone's output.

Milestone numbers are volatile: a split or merge renumbers every milestone after it, and shifts a
directive's local ordinals too. The surface is stable.

```
"do NOT re-author the class M10 built"  →  "do NOT re-author `SD-03a/LSEAgent`
                                            (built earlier in this directive)"
"consume M18's discover_milestones"     →  "consume `SD-03b/foreman.discover_milestones`"
```

The rule holds for intra-directive dependencies too. A bare `M<n>` is allowed only in narrative
that bears no load, and there it is anchored to a build (`cde-40-3/M9`). A bare `M<n>` in a
dependency or do-not-re-author constraint is a defect.

## Not a cross-directive pointer

`@produces` does not point from one directive to a symbol another directive owns, and no
`@consumes` token exists. A fact two directives must agree on is an entry in
`INTERFACE_CONTRACTS.md`, restated in the owning directive and kept consistent by the Restatement
Walk (`blueprints/contracts/README.md`).
