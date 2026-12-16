"""Repository trust: the operator approves the exact commands a repository makes escape-ai run.

See esc-ai-orchestrator `plan/active/repository-trust.md`. A repository's own manifests decide what escape-ai executes
on the operator's machine (``worktree_setup``, ``worktree_inherit``, ``final_checks``, every verification gate).
Before this module, whatever they said ran. Now a run refuses unless the repository's current *command surface*
matches what the operator approved, and a change is shown as a diff to approve again.

The surface also covers the indirections that would let an approved command change behind the operator's back:

- the ``scripts`` of the ``package.json`` an npm-family command runs (``npm test`` is whatever ``scripts.test`` says;
  ``npm ci`` runs the install lifecycle scripts);
- the Gradle wrapper's distribution URL and checksum, and the hashes of ``gradlew`` and the wrapper jar;
- the hash of a repository script a command executes directly (``./scripts/check.sh``, ``python tools/check.py``).

It does not cover the code those commands run (build scripts, tests, sources): containing that is the sandbox's job
(esc_exec.sandbox). Approvals are machine-local (``<registry dir>/trust/<repository>.json``), outside every sandbox,
so a sandboxed agent cannot approve its own change. Reads files; runs nothing.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from esc_exec.json_io import write_private_text
from esc_exec.manifests import repository_manifest_path
from esc_exec.yaml_io import load_yaml

GATES = ("focused", "component", "impact", "final")
NPM_FAMILY = {"npm", "pnpm", "yarn", "bun"}
DIRECTORY_FLAGS = {"--prefix", "--dir", "--cwd", "-C"}
INTERPRETERS = {"sh", "bash", "zsh", "python", "python3", "node", "bun", "deno", "ruby", "perl"}
WRAPPER_KEYS = ("distributionUrl", "distributionSha256Sum")
_REPOSITORY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class UntrustedRepositoryError(RuntimeError):
    """The repository's command surface is not approved (never approved, or changed since). `lines` is what the
    operator must look at: the full surface, or the diff against the approved one."""

    def __init__(self, repository_id: str, state: str, lines: list[str]):
        self.repository_id, self.state, self.lines = repository_id, state, lines
        heading = (
            f"repository `{repository_id}` has never been approved to run commands"
            if state == "untrusted" else
            f"the commands repository `{repository_id}` runs have changed since you approved them"
        )
        shown = "\n".join(f"  {line}" for line in lines[:60])
        more = f"\n  ... and {len(lines) - 60} more" if len(lines) > 60 else ""
        super().__init__(f"{heading}:\n{shown}{more}\nReview and approve with: esc-exec trust {repository_id}")


def _sha256(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def _inside_repository(repository: Path, relative: str) -> Path | None:
    """`relative` as a file inside the repository, or None when it is absolute, escapes it, or is missing."""
    if not relative or PurePosixPath(relative).is_absolute() or ".." in PurePosixPath(relative).parts:
        return None
    candidate = (repository / relative).resolve()
    root = repository.resolve()
    if candidate != root and root not in candidate.parents:
        return None
    return candidate if candidate.is_file() else None


def _npm_directory(command: list[str]) -> str:
    for index, part in enumerate(command[1:-1], start=1):
        if part in DIRECTORY_FLAGS:
            return command[index + 1]
        for flag in DIRECTORY_FLAGS:
            if part.startswith(flag + "="):
                return part.split("=", 1)[1]
    return "."


def _indirections(repository: Path, command: list[str]) -> dict[str, Any]:
    """What else an approved command's behaviour depends on, keyed by a stable, readable name."""
    found: dict[str, Any] = {}
    program = command[0]
    if program in NPM_FAMILY:
        directory = _npm_directory(command)
        package = PurePosixPath(directory) / "package.json"
        path = _inside_repository(repository, str(package))
        scripts = None
        if path is not None:
            try:
                scripts = json.loads(path.read_text(encoding="utf-8")).get("scripts") or {}
            except (OSError, ValueError):
                scripts = {"<unreadable>": _sha256(path)}
        found[f"scripts {package}"] = scripts
    if PurePosixPath(program).name == "gradlew":
        root = PurePosixPath(program).parent
        properties = _inside_repository(repository, str(root / "gradle/wrapper/gradle-wrapper.properties"))
        values = {}
        if properties is not None:
            for line in properties.read_text(encoding="utf-8").splitlines():
                key, _, value = line.partition("=")
                if key.strip() in WRAPPER_KEYS:
                    values[key.strip()] = value.strip().replace("\\:", ":")
        jar = _inside_repository(repository, str(root / "gradle/wrapper/gradle-wrapper.jar"))
        script = _inside_repository(repository, str(PurePosixPath(program)))
        found[f"gradle wrapper {root}"] = {
            **values,
            "gradle-wrapper.jar sha256": _sha256(jar) if jar else None,
            "gradlew sha256": _sha256(script) if script else None,
        }
    elif program.startswith("./") or ("/" in program and not program.startswith("/")):
        script = _inside_repository(repository, program)
        found[f"script {program}"] = _sha256(script) if script else None
    elif program in INTERPRETERS and len(command) > 1 and not command[1].startswith("-"):
        script = _inside_repository(repository, command[1])
        if script is not None:
            found[f"script {command[1]}"] = _sha256(script)
    return found


