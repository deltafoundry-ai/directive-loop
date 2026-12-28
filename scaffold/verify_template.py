#!/usr/bin/env python3
"""Operator Gate Verification Template — IE-on-the-Fly

This file is a TEMPLATE. The Integration Engineer persona authors a copy of
this file at sprint close, one per Strategic Directive. The authored copies
live at:

    scripts/verify_<directive_slug>.py        (target build, inside data/<build>/)

Examples:
    scripts/verify_sd01_foundation_pivot.py
    scripts/verify_sd03a_planning.py

Do NOT use this template as the canonical sprint harness. Each sprint gets a
fresh per-directive script. The operator gate runs ONLY the per-directive
script for the directive being closed.

This template carries the harness layer (docker helpers, env loading,
streaming rules, pass/fail aggregation). The gate-step bodies are authored
by IE at sprint close — see the IE-AUTHORED section below.

For protocol context (when IE is invoked, what inputs IE consumes/excludes,
back-promotion rules), see blueprints/personas/INTEGRATION_ENGINEER.md.

============================================================================
GATE AUTHORING RULES (load-bearing — read before authoring)
============================================================================

RULE 1 — LLM-calling subprocesses must NOT buffer output.
  Any gate function that invokes a subprocess (subprocess.run or docker_exec)
  which makes a live LLM call MUST stream output to the terminal rather than
  buffering it.

  WRONG — output invisible for 30-60s during LLM call:
      result = subprocess.run([...], capture_output=True, text=True)

  CORRECT — output streams live:
      result = subprocess.run([...])              # no capture_output
      result = docker_exec("...", stream=True)    # streams
      returncode, out = docker_exec_tee("...")    # streams AND captures

  Pass/fail for LLM-calling gates uses result.returncode and/or the
  presence of an output file on disk — NOT parsed stdout.

  capture_output=True remains correct for fast commands (< ~2s):
  import checks, `which`, `git log`, dry-runs confirmed by code inspection
  to make no LLM calls. Read the code before deciding.

RULE 2 — Structured fixtures via host Path.write_text(), never via docker
  exec shell. Shell strips/escapes double quotes; corrupted JSON fixtures
  produce silent false-PASS. See INTEGRATION_ENGINEER.md §Harness Design
  Principles point 6.

RULE 3 — Cross-Module Interface Verification before reading attributes on
  Pydantic models, dataclasses, or dicts produced by another module.
  Field-case has flipped THREE times in SD-03 lineage. Re-grep the model
  before writing the call site; do not trust prior-build memory or this
  template's example code. See INTEGRATION_ENGINEER.md §Harness Design
  Principles point 8.

RULE 4 — "All tests pass" means nothing was skipped. Judge a pytest run with
  pytest_all_passed(output): it requires at least one pass and zero failed,
  errors, skipped, xfailed and xpassed. A REQUIRED test that skips in the
  container would otherwise read as passing.

RULE 5 — A gate releases what it starts. Each compose project a step brings
  up is released in main()'s `finally` with release_compose_project(name),
  once the evidence is logged; the subject's files stay for the reviewer.

RULE 6 — A subject's git evidence comes from git_state(repo). A data/<subject>
  without its own .git answers `git -C` for the build's repository, and a
  plain `git -C` check passes on the wrong repository.

RULE 7 — A gate script runs under any Python 3 with the standard library only.
  It imports nothing else, and reaches the build's or the framework's
  environment only through subprocesses (`poetry run ...`, `docker compose
  ...`). A Python version is named through Poetry or the target's
  `.python-version`, never through pyenv's PYENV_VERSION or PYENV_DIR.

============================================================================
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

# Project root — adjust if this file is invoked from a non-standard location.
PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ============================================================================
# Environment Loading
# ============================================================================


def _load_dotenv() -> None:
    """Load .env with a minimal `KEY=value` parser (RULE 7: the standard library
    only). A variable already set wins. Idempotent — safe to call once at
    module import.
    """
    env_path = PROJECT_ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip())


_load_dotenv()


# ============================================================================
# Calling-Session Strip
# ============================================================================
#
# An Integration Engineer running this script is itself a Claude Code session.
# Its variables would reach every child process, so a live `claude -p` would
# run as that session's child rather than from an operator's environment. The
# script removes them from its own environment at import, so no subprocess
# inherits them; check_run_environment() records the removed names as a step.


_SHELL_GUARD_VAR = "DELTA_SHELL_GUARD"
_CLAUDE_SESSION_VARS = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT")
_CLAUDE_SESSION_PREFIX = "CLAUDE_CODE_"
# The operator's Claude Code login, which the prefix would match: a child keeps it.
_CLAUDE_LOGIN_VARS = ("CLAUDE_CODE_OAUTH_TOKEN",)


def is_calling_session_var(name: str) -> bool:
    """The shell-guard override, or a variable a running Claude Code session sets for itself."""
    return (
        name == _SHELL_GUARD_VAR
        or name in _CLAUDE_SESSION_VARS
        or (name.startswith(_CLAUDE_SESSION_PREFIX) and name not in _CLAUDE_LOGIN_VARS)
    )


def strip_calling_session() -> list[str]:
    """Remove the calling session's variables from os.environ; return the names removed."""
    names = sorted(name for name in os.environ if is_calling_session_var(name))
    for name in names:
        del os.environ[name]
    return names


