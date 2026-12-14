from __future__ import annotations

import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from esc_exec.json_io import write_json
from esc_exec.reporting import summarize_coverage_report, summarize_junit_reports
from esc_exec.sandbox import Sandbox
from esc_exec.yaml_io import load_yaml


DEFAULT_TIMEOUT_SECONDS = 1800

# Ordered most-specific-first: a message matching an earlier category (e.g. a 401
# from a package registry) shouldn't fall through and also match a more generic
# later one. See plan/active/pre-flight-doctor-and-gate-prerequisites.md finding
# #6 -- these are exactly the categories that finding names.
#
# The 401/403 half of this pattern is anchored to "status code 40x" (Gradle's own
# dependency-fetch wording, e.g. "Could not GET '...'. Received status code 401
# from server: Unauthorized"), not a bare `\b401\b|\b403\b` -- a bare match
# false-positived on run-90196047ffef40ba9a3b5744386df2ae (ampm-backend,
# 2026-09-01): a real Postgres ConnectException got mis-classified as
# "dependency-resolution" purely because a failing HTTP test's own name/assertion
# happened to mention the literal string "401" ("GET portal promo-destinations
# returns 401 when unauthenticated()"), with no dependency-fetch failure anywhere
# in the log at all -- confirmed via `grep -niE
# "401|403|could not resolve|unauthorized|PKIX|authentication required"` against
# that run's final-repository-tests logs, which hit only that test name, not a
# real auth/resolution failure.
_FAILURE_CATEGORY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("dependency-resolution", re.compile(
        r"status code 401\b|status code 403\b|Could not resolve|PKIX path building failed|authentication required",
        re.IGNORECASE,
    )),
    ("connectivity", re.compile(
        r"Connection refused|ConnectException|Could not connect|Network is unreachable|Connection timed out",
        re.IGNORECASE,
    )),
    # Anchored to real compiler-output shapes (`File.java:12: error: ...`) rather
    # than a bare `error:`, which false-positives on ordinary `XxxError: message`
    # exception reprs (e.g. `AssertionFailedError: AssertionError`).
    ("compile-error", re.compile(r"\.\w+:\d+:\s*error:|cannot find symbol|compilation failed|SyntaxError", re.IGNORECASE)),
    ("assertion", re.compile(r"AssertionError|assertion failed|Tests? failed|expected:.*but was", re.IGNORECASE)),
)


def classify_failure(stdout: str, stderr: str) -> str:
    """
    Best-effort category for a failed/error check's captured output. Additive to
    the raw stdout/stderr log, never a replacement for it: degrades to "other"
    for anything that doesn't match a known pattern rather than guessing.
    """
    combined = f"{stderr}\n{stdout}"
    for category, pattern in _FAILURE_CATEGORY_PATTERNS:
        if pattern.search(combined):
            return category
    return "other"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _not_run_check(check: dict[str, Any], status: str) -> dict[str, Any]:
    return {
        "id": check["id"],
        "command": list(check["command"]),
        "status": status,
        "exit_code": None,
        "duration_ms": None,
        "stdout_path": None,
        "stderr_path": None,
        "report_path": None,
        "failure_category": None,
    }


def _file_name(gate_id: str, check_id: str) -> str:
    """One flat, file-safe name per gate and check. Check ids carry component ids, which can be npm scoped
    package names (`@scope/name-typecheck`): a `/` there would point into a directory that doesn't exist.
    Percent-encoding keeps the name readable and distinct ids distinct."""
    return f"{quote(gate_id, safe='')}-{quote(check_id, safe='')}"


