"""A task's `context:` entries: what escape-ai hands the agent up front instead of telling it, in prose, what to read.

esc-ai-orchestrator plan/active/extension-api.md, step 5. A task lists entries:

    context:
      - id: rules                       # unique in the task; names the entry in the prompt and the run record
        kind: command                   # the core's kind
        command: rules                  # a `context_commands` entry of the repository manifest
        args: [--subject, physics]      # appended to that command
        description: The rules that apply to this paper
      - id: checks
        kind: acme:rules                # an extension's provider (esc_exec.extensions), with its own params
        params: {paper: p1}

`command`: the repository declares the command (`esc-execution.yaml` `context_commands: [{id, command}]`), so it is
part of the command surface the operator approves (esc_exec.trust); a task only picks one and adds arguments. It
runs in the live checkout, inside the run's sandbox, like a gate, and must print JSON.

An extension's kind calls its provider's `provide(ContextRequest)`, which returns anything JSON can hold.

Each entry's result is written to the run directory (`context/<id>.json`) and put in the prompt in full, in the
task's order. An entry larger than MAX_ENTRY_CHARS is an error rather than a silently truncated context.

This module is the core half (shapes, checks, the prompt section); providing the entries, which runs commands, is
esc_exec.context_providers.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from esc_exec.extensions import Registry

CORE_KINDS = ("command",)
MAX_ENTRY_CHARS = 300_000
_ID = re.compile(r"^[a-z][a-z0-9_-]*$")
_EXTENSION_KIND = re.compile(r"^[a-z][a-z0-9_-]*:[a-z][a-z0-9_-]*$")


class ContextError(RuntimeError):
    """A context entry could not be provided; the message names the entry."""


@dataclass(frozen=True)
class ContextRequest:
    """What an extension's context provider is given."""

    entry_id: str
    params: dict[str, Any]
    repository: Path
    task: dict[str, Any]  # the whole task document


@dataclass(frozen=True)
class ResolvedEntry:
    id: str
    kind: str
    description: str
    text: str  # what goes in the prompt


def context_commands(manifest: dict[str, Any]) -> dict[str, list[str]]:
    """The repository manifest's `context_commands`, by id (malformed entries are left to `manifest_errors`)."""
    commands = {}
    for entry in manifest.get("context_commands") or []:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and isinstance(entry.get("command"), list):
            commands[entry["id"]] = [str(part) for part in entry["command"]]
    return commands


def manifest_errors(manifest: dict[str, Any]) -> list[str]:
    declared = manifest.get("context_commands")
    if declared is None:
        return []
    if not isinstance(declared, list):
        return ["context_commands must be a list of {id, command}"]
    errors, seen = [], set()
    for index, entry in enumerate(declared):
        where = f"context_commands[{index}]"
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not _ID.match(entry["id"]):
            errors.append(f"{where}: needs an id such as `rules`")
            continue
        command = entry.get("command")
        if not isinstance(command, list) or not command or not all(isinstance(part, str) and part for part in command):
            errors.append(f"{where}: command must be a non-empty list of strings")
        if entry["id"] in seen:
            errors.append(f"{where}: id `{entry['id']}` is declared twice")
        seen.add(entry["id"])
    return errors


def entry_blockers(task_document: dict[str, Any], manifest: dict[str, Any], registry: Registry) -> list[str]:
    """Everything wrong with a task's `context:` that can be known without running anything: checked before
    dispatch (and by `task doctor`), after the run's extensions are loaded."""
    entries = task_document.get("context")
    if entries is None:
        return []
    if not isinstance(entries, list):
        return ["task context must be a list of entries"]
    commands = context_commands(manifest)
    blockers, seen = [], set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not _ID.match(entry["id"]):
            blockers.append(f"context[{index}]: needs an id such as `rules`")
            continue
        entry_id, kind = entry["id"], entry.get("kind")
        where = f"context `{entry_id}`"
        if entry_id in seen:
            blockers.append(f"{where}: the id is used twice")
        seen.add(entry_id)
        description = entry.get("description")
        if description is not None and not isinstance(description, str):
            blockers.append(f"{where}: description must be text")
        if kind == "command":
            if entry.get("command") not in commands:
                declared = ", ".join(sorted(commands)) or "none"
                blockers.append(
                    f"{where}: `{entry.get('command')}` is not one of the repository's context_commands ({declared})"
                )
            args = entry.get("args", [])
            if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                blockers.append(f"{where}: args must be a list of strings")
        elif isinstance(kind, str) and _EXTENSION_KIND.match(kind):
            if kind not in registry.context_providers:
                blockers.append(f"{where}: no loaded extension provides `{kind}`")
            params = entry.get("params", {})
            if not isinstance(params, dict):
                blockers.append(f"{where}: params must be a mapping")
        else:
            blockers.append(f"{where}: kind must be `command` or an extension's provider (`name:provider`)")
    return blockers


def prompt_lines(resolved: list[ResolvedEntry]) -> list[str]:
    """The prompt section for the resolved entries; empty when the task has none."""
    if not resolved:
        return []
    lines = ["Task context, provided by escape-ai for this task: use it as given instead of looking for it."]
    for entry in resolved:
        heading = f"--- context `{entry.id}`" + (f": {entry.description}" if entry.description else "") + " ---"
        lines += [heading, entry.text]
    lines.append("--- end of task context ---")
    return lines