STRIPPED_SESSION_VARS = strip_calling_session()


# ============================================================================
# Docker Helpers
# ============================================================================


def docker_compose(command: str, stream: bool = False) -> subprocess.CompletedProcess:
    """Execute `docker compose <command>` from PROJECT_ROOT.

    If `exec` appears in command without `-T`, inject `-T` to disable TTY.
    Always appends `< /dev/null` to prevent stdin blocking.
    """
    cmd = f"docker compose {command}"
    if "exec" in command and "-T" not in command:
        cmd = cmd.replace("exec", "exec -T")
    cmd = f"{cmd} < /dev/null"

    if stream:
        return subprocess.run(cmd, cwd=PROJECT_ROOT, shell=True, text=True)
    return subprocess.run(
        cmd, cwd=PROJECT_ROOT, shell=True, capture_output=True, text=True
    )


def docker_exec(command: str, stream: bool = False) -> subprocess.CompletedProcess:
    """Execute `<command>` inside the delta container.

    Use stream=True for LLM-calling commands and any subprocess that may
    block > 2s. See RULE 1 in module docstring.
    """
    cmd = f"docker compose exec -T delta {command} < /dev/null"
    if stream:
        return subprocess.run(cmd, cwd=PROJECT_ROOT, shell=True, text=True)
    return subprocess.run(
        cmd, cwd=PROJECT_ROOT, shell=True, capture_output=True, text=True
    )


def docker_exec_tee(command: str, timeout: float | None = None) -> tuple[int, str]:
    """Execute command inside the delta container, streaming AND capturing.

    Returns (returncode, combined_output_str). Use when you need both
    real-time terminal output AND programmatic output inspection.

    `timeout` (seconds) bounds wall-clock — on expiry the process is killed
    and the helper returns rc 124 plus a synthetic `[GATE-TIMEOUT]` marker
    so the calling gate step records a clean FAIL. See _stream_tee docstring.
    """
    cmd = f"docker compose exec -T delta {command} < /dev/null"
    return _stream_tee(cmd, cwd=PROJECT_ROOT, timeout=timeout)


def docker_exec_stdout_tee(command: str, timeout: float | None = None) -> tuple[int, str]:
    """docker_exec_tee for a step that reads stdout: both streams print live,
    and only stdout is captured, so log lines on stderr never reach the parse.
    """
    cmd = f"docker compose exec -T delta {command} < /dev/null"
    return _stream_tee(cmd, cwd=PROJECT_ROOT, timeout=timeout, merge_stderr=False)


