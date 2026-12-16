"""Finding, approving and loading extensions (esc-ai-orchestrator plan/active/extension-api.md, step 3).

An extension is an installed Python package that names a `register(api)` function under the entry-point group
`esc_ai.extensions`; the entry point's name is the extension's name and the prefix of everything it registers. Being
installed is not enough to run. The gates, in the order they apply:

1. **Enabled by name.** Only an extension the operator enabled (`esc-exec extensions enable <name>`) is imported.
   Anything else installed under the group -- a package pulled in as a dependency, say -- is listed, never imported.
2. **Pinned to its code.** Enabling records the distribution's version and a fingerprint of the extension's code
   (every file under its top-level package, found without importing it). If either changes, the extension is not
   loaded until it is enabled again.
3. **Per repository.** An approval names the repositories the extension may serve; `require_enabled_for` refuses
   any other (the runtime calls it at dispatch, step 4). A repository can never enable anything itself.
4. **The core's rules at load.** The extension must declare the API it was built for (`ESC_AI_API = "1.0"` in the
   entry point's module: the same major version, a minor no newer than this one), and everything it registers
   passes the registry's checks (esc_exec.extensions: names, clashes, the procedure contract). A failure registers
   nothing: the registry is left exactly as it was.

Approvals are machine-local (`<registry dir>/extensions.json`), outside every sandbox, like repository trust
(esc_exec.trust), so an agent cannot enable or re-pin an extension. What the gates do not do: once enabled, an
extension's Python runs inside escape-ai with its rights, and the fingerprint covers the extension's own package, not
the packages it depends on. Running extension code in a separate sandboxed process is a later step.
"""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from typing import Any, Callable, Iterable

from esc_exec.extensions import API_VERSION, CORE, Registry
from esc_exec.json_io import write_private_text

ENTRY_POINT_GROUP = "esc_ai.extensions"
_API = re.compile(r"^(\d+)\.(\d+)$")
_REPOSITORY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_REQUIREMENT = re.compile(r"^\s*([a-z][a-z0-9_-]*)\s*(?:(>=|==)\s*(\d+(?:\.\d+)*))?\s*$")


class ExtensionError(RuntimeError):
    """An extension cannot be enabled, loaded or used here; the message says why and what to do."""


@dataclass(frozen=True)
class Installed:
    """One `esc_ai.extensions` entry point of an installed distribution."""

    name: str
    value: str  # "module:register"
    package: str
    version: str

    @property
    def module(self) -> str:
        return self.value.split(":", 1)[0].strip()


@dataclass(frozen=True)
class CodeFingerprint:
    fingerprint: str
    files: int
    location: str


@dataclass
class LoadReport:
    loaded: list[str] = field(default_factory=list)
    problems: dict[str, str] = field(default_factory=dict)


# --- discovery -----------------------------------------------------------------------------------------------------

def installed(distributions: Iterable[metadata.Distribution] | None = None) -> list[Installed]:
    """Every installed extension entry point, without importing anything. Two distributions may claim the same name;
    both are listed and neither can be enabled until one is removed."""
    found = []
    for distribution in (metadata.distributions() if distributions is None else distributions):
        for entry_point in distribution.entry_points:
            if entry_point.group == ENTRY_POINT_GROUP:
                found.append(Installed(
                    name=entry_point.name, value=entry_point.value,
                    package=distribution.metadata["Name"] or "?", version=distribution.version or "?",
                ))
    return sorted(found, key=lambda item: (item.name, item.package))


def _only(name: str, available: list[Installed]) -> Installed:
    matches = [item for item in available if item.name == name]
    if not matches:
        raise ExtensionError(f"no installed package provides the extension `{name}`")
    if len(matches) > 1:
        packages = ", ".join(f"{item.package} {item.version}" for item in matches)
        raise ExtensionError(f"the extension `{name}` is provided by more than one package ({packages}); uninstall all but one")
    return matches[0]