def _log_paths(run_dir: Path, relative_to: Path, gate_id: str, check_id: str) -> tuple[Path, Path, str, str]:
    logs_dir = run_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    stdout_file = logs_dir / f"{_file_name(gate_id, check_id)}.stdout.log"
    stderr_file = logs_dir / f"{_file_name(gate_id, check_id)}.stderr.log"
    try:
        stdout_relative = str(stdout_file.relative_to(relative_to))
        stderr_relative = str(stderr_file.relative_to(relative_to))
    except ValueError as exc:
        raise ValueError("run_dir must be inside the directory paths are reported relative to (workspace_root by default)") from exc
    return stdout_file, stderr_file, stdout_relative, stderr_relative


def _locate_report(
    check: dict[str, Any], workspace_root: Path, run_dir: Path, gate_id: str, relative_to: Path | None = None,
) -> tuple[str | None, str | None]:
    """
    Best-effort report enrichment. Never raises: a missing or malformed report
    must not turn an otherwise-verified check result into a crash. Returns
    `(report_path, status_override)` -- `status_override` is only ever
    `"failed"`, and only for a `coverage-xml` report whose own summarized
    status is `"failed"` (a declared `coverage.threshold` wasn't met). The
    report-generation command itself (`./gradlew koverXmlReport`, say) exits 0
    regardless of coverage level -- this is the actual enforcement, not the
    subprocess exit code. See plan/done/coverage-threshold-enforcement.md.
    """
    report = check.get("report")
    if not report:
        return None, None
    matches = sorted(workspace_root.glob(report["glob"]))
    if not matches:
        return None, None
    profile_path = workspace_root / report["profile"]
    output = run_dir / "reports" / f"{_file_name(gate_id, check['id'])}-summary.json"
    try:
        report_format = load_yaml(profile_path).get("profile", {}).get("format")
    except (OSError, ValueError):
        return None, None
    try:
        if report_format == "coverage-xml":
            summary = summarize_coverage_report(
                matches[0], profile_path, output,
                full_report_path=str(matches[0].relative_to(workspace_root)),
            )
            status_override = "failed" if summary["coverage"]["status"] == "failed" else None
        else:
            summarize_junit_reports(
                matches, profile_path, output,
                full_report_path=str(matches[0].relative_to(workspace_root)),
            )
            status_override = None
    except (OSError, ValueError):
        return None, None
    return str(output.relative_to(relative_to or workspace_root)), status_override


def engine_command(command: list[str]) -> list[str]:
    """A check that starts with ``esc-exec`` runs with the interpreter that is running this engine.

    The executable is only on PATH when the orchestrator's virtualenv is active; a profile that checks the architecture
    (``esc-exec architecture check . <component> <report>``) must not depend on how the run was launched.
    """
    if command and command[0] == "esc-exec":
        return [sys.executable, "-m", "esc_exec", *command[1:]]
    return command