def _docker(*args: str, timeout: float = 30) -> subprocess.CompletedProcess:
    """`docker <args>` with captured output and a timeout; rc 127 if docker is not on PATH."""
    docker = shutil.which("docker")
    if not docker:
        return subprocess.CompletedProcess(["docker", *args], 127, "", "docker is not on PATH")
    return subprocess.run(
        [docker, *args], cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=timeout,
    )


def release_compose_project(name: str) -> bool:
    """Remove compose project `name`'s containers and networks; its files stay.

    Call it in main()'s `finally` for every project a step brings up (RULE 5):
    a leftover subject container makes the next `deltactl gate run` refuse to
    start, and leftover networks exhaust the daemon's address pools. Returns
    True iff no container or network of the project remains.
    """
    label = f"label=com.docker.compose.project={name}"
    for kind, list_args, rm_args in (
        ("container", ("ps", "-aq", "--filter", label), ("rm", "-f")),
        ("network", ("network", "ls", "-q", "--filter", label), ("network", "rm")),
    ):
        for ident in _docker(*list_args).stdout.split():
            removed = _docker(*rm_args, ident)
            verb = "removed" if removed.returncode == 0 else "could not remove"
            print(f"  {verb} {name} {kind} {ident[:12]}")
    left = _docker("ps", "-aq", "--filter", label), _docker("network", "ls", "-q", "--filter", label)
    return all(probe.returncode == 0 and not probe.stdout.strip() for probe in left)


# ----------------------------------------------------------------------------
# Fixture-container lifecycle (back-promoted from cde-38-9/cde-38-10 SD-04 gate,
# closing SD-04 close Finding F5). Use when a gate must run a verification
# subject (e.g. the QA engine's `docker exec`) against a SELF-CONTAINED throwaway
# container rather than the long-lived `delta` service — start it in pre-gate
# setup, tear it down in a `finally`. The QA engine resolves the container name
# from the fixture target's docker-compose.yml first service, so name the
# fixture `{target}-{service}-1` accordingly.


def docker_rm(name: str) -> None:
    """Force-remove a container by name (idempotent)."""
    subprocess.run(
        f"docker rm -f {name}", cwd=PROJECT_ROOT, shell=True,
        capture_output=True, text=True,
    )


def docker_run_fixture(name: str, image: str, workdir: str, mount_host: Path) -> bool:
    """Start a detached fixture container from `image`, mounting `mount_host` at
    `workdir` with WorkingDir=`workdir` (so an engine's no-`-w` `docker exec`
    runs there). Idempotent — removes any prior container of the same name.
    Returns True on success.
    """
    docker_rm(name)
    cmd = (
        f"docker run -d --name {name} -w {workdir} "
        f"-v {mount_host}:{workdir} {image} tail -f /dev/null"
    )
    result = subprocess.run(
        cmd, cwd=PROJECT_ROOT, shell=True, capture_output=True, text=True
    )
    return result.returncode == 0


# ============================================================================
# Host Helpers (World 1)
# ============================================================================
#
# Use these when a gate must invoke a script that runs on the HOST via
# `poetry run python3 ...` rather than inside the container. cde-38-9 SD-05
# (Observability / retro.py) was the first directive to require host-side
# gate invocations because retro.py is a World 1 host CLI by design — its
# LLM client construction and unified-log reads happen on the host, not in
# the container. Subsequent host-CLI directives inherit the same need.
#
# Rule of thumb:
#   - Container-side workload (tests, container Python, in-container LLM
#     calls) → docker_exec / docker_exec_tee.
#   - Host-side workload (host CLI via `poetry run`, host imports, host
#     `python3 -c` probes) → host_exec / host_exec_tee.
#
# Both pairs share the same RULE 1 streaming discipline (see module
# docstring): use the `*_tee` variants whenever the underlying command may
# block > 2s or makes an LLM call, so output streams live and is captured
# for programmatic inspection.
#
# Both host helpers pin DELTA_FRAMEWORK_ROOT to PROJECT_ROOT (back-promoted from
# the cde-45-1 SD-03b gate, attempt 1). The host CLIs resolve their root env-var
# FIRST (tier 1, ahead of /app and cwd), and an operator shell that exports
# DELTA_FRAMEWORK_ROOT for the console names the PARENT framework. Inherited,
# it sent every host-side `poetry run foreman.py` to the parent's data/ while
# the in-container plan.py wrote this build's: "Project directory not found"
# on every Foreman step, and a threads.db read against the wrong file. The
# same hazard is why `deltactl gate run` pins HOST_PROJECT_ROOT for the child.