def command_surface(repository: Path) -> dict[str, Any]:
    """Everything this repository makes escape-ai run, read from the live checkout. Deterministic: the same
    repository content always gives the same surface. Problems (a missing profile) are recorded, not raised: the
    operator should see them when approving, and the run's own checks fail on them anyway."""
    manifest = load_yaml(repository_manifest_path(repository))
    surface: dict[str, Any] = {
        "worktree_setup": [list(command) for command in manifest.get("worktree_setup") or []],
        "worktree_inherit": sorted(manifest.get("worktree_inherit") or []),
        "final_checks": [
            {"id": check.get("id"), "command": list(check.get("command") or [])}
            for check in manifest.get("final_checks") or []
        ],
        "gates": [],
        "problems": [],
    }
    # Context commands (esc_exec.context_entries) run before the agent, inside its sandbox. Present only when
    # declared, so repositories without any keep the fingerprint they were approved with.
    context = [
        {"id": entry.get("id"), "command": list(entry.get("command") or [])}
        for entry in manifest.get("context_commands") or [] if isinstance(entry, dict)
    ]
    if context:
        surface["context_commands"] = context
    for component in sorted(manifest.get("components") or [], key=lambda item: item.get("id", "")):
        component_id = component.get("id")
        manifest_file = _inside_repository(repository, component.get("manifest", ""))
        if manifest_file is None:
            surface["problems"].append(f"component {component_id}: manifest missing")
            continue
        relative_profile = (load_yaml(manifest_file).get("paths") or {}).get("verification_profile")
        if not relative_profile:
            continue
        profile_file = (manifest_file.parent / relative_profile).resolve()
        if repository.resolve() not in profile_file.parents or not profile_file.is_file():
            surface["problems"].append(f"component {component_id}: verification profile missing or outside it")
            continue
        gates = load_yaml(profile_file).get("gates") or {}
        for gate in GATES:
            for check in gates.get(gate) or []:
                surface["gates"].append({
                    "component": component_id, "gate": gate, "id": check.get("id"),
                    "command": list(check.get("command") or []),
                })
    indirections: dict[str, Any] = {}
    commands = [
        *surface["worktree_setup"],
        *(check["command"] for check in surface["final_checks"]),
        *(check["command"] for check in surface["gates"]),
        *(entry["command"] for entry in surface.get("context_commands", [])),
    ]
    for command in commands:
        if command:
            indirections.update(_indirections(repository, command))
    surface["indirections"] = dict(sorted(indirections.items()))
    return surface