def execute_verification_plan(
    plan: dict[str, Any],
    workspace_root: Path,
    run_dir: Path,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    relative_to: Path | None = None,
    sandbox: Sandbox | None = None,
) -> dict[str, Any]:
    """Run a verification plan's gate commands directly, independent of any AI adapter.

    With a `sandbox`, every check runs inside it (a gate executes the repository's own scripts, which the agent may
    have edited) except escape-ai's own `esc-exec` checks, which run the engine's interpreter on files it only reads.

    Mirrors ``build_verification_plan``'s gate/check shape but produces a
    ``verification-result`` contract instead: real exit codes and durations captured
    by escape-ai's own subprocess call, never the agent's self-report.

    ``workspace_root`` is the tree the commands run in -- it MUST be the tree the agent actually changed. For a
    run that edited a disposable git worktree that is the worktree, not the live checkout (see
    ``esc_exec.worktree.verification_root``); verifying the checkout instead tests code the agent never touched.
    Logs and summaries are written under ``run_dir`` and reported relative to ``relative_to`` (default
    ``workspace_root``), so a run directory that lives in the live checkout can be reported while the commands
    run elsewhere.
    """
    relative_to = relative_to or workspace_root
    order = plan["strategy"]["order"]
    plan_gates = {gate["id"]: gate for gate in plan["gates"]}
    stopped = False
    result_gates: list[dict[str, Any]] = []
    for gate_id in order:
        gate = plan_gates[gate_id]
        checks = gate.get("checks", [])
        if gate["status"] != "ready":
            result_gates.append({
                "id": gate_id,
                "outcome": "skipped",
                "checks": [_not_run_check(check, "skipped") for check in checks],
            })
            continue
        if stopped:
            result_gates.append({
                "id": gate_id,
                "outcome": "not-run",
                "checks": [_not_run_check(check, "not-run") for check in checks],
            })
            continue
        check_results: list[dict[str, Any]] = []
        for check in checks:
            if stopped:
                check_results.append(_not_run_check(check, "not-run"))
                continue
            stdout_file, stderr_file, stdout_relative, stderr_relative = _log_paths(
                run_dir, relative_to, gate_id, check["id"]
            )
            is_engine_check = bool(check["command"]) and check["command"][0] == "esc-exec"
            command = engine_command(list(check["command"]))
            # A gate runs scripts the agent may have edited (`npm test`, `./gradlew check`): same sandbox as the agent.
            env = None
            if sandbox is not None and not is_engine_check:
                command, env = sandbox.wrap(command, workspace_root)
            started = time.monotonic()
            try:
                completed = subprocess.run(
                    command,
                    cwd=workspace_root,
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    env=env,
                )
                duration_ms = round((time.monotonic() - started) * 1000)
                stdout_text, stderr_text = completed.stdout, completed.stderr
                stdout_file.write_text(stdout_text, encoding="utf-8")
                stderr_file.write_text(stderr_text, encoding="utf-8")
                exit_code = completed.returncode
                status = "passed" if exit_code == 0 else "failed"
            except subprocess.TimeoutExpired as exc:
                duration_ms = round((time.monotonic() - started) * 1000)
                stdout_text = exc.stdout or ""
                stderr_text = (exc.stderr or "") + "\n[verification gate timed out]"
                stdout_file.write_text(stdout_text, encoding="utf-8")
                stderr_file.write_text(stderr_text, encoding="utf-8")
                exit_code = None
                status = "error"
            except OSError as exc:
                duration_ms = round((time.monotonic() - started) * 1000)
                stdout_text = ""
                stderr_text = str(exc)
                stdout_file.write_text(stdout_text, encoding="utf-8")
                stderr_file.write_text(stderr_text, encoding="utf-8")
                exit_code = None
                status = "error"
            report_path, status_override = None, None
            if status in {"passed", "failed"}:
                report_path, status_override = _locate_report(check, workspace_root, run_dir, gate_id, relative_to)
            if status_override:
                status = status_override
            if status in {"failed", "error"}:
                # A coverage-threshold miss is ground truth from the report
                # itself, not a guess -- never run through the generic
                # stdout/stderr pattern classifier, which would find nothing
                # to match (the report-generation command succeeded) and
                # degrade to "other".
                failure_category = "coverage-threshold" if status_override else classify_failure(stdout_text, stderr_text)
            else:
                failure_category = None
            check_results.append({
                "id": check["id"],
                "command": command,
                "status": status,
                "exit_code": exit_code,
                "duration_ms": duration_ms,
                "stdout_path": stdout_relative,
                "stderr_path": stderr_relative,
                "report_path": report_path,
                "failure_category": failure_category,
            })
            if status != "passed":
                stopped = True
        result_gates.append({"id": gate_id, "outcome": "completed", "checks": check_results})
    worst_status = "failed" if any(
        check["status"] in {"failed", "error"}
        for gate in result_gates
        for check in gate["checks"]
    ) else "passed"
    document = {
        "schema_version": 1,
        "task_id": plan["task_id"],
        "generated_at": _now(),
        "status": worst_status,
        "gates": result_gates,
    }
    write_json(run_dir / "verification-result.json", document)
    return document