def _host_env() -> dict:
    """The gate's environment with DELTA_FRAMEWORK_ROOT pinned to this tree."""
    return {**os.environ, "DELTA_FRAMEWORK_ROOT": str(PROJECT_ROOT)}


def host_exec(command: str, stream: bool = False) -> subprocess.CompletedProcess:
    """Execute `<command>` on the HOST from PROJECT_ROOT.

    Use stream=True for any host command that may block > 2s. See RULE 1
    in module docstring. DELTA_FRAMEWORK_ROOT is pinned (see _host_env).
    """
    cmd = f"{command} < /dev/null"
    if stream:
        return subprocess.run(cmd, cwd=PROJECT_ROOT, shell=True, text=True, env=_host_env())
    return subprocess.run(
        cmd, cwd=PROJECT_ROOT, shell=True, capture_output=True, text=True, env=_host_env()
    )


def host_exec_tee(command: str, timeout: float | None = None) -> tuple[int, str]:
    """Execute on the HOST from PROJECT_ROOT, streaming AND capturing.

    Host-side counterpart to docker_exec_tee. Returns (returncode,
    combined_output_str). Use when a host-side gate needs both real-time
    terminal output AND programmatic output inspection (LLM-calling host
    CLI gates being the canonical case — see RULE 1).

    `timeout` (seconds) bounds wall-clock — required for live-agent steps
    where a runaway Claude CLI call or a stuck Gemini synthesis would otherwise
    hang the gate. See _stream_tee docstring for kill semantics.
    DELTA_FRAMEWORK_ROOT is pinned (see _host_env).
    """
    cmd = f"{command} < /dev/null"
    return _stream_tee(cmd, cwd=PROJECT_ROOT, timeout=timeout, env=_host_env())


# The framework's fixtures first, then the build's own copy.
FIXTURE_DIRS = (
    PROJECT_ROOT.parent.parent / "blueprints" / "fixtures",
    PROJECT_ROOT / "blueprints" / "fixtures",
)


def stage_fixture(name: str, dest: str | None = None) -> Path | None:
    """Copy fixture `name` to data/<dest> (default: the same name), from the
    first of FIXTURE_DIRS that holds it. Returns the source, or None if no
    directory holds it. `deltactl gate cleanup` removes the staged copy.
    """
    data = PROJECT_ROOT / "data"
    data.mkdir(parents=True, exist_ok=True)
    for directory in FIXTURE_DIRS:
        source = directory / name
        if source.is_file():
            shutil.copyfile(source, data / (dest or name))
            return source
    return None


@dataclass
class GitState:
    own_repo: bool  # the repository's toplevel is `repo` itself
    head_resolves: bool
    detail: str


