"""Providing a task's `context:` entries (esc_exec.context_entries describes them): runs a repository's declared
context command inside the run's sandbox, or calls an extension's provider, and records each result with the run."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from esc_exec.context_entries import (
    MAX_ENTRY_CHARS,
    ContextError,
    ContextRequest,
    ResolvedEntry,
    context_commands,
    entry_blockers,
)
from esc_exec.extensions import Registry
from esc_exec.json_io import write_json

COMMAND_TIMEOUT_SECONDS = 300


def resolve(
    task_document: dict[str, Any], manifest: dict[str, Any], registry: Registry, repository: Path,
    output_dir: Path, sandbox: Any = None,
) -> list[ResolvedEntry]:
    """Provide every entry, in order, recording each under `output_dir`. Raises ContextError on the first entry
    that cannot be provided (or on any `entry_blockers`)."""
    blockers = entry_blockers(task_document, manifest, registry)
    if blockers:
        raise ContextError("; ".join(blockers))
    commands = context_commands(manifest)
    resolved = []
    for entry in task_document.get("context") or []:
        entry_id, kind = entry["id"], entry["kind"]
        if kind == "command":
            value = _run_command(entry_id, [*commands[entry["command"]], *entry.get("args", [])], repository, sandbox)
        else:
            provider = registry.context_providers[kind]
            request = ContextRequest(entry_id=entry_id, params=dict(entry.get("params") or {}), repository=repository,
                                     task=task_document)
            try:
                value = provider.provide(request)
            except Exception as exc:  # an extension's provider can fail any way at all
                raise ContextError(f"context `{entry_id}` ({kind}) failed: {type(exc).__name__}: {exc}") from exc
        try:
            text = value if isinstance(value, str) else json.dumps(value, indent=1, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise ContextError(f"context `{entry_id}` ({kind}) returned something JSON cannot hold: {exc}") from exc
        if len(text) > MAX_ENTRY_CHARS:
            raise ContextError(
                f"context `{entry_id}` is {len(text)} characters, over the {MAX_ENTRY_CHARS} limit: narrow it"
            )
        write_json(output_dir / f"{entry_id}.json", {
            "schema_version": 1, "id": entry_id, "kind": kind, "entry": entry, "value": value,
        })
        resolved.append(ResolvedEntry(id=entry_id, kind=kind, description=entry.get("description") or "", text=text))
    return resolved


def _run_command(entry_id: str, command: list[str], repository: Path, sandbox: Any) -> Any:
    argv, env = sandbox.wrap(command, repository) if sandbox is not None else (command, None)
    try:
        completed = subprocess.run(
            argv, cwd=repository, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS, env=env,
        )
    except FileNotFoundError as exc:
        raise ContextError(f"context `{entry_id}`: command not found: {command[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ContextError(f"context `{entry_id}`: timed out after {COMMAND_TIMEOUT_SECONDS}s") from exc
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout).strip()[-800:]
        raise ContextError(f"context `{entry_id}`: `{' '.join(command)}` exited {completed.returncode}\n{tail}")
    try:
        return json.loads(completed.stdout)
    except ValueError as exc:
        raise ContextError(f"context `{entry_id}`: `{' '.join(command)}` did not print JSON: {exc}") from exc


def provide_for_run(
    task_document: dict[str, Any], repository: Path, run_dir: Path, sandbox: Any = None,
) -> list[ResolvedEntry]:
    """What every adapter calls before dispatch: the task's context entries, provided from the live checkout's
    manifest and escape-ai's registry (with the run's extensions loaded), recorded under `<run>/context/`."""
    from esc_exec.extensions import default_registry
    from esc_exec.manifests import repository_manifest_path
    from esc_exec.yaml_io import load_yaml

    if not task_document.get("context"):
        return []
    manifest_path = repository_manifest_path(repository)
    manifest = load_yaml(manifest_path) if manifest_path.is_file() else {}
    return resolve(task_document, manifest or {}, default_registry(), repository, run_dir / "context", sandbox)