def code_fingerprint(item: Installed) -> CodeFingerprint:
    """A hash over every file of the extension's top-level package (or single module), located without executing it,
    plus the distribution's name and version. Compiled caches are left out: they are regenerated, not authored."""
    top = item.module.split(".", 1)[0]
    try:
        spec = importlib.util.find_spec(top)
    except (ImportError, ValueError) as exc:
        raise ExtensionError(f"cannot locate the code of `{item.name}` ({top}): {exc}") from exc
    if spec is None:
        raise ExtensionError(f"cannot locate the code of `{item.name}`: no module `{top}`")
    if spec.submodule_search_locations:
        roots = [Path(location) for location in spec.submodule_search_locations]
        files = sorted(
            (path for root in roots for path in root.rglob("*")
             if path.is_file() and "__pycache__" not in path.parts and path.suffix not in (".pyc", ".pyo")),
        )
        base = roots[0]
    elif spec.origin and Path(spec.origin).is_file():
        files, base = [Path(spec.origin)], Path(spec.origin).parent
    else:
        raise ExtensionError(f"cannot locate the code of `{item.name}`: `{top}` has no files on disk")
    digest = hashlib.sha256(f"{item.package}\0{item.version}\0".encode())
    for path in files:
        try:
            relative = path.relative_to(base).as_posix()
        except ValueError:
            relative = path.as_posix()
        digest.update(relative.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return CodeFingerprint(fingerprint=digest.hexdigest(), files=len(files), location=str(base))


# --- approvals -----------------------------------------------------------------------------------------------------

def approvals_path(registry_path: Path) -> Path:
    return registry_path.parent / "extensions.json"


def approvals(registry_path: Path) -> dict[str, dict[str, Any]]:
    try:
        document = json.loads(approvals_path(registry_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    records = document.get("extensions") if isinstance(document, dict) else None
    return records if isinstance(records, dict) else {}


def _save(registry_path: Path, records: dict[str, dict[str, Any]]) -> None:
    text = json.dumps({"extensions": records}, indent=2, sort_keys=True) + "\n"
    write_private_text(approvals_path(registry_path), text)


def status(registry_path: Path, item: Installed) -> tuple[str, str]:
    """`("enabled" | "not enabled" | "changed", detail)` for an installed extension."""
    record = approvals(registry_path).get(item.name)
    if record is None:
        return "not enabled", "installed, never enabled: never imported"
    try:
        current = code_fingerprint(item)
    except ExtensionError as exc:
        return "changed", str(exc)
    if record.get("package") != item.package or record.get("version") != item.version:
        return "changed", (f"approved {record.get('package')} {record.get('version')}, installed "
                           f"{item.package} {item.version}: enable it again")
    if record.get("fingerprint") != current.fingerprint:
        return "changed", "its code changed since you approved it: enable it again"
    repositories = ", ".join(record.get("repositories") or []) or "no repository"
    return "enabled", f"for {repositories}; approved {record.get('approved_at', '?')}"


def enable(registry_path: Path, item: Installed, seen: CodeFingerprint, repositories: Iterable[str]) -> dict[str, Any]:
    """Record the operator's approval of exactly the code they were shown (`seen`), for `repositories`. Re-enabling
    the same code adds repositories; enabling changed code replaces the record, so a repository approved for the old
    code must be named again."""
    repositories = list(dict.fromkeys(repositories))
    if not repositories:
        raise ExtensionError("name at least one repository the extension may serve (--repository)")
    for repository_id in repositories:
        if not _REPOSITORY_ID.match(repository_id):
            raise ExtensionError(f"not a repository id: {repository_id!r}")
    if code_fingerprint(item).fingerprint != seen.fingerprint:
        raise ExtensionError(f"the code of `{item.name}` changed while you were reviewing it; run again")
    records = approvals(registry_path)
    previous = records.get(item.name) or {}
    if previous.get("fingerprint") == seen.fingerprint and previous.get("version") == item.version:
        repositories = list(dict.fromkeys([*(previous.get("repositories") or []), *repositories]))
    record = {
        "package": item.package,
        "version": item.version,
        "entry_point": item.value,
        "fingerprint": seen.fingerprint,
        "files": seen.files,
        "repositories": repositories,
        "approved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    records[item.name] = record
    _save(registry_path, records)
    return record


def disable(registry_path: Path, name: str, repositories: Iterable[str] = ()) -> str:
    """Withdraw the approval for some repositories, or (none named) entirely. Returns what happened."""
    records = approvals(registry_path)
    record = records.get(name)
    if record is None:
        return "not enabled"
    remove = set(repositories)
    if remove:
        record["repositories"] = [r for r in record.get("repositories") or [] if r not in remove]
    if not remove or not record["repositories"]:
        del records[name]
        _save(registry_path, records)
        return "disabled"
    _save(registry_path, records)
    return "narrowed"


def require_enabled_for(registry_path: Path, source: str, repository_id: str) -> None:
    """Gate 3: refuse work from `source` (an extension name, or the core) in a repository it is not enabled for."""
    if source == CORE:
        return
    record = approvals(registry_path).get(source)
    if record is None:
        raise ExtensionError(f"the extension `{source}` is not enabled: esc-exec extensions enable {source} --repository {repository_id}")
    if repository_id not in (record.get("repositories") or []):
        raise ExtensionError(
            f"the extension `{source}` is not enabled for `{repository_id}`: "
            f"esc-exec extensions enable {source} --repository {repository_id}"
        )


# --- what a repository needs (step 4) --------------------------------------------------------------------------------

@dataclass(frozen=True)
class Requirement:
    name: str
    operator: str | None = None  # ">=" or "=="
    version: str | None = None

    def __str__(self) -> str:
        return f"{self.name}{self.operator or ''}{self.version or ''}"

    def satisfied_by(self, version: str) -> bool:
        if self.operator is None:
            return True
        have, want = _numeric(version), _numeric(self.version or "")
        if have is None or want is None:
            return False
        width = max(len(have), len(want))
        have, want = have + (0,) * (width - len(have)), want + (0,) * (width - len(want))
        return have >= want if self.operator == ">=" else have == want


def _numeric(version: str) -> tuple[int, ...] | None:
    parts = version.split(".")
    return tuple(int(part) for part in parts) if all(part.isdigit() for part in parts) else None


def parse_requirement(entry: object) -> Requirement:
    """`name`, `name>=1.2` or `name==1.2.0`, as a repository's `esc-execution.yaml` `extensions:` lists it."""
    match = _REQUIREMENT.match(entry) if isinstance(entry, str) else None
    if match is None:
        raise ValueError(f"{entry!r} is not an extension requirement such as `acme` or `acme>=1.2`")
    return Requirement(match.group(1), match.group(2), match.group(3))


def work_type_source(work_type: str | None) -> str:
    """The extension a work type belongs to (`acme:audit` -> `acme`), or the core."""
    return work_type.split(":", 1)[0] if isinstance(work_type, str) and ":" in work_type else CORE


def extension_blockers(
    registry_path: Path, registry: Registry, repository_id: str, declared: list[object] | None, work_type: str | None,
    available: list[Installed] | None = None, import_module: Callable[[str], Any] | None = None,
    context_kinds: Iterable[str] = (),
) -> list[str]:
    """Everything that stops a run of `work_type` in `repository_id` on extension grounds, after loading every
    enabled extension into `registry` (idempotent). Empty when the run may go ahead.

    An extension is needed by a run that uses it: the task's work type is the extension's, or one of its context
    entries (`context_kinds`) is the extension's provider. For each one used:

    - the repository must declare it (esc-execution.yaml `extensions:`): a task cannot pull in an extension its
      repository did not ask for;
    - it is installed once, the declared version, enabled for this repository (gate 3) at the approved code (gate 2),
      and loaded (gate 4); the work type it names exists.

    A declared extension a run does not use is not checked, so declaring one never stops a repository's other work
    on a machine that does not have it.
    """
    available = installed() if available is None else available
    report = load_enabled(registry_path, registry, available, import_module)
    blockers = []
    requirements: dict[str, Requirement] = {}
    for entry in declared or []:
        try:
            requirement = parse_requirement(entry)
        except ValueError as exc:
            blockers.append(f"esc-execution.yaml extensions: {exc}")
            continue
        requirements[requirement.name] = requirement
    used: dict[str, str] = {}  # extension -> what uses it
    if work_type_source(work_type) != CORE:
        used[work_type_source(work_type)] = f"work type `{work_type}`"
    for kind in context_kinds:
        if isinstance(kind, str) and ":" in kind:
            used.setdefault(kind.split(":", 1)[0], f"context kind `{kind}`")
    for name, user in used.items():
        requirement = requirements.get(name)
        if requirement is None:
            blockers.append(
                f"{user} belongs to the extension `{name}`, which this repository does not declare "
                f"(esc-execution.yaml extensions:)"
            )
            continue
        try:
            item = _only(name, available)
        except ExtensionError as exc:
            blockers.append(f"{exc}; this repository needs `{requirement}`")
            continue
        if not requirement.satisfied_by(item.version):
            blockers.append(f"this repository needs `{requirement}`; installed is {item.package} {item.version}")
            continue
        try:
            require_enabled_for(registry_path, name, repository_id)
        except ExtensionError as exc:
            blockers.append(str(exc))
            continue
        if name in report.problems:
            blockers.append(report.problems[name])
        elif name not in registry.extensions:
            blockers.append(f"`{name}` is enabled but was not loaded")
        elif work_type_source(work_type) == name and work_type not in registry.work_types:
            blockers.append(f"the extension `{name}` has no work type `{work_type}`")
    return blockers


# --- loading -------------------------------------------------------------------------------------------------------

def api_compatible(required: object) -> bool:
    """`required` is the `major.minor` an extension was built for: loadable by this API when the majors match and its
    minor is no newer (minor versions only add)."""
    ours = _API.match(API_VERSION)
    theirs = _API.match(required) if isinstance(required, str) else None
    if ours is None or theirs is None:
        return False
    return theirs.group(1) == ours.group(1) and int(theirs.group(2)) <= int(ours.group(2))


def _snapshot(registry: Registry) -> dict[str, Any]:
    return {key: copy.copy(value) for key, value in vars(registry).items()}


def _restore(registry: Registry, snapshot: dict[str, Any]) -> None:
    for key, value in snapshot.items():
        setattr(registry, key, value)


def load_one(registry: Registry, item: Installed, import_module: Callable[[str], Any] | None = None) -> None:
    """Import one extension and let it register (gate 4). Atomic: on any failure the registry is left as it was and
    ExtensionError says why. Call only for an extension the gates above have passed."""
    import_module = import_module or importlib.import_module
    module_name, _, attribute = item.value.partition(":")
    try:
        module = import_module(module_name.strip())
    except Exception as exc:  # an extension's import can fail any way at all
        raise ExtensionError(f"`{item.name}` failed to import: {type(exc).__name__}: {exc}") from exc
    required = getattr(module, "ESC_AI_API", None)
    if not api_compatible(required):
        raise ExtensionError(
            f"`{item.name}` was built for extension API {required!r}; this escape-ai provides {API_VERSION}"
            if required is not None else
            f"`{item.name}` does not declare the extension API it was built for (ESC_AI_API = \"{API_VERSION}\")"
        )
    register = module
    for part in (attribute.strip() or "register").split("."):
        register = getattr(register, part, None)
    if not callable(register):
        raise ExtensionError(f"`{item.name}`: {item.value} is not a callable register(api)")
    snapshot = _snapshot(registry)
    try:
        register(registry.api(item.name))
    except Exception as exc:
        _restore(registry, snapshot)
        raise ExtensionError(f"`{item.name}` was not loaded: {type(exc).__name__}: {exc}") from exc
    registry.extensions[item.name] = f"{item.package} {item.version}"


def load_enabled(
    registry_path: Path, registry: Registry, available: list[Installed] | None = None,
    import_module: Callable[[str], Any] | None = None,
) -> LoadReport:
    """Load every enabled extension whose code is still the approved code. Nothing else is imported. A problem with
    one extension is reported and skips only that one."""
    available = installed() if available is None else available
    report = LoadReport()
    for name in sorted(approvals(registry_path)):
        try:
            item = _only(name, available)
            state, detail = status(registry_path, item)
            if state != "enabled":
                raise ExtensionError(f"`{name}` is not loaded: {detail}")
            if name in registry.extensions:
                report.loaded.append(name)  # already in this registry
                continue
            load_one(registry, item, import_module)
            report.loaded.append(name)
        except ExtensionError as exc:
            report.problems[name] = str(exc)
    return report


def trial_registry() -> Registry:
    """A copy of escape-ai's registry (the core and whatever is loaded) to load into without changing the real one."""
    from esc_exec.extensions import default_registry

    trial = Registry()
    _restore(trial, _snapshot(default_registry()))
    return trial


def find(name: str, available: list[Installed] | None = None) -> Installed:
    return _only(name, installed() if available is None else available)