def git_state(repo: str | Path) -> GitState:
    """The host git's view of `repo` (relative to PROJECT_ROOT, or absolute) (RULE 6).

    `own_repo` is False when `repo` has no .git of its own: git then walks up
    and answers for the build's repository, and every other field describes
    that repository instead.
    """
    path = (PROJECT_ROOT / repo).resolve()
    git = shutil.which("git")
    if not git:
        return GitState(False, False, "git not on PATH")

    def rev_parse(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [git, "-C", str(path), "rev-parse", *args], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=15,
        )

    top = rev_parse("--show-toplevel")
    head = rev_parse("--verify", "HEAD")
    toplevel = top.stdout.strip()
    own_repo = top.returncode == 0 and Path(toplevel).resolve() == path
    detail = (
        f"toplevel: {toplevel or top.stderr.strip()}; "
        f"HEAD: {head.stdout.strip() or head.stderr.strip()}"
    )
    return GitState(own_repo, head.returncode == 0, detail)


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL the process group `proc` leads (it was started in a new session)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _stream_tee(
    cmd: str, cwd: Path, timeout: float | None = None, env: dict | None = None,
    merge_stderr: bool = True,
) -> tuple[int, str]:
    """Shared streaming-with-capture helper used by docker_exec_tee,
    docker_exec_stdout_tee and host_exec_tee, so the surface helpers stay in
    lockstep. Not a public surface — gates call those, never this directly.

    stderr is merged into the capture unless `merge_stderr` is False, when it
    prints live and is not captured.

    The command runs in its own session. When `timeout` is set, a watchdog
    Timer kills the whole process group on expiry: killing only the `/bin/sh`
    would leave the real command holding the pipe, and the gate would wait for
    it however long it ran. The helper then appends a synthetic
    `[GATE-TIMEOUT] killed after Ns` marker line to the captured output and
    returns rc 124, so the calling gate step records a clean FAIL. Required for
    any gate step that invokes a live LLM agent. The group is also killed if
    the gate itself is interrupted, since a new session does not receive the
    terminal's Ctrl-C.
    """
    lines: list[str] = []
    proc = subprocess.Popen(
        cmd, cwd=cwd, shell=True, text=True, env=env, start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT if merge_stderr else None,
    )
    timed_out = {"hit": False}

    def _kill() -> None:
        timed_out["hit"] = True
        _kill_group(proc)

    timer = threading.Timer(timeout, _kill) if timeout else None
    if timer:
        timer.start()
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            print(line, end="", flush=True)
            lines.append(line)
        proc.wait()
    finally:
        if timer:
            timer.cancel()
        if proc.poll() is None:
            _kill_group(proc)
            proc.wait()
        proc.stdout.close()

    if timed_out["hit"]:
        marker = f"\n[GATE-TIMEOUT] killed after {timeout}s\n"
        print(marker, end="", flush=True)
        lines.append(marker)
        return 124, "".join(lines)
    return proc.returncode, "".join(lines)


# ============================================================================
# Env Key Helpers
# ============================================================================


def check_required_keys(keys: list[str]) -> bool:
    """Print [WARNING] for each missing env key. Returns True iff all present."""
    missing = [k for k in keys if not os.getenv(k)]
    for k in missing:
        print(f"  [WARNING] Missing env key: {k} — add to .env at project root.")
    return not missing


def check_run_environment(run: GateRun, tools: tuple[str, ...] = ("docker", "git")) -> bool:
    """Record the run environment as a step: FAIL if a calling-session variable
    would still reach a child process, or if a tool the gate needs is not on
    PATH. The note names the variables removed at import, for the report's
    Run environment section. Returns the step's result.
    """
    remaining = sorted(name for name in os.environ if is_calling_session_var(name))
    missing = [tool for tool in tools if not shutil.which(tool)]
    passed = not remaining and not missing
    notes = [f"calling-session variables removed: {', '.join(STRIPPED_SESSION_VARS) or 'none present'}"]
    if remaining:
        notes.append(f"STILL SET, inherited by every child: {', '.join(remaining)}")
    if missing:
        notes.append(f"not on PATH: {', '.join(missing)}")
    run.record("Run environment", passed, "\n       ".join(notes))
    return passed


# ============================================================================
# Pytest Result Helper
# ============================================================================

_PYTEST_COUNT_RE = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)\b")