def fingerprint(surface: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(surface, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _flatten(surface: dict[str, Any]) -> dict[str, str]:
    """One readable line per thing that can change, keyed by what it is."""
    lines: dict[str, str] = {}
    for index, command in enumerate(surface.get("worktree_setup", [])):
        lines[f"worktree_setup[{index}]"] = " ".join(command)
    for path in surface.get("worktree_inherit", []):
        lines[f"worktree_inherit {path}"] = "copied from your checkout into each task worktree"
    for check in surface.get("final_checks", []):
        lines[f"final_check {check['id']}"] = " ".join(check["command"])
    for check in surface.get("gates", []):
        lines[f"gate {check['component']}/{check['gate']}/{check['id']}"] = " ".join(check["command"])
    for entry in surface.get("context_commands", []):
        lines[f"context_command {entry['id']}"] = " ".join(entry["command"])
    for name, value in surface.get("indirections", {}).items():
        if isinstance(value, dict):
            if not value:
                lines[name] = "(none)"
            for key, item in sorted(value.items()):
                lines[f"{name} :: {key}"] = str(item)
        else:
            lines[name] = str(value)
    for problem in surface.get("problems", []):
        lines[f"problem {problem}"] = ""
    return lines


def describe_surface(surface: dict[str, Any]) -> list[str]:
    """The surface for a first review, grouped by what each part does, with each distinct gate command shown once
    (a repository typically repeats one command shape per component): short enough to actually read."""
    lines: list[str] = []

    def section(title: str, items: list[str]) -> None:
        if items:
            lines.append(title)
            lines.extend(f"  {item}" for item in items)

    section("Setup commands, run in every new task worktree before the agent starts:",
            [" ".join(command) for command in surface.get("worktree_setup", [])])
    section("Files copied from your checkout into every task worktree (the agent can read them):",
            list(surface.get("worktree_inherit", [])))
    section("Repository-wide final checks:",
            [f"{check['id']}: {' '.join(check['command'])}" for check in surface.get("final_checks", [])])
    section("Context commands, run before the agent starts to give it its task context:",
            [f"{entry['id']}: {' '.join(entry['command'])}" for entry in surface.get("context_commands", [])])
    counts: dict[str, int] = {}
    for check in surface.get("gates", []):
        command = " ".join(check["command"])
        counts[command] = counts.get(command, 0) + 1
    gates = surface.get("gates", [])
    section(f"Verification gate commands ({len(gates)} checks, {len(counts)} distinct):",
            [f"{command}" + (f"   ({count} checks)" if count > 1 else "") for command, count in sorted(counts.items())])
    dependencies = []
    for name, value in surface.get("indirections", {}).items():
        if isinstance(value, dict):
            dependencies.extend(f"{name} :: {key}: {item}" for key, item in sorted(value.items()))
            if not value:
                dependencies.append(f"{name}: (none)")
        else:
            dependencies.append(f"{name}: {value if value is not None else 'MISSING'}")
    section("What those commands depend on (pinned; a change needs approval again):", dependencies)
    section("Problems:", list(surface.get("problems", [])))
    return lines or ["(this repository makes escape-ai run nothing)"]


def surface_diff(approved: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """`+` added, `-` removed, `~` changed (old -> new)."""
    before, after = _flatten(approved), _flatten(current)
    lines = []
    for key in sorted(set(before) | set(after)):
        if key not in before:
            lines.append(f"+ {key}: {after[key]}")
        elif key not in after:
            lines.append(f"- {key}: {before[key]}")
        elif before[key] != after[key]:
            lines.append(f"~ {key}: {before[key]}  ->  {after[key]}")
    return lines


def trust_directory(registry_path: Path) -> Path:
    return registry_path.parent / "trust"


def _record_path(registry_path: Path, repository_id: str) -> Path:
    if not _REPOSITORY_ID.match(repository_id):
        raise ValueError(f"not a repository id: {repository_id!r}")
    return trust_directory(registry_path) / f"{repository_id}.json"


def approved_record(registry_path: Path, repository_id: str) -> dict[str, Any] | None:
    path = _record_path(registry_path, repository_id)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def trust_status(registry_path: Path, repository_id: str, repository: Path) -> tuple[str, list[str], dict[str, Any]]:
    """`("trusted" | "untrusted" | "changed", lines, current surface)`: for `untrusted` the lines describe the whole
    surface, for `changed` the diff against what was approved."""
    current = command_surface(repository)
    record = approved_record(registry_path, repository_id)
    if record is None:
        return "untrusted", describe_surface(current), current
    if record.get("fingerprint") == fingerprint(current):
        return "trusted", [], current
    return "changed", surface_diff(record.get("surface") or {}, current), current


def require_trust(registry_path: Path, repository_id: str, repository: Path) -> str:
    """Raise UntrustedRepositoryError unless the repository's current command surface is the approved one. Returns
    the approved fingerprint, for the run record."""
    state, lines, current = trust_status(registry_path, repository_id, repository)
    if state != "trusted":
        raise UntrustedRepositoryError(repository_id, state, lines)
    return fingerprint(current)


def approve(registry_path: Path, repository_id: str, repository: Path, surface: dict[str, Any]) -> dict[str, Any]:
    """Record `surface` (the one the operator was shown) as approved. Refuses if the repository changed between
    showing and approving, so what is approved is always exactly what was seen."""
    if fingerprint(command_surface(repository)) != fingerprint(surface):
        raise UntrustedRepositoryError(repository_id, "changed", ["the repository changed while you were reviewing; run again"])
    record = {
        "repository": repository_id,
        "path": str(repository.resolve()),
        "approved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "fingerprint": fingerprint(surface),
        "surface": surface,
    }
    path = _record_path(registry_path, repository_id)
    write_private_text(path, json.dumps(record, indent=2, sort_keys=True) + "\n")
    return record



def revoke(registry_path: Path, repository_id: str) -> bool:
    path = _record_path(registry_path, repository_id)
    if path.is_file():
        path.unlink()
        return True
    return False