def pytest_all_passed(output: str) -> tuple[bool, str]:
    """Judge pytest output by its final summary line (RULE 4); returns (passed, counts)."""
    summary = next((line for line in reversed(output.splitlines()) if " in " in line and _PYTEST_COUNT_RE.search(line)), "")
    counts = {kind.rstrip("s"): int(n) for n, kind in _PYTEST_COUNT_RE.findall(summary)}
    blocking = ("failed", "error", "skipped", "xfailed", "xpassed")
    passed = counts.get("passed", 0) > 0 and all(counts.get(k, 0) == 0 for k in blocking)
    return passed, summary.strip("= ").strip() or "no pytest summary line"


# ============================================================================
# Gate Result Tracking
# ============================================================================


def verify_built_from_arms(source: str, lineno: int) -> bool:
    """Whether the `record_arms` call at `lineno` computes `verify` from its own `arms`.

    `verify=list(arms)`, or a name assigned such a value in the same function, makes the
    UNASSERTED check pass whatever the step forgot. Clause names, literals and a list the
    arms are built from are all fine.
    """
    tree = ast.parse(source)
    scopes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))] + [tree]
    for scope in scopes:
        for call in ast.walk(scope):
            if not (isinstance(call, ast.Call) and getattr(call.func, "attr", None) == "record_arms"):
                continue
            if not call.lineno <= lineno <= (call.end_lineno or call.lineno):
                continue
            given = {k.arg: k.value for k in call.keywords}
            arms = given.get("arms", call.args[1] if len(call.args) > 1 else None)
            verify = given.get("verify")
            if not isinstance(arms, ast.Name) or verify is None:
                return False
            values = [verify]
            if isinstance(verify, ast.Name):
                values = [
                    n.value for n in ast.walk(scope)
                    if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == verify.id for t in n.targets)
                ]
            return any(isinstance(n, ast.Name) and n.id == arms.id for v in values for n in ast.walk(v))
    return False


@dataclass
class GateResult:
    name: str
    passed: bool | None  # None = N/A (a retired step): shown, never counted
    note: str = ""


@dataclass
class GateRun:
    results: list[GateResult] = field(default_factory=list)

    def record(self, name: str, passed: bool, note: str = "") -> None:
        status = "[PASS]" if passed else "[FAIL]"
        print(f"\n{status} {name}")
        if note:
            print(f"       {note}")
        self.results.append(GateResult(name=name, passed=passed, note=note))

    def record_arms(self, name: str, arms: dict[str, bool], *, verify: list[str]) -> None:
        """Record a step against its Verify clauses: PASS only if every clause has a holding arm.

        `verify` is the step's Verify clauses copied from the directive, one per assertion
        (exit code, log line, state key, commit, ...); `arms` maps each clause to its result.
        A clause with no arm is UNASSERTED and fails the step, as does an arm naming no clause,
        so an exit code alone can never pass a step whose Verify names more. Every clause is
        printed with its result. A `verify` computed from `arms` fails the step too: it could
        never show a missing clause.
        """
        caller = sys._getframe(1)
        try:
            derived = verify_built_from_arms(Path(caller.f_code.co_filename).read_text(encoding="utf-8"), caller.f_lineno)
        except (OSError, SyntaxError):  # a caller with no source file
            derived = False
        unasserted = [clause for clause in verify if clause not in arms]
        stray = [arm for arm in arms if arm not in verify]
        lines = [
            f"{'UNASSERTED' if c in unasserted else ('ok' if arms[c] else 'FAILED')}: {c}"
            for c in verify
        ] + [f"NOT A VERIFY CLAUSE: {arm}" for arm in stray]
        if derived:
            lines.append("VERIFY BUILT FROM ARMS: copy the clauses from the directive's Verify list")
        passed = bool(verify) and not derived and not unasserted and not stray and all(arms[c] for c in verify)
        self.record(name, passed, "\n       ".join(lines))

    def record_na(self, name: str, reason: str) -> None:
        """Record a retired step: listed as N/A with its reason, excluded from the pass count."""
        print(f"\n[N/A]  {name}\n       {reason}")
        self.results.append(GateResult(name=name, passed=None, note=reason))

    def summary(self) -> int:
        """Print summary table and return exit code (0 iff all PASS)."""
        print("\n" + "=" * 72)
        print("Operator Gate Summary")
        print("=" * 72)
        for r in self.results:
            status = "N/A" if r.passed is None else ("PASS" if r.passed else "FAIL")
            print(f"  {status:4}  {r.name}")
        executed = [r for r in self.results if r.passed is not None]
        passed = sum(1 for r in executed if r.passed)
        total = len(executed)
        na = len(self.results) - total
        print("-" * 72)
        print(f"  {passed}/{total} executed gates passed" + (f", {na} N/A" if na else ""))
        print("=" * 72)
        return 0 if passed == total else 1


# ============================================================================
# IE-AUTHORED GATE STEPS BELOW
# ============================================================================
#
# Author one function per gate step. Each function takes the GateRun
# instance, performs its check, and calls run.record(name, passed, note).
# A step whose Verify clause lists several assertions calls
# run.record_arms(name, {"<clause>": ok, ...}, verify=[<every clause, copied from the step>]);
# a clause without an arm fails the step as UNASSERTED. Never compute `verify` from the arms.
# A retired step calls run.record_na(name, reason); it is never recorded as a pass.
#
# Naming convention: one function per §7.2 step, or per group of related steps.
#   def gate_step_<N>_<short_name>(run: GateRun) -> None:
#       """<one-line description of what this gate verifies>."""
#       ...
#       run.record("Step <N> — <gate description>", passed, note)
#
# Input exclusion (see the IE persona): author each gate from the directive
# contract's §7.2 gate, the actual diff and the implemented source. Do NOT
# consult the milestone specs, which encode the planner's shaping of the
# prescription. The gate measures whether the implementation satisfies the
# directive's verification intent, independent of that shaping.
#
# Reference the LLM-streaming rule (RULE 1 above) and the gate-fixture
# rule (RULE 2 above) before writing any subprocess call.

# Example gate (delete when authoring real gates):
#
# def gate_step_1_plan_help(run: GateRun) -> None:
#     """Step 1: plan.py parses and lists its documented flags."""
#     result = subprocess.run(
#         ["python3", "modules/orchestrator/scripts/plan.py", "--help"],
#         capture_output=True, text=True, timeout=10,
#     )
#     passed = result.returncode == 0 and "--directive" in result.stdout
#     note = "flags listed" if passed else result.stderr.strip()[-200:]
#     run.record("Step 1 — plan.py --help lists --directive", passed, note)


# ============================================================================
# Main
# ============================================================================


def main() -> int:
    """Run all IE-authored gates in order. Exit code 0 iff all gates pass."""
    print("=" * 72)
    print(f"Operator Gate — {Path(__file__).name}")
    print("=" * 72)

    # Optional env-key precheck. Uncomment if this directive's gates require
    # API keys. Missing keys do NOT abort — gates that need them will fail
    # individually with clearer messages.
    #
    # check_required_keys(["GOOGLE_API_KEY"])

    run = GateRun()
    check_run_environment(run)  # add the tools this gate drives, e.g. ("docker", "git", "poetry", "claude")

    # Every compose project a step brings up (a gate subject's name), released
    # in the `finally` below (RULE 5).
    compose_projects: list[str] = []
    try:
        # ====================================================================
        # IE-AUTHORED GATE INVOCATIONS BELOW
        # ====================================================================
        #
        # Call each gate_<...> function in step order:
        #
        #   gate_step_1_plan_help(run)
        #   gate_step_2_to_4_bootstrap(run)
        #   ...
        # ====================================================================
        pass
    finally:
        if compose_projects:
            print("\n--- Release: gate-subject containers and networks ---")
        for name in compose_projects:
            run.record(f"Release {name}", release_compose_project(name),
                       "no container or network of the project remains")

    return run.summary()


if __name__ == "__main__":
    sys.exit(main())
