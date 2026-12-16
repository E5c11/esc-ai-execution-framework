"""The extension registry: the work types, stages and context providers escape-ai can run.

esc-ai-orchestrator's plan/active/extension-api.md, step 2. Everything escape-ai runs is registered here through one
API, `ExtensionAPI`: the core's own work types and stages (registered by `esc_exec.procedures` when it is imported)
and, once discovery lands (step 3), those of each enabled extension package. Using the same API for the core means
every run exercises it.

Names: the core's names are bare (`verify`, `feature`); an extension's are prefixed with its name (`acme:review`), so
two extensions, or an extension and the core, cannot collide. A clash is an error when the name is registered.

The procedure contract (esc-ai-orchestrator VISION.md) is checked when a work type is registered, not when it runs,
so a work type that breaks it never exists:

- its stages are non-empty, unique, and every one is registered (an unregistered look-alike `verify` is refused);
- it ends with the core's `report`;
- a read-only work type has no `implement`; any other has `implement` followed later by the core's `verify`.

This module imports nothing else from esc_exec, so it can be imported first and alone.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Literal

API_VERSION = "1.0"

StageKind = Literal["gate", "question", "action"]
StageInteraction = Literal["fixed", "variable"]

CORE = "core"  # the source of everything the core registers; not a valid extension name

_NAME = re.compile(r"^[a-z][a-z0-9_-]*$")


class RegistrationError(ValueError):
    """A name is malformed or already taken."""


class ContractError(ValueError):
    """A work type breaks the procedure contract."""


@dataclass(frozen=True)
class Stage:
    """
    One step of a work type's procedure.

    mandatory is always True in v1 -- there is no lever yet for an optional stage,
    deliberately (see BLA-48's non-goals). The field exists so callers can rely on
    `stage.mandatory` rather than assuming presence-in-a-procedure implies it.

    interaction is "fixed" (never affected by role/autonomy_preference -- always
    runs the same way for everyone) or "variable" (role controls whether the human
    is asked or the system auto-resolves; the stage itself still always runs).

    maps_to documents the existing esc_exec primitive (or orchestrator function,
    prefixed accordingly) this stage is built on, or "new" if no primitive exists
    yet. It is a plain string, not an import.
    """

    name: str
    kind: StageKind
    interaction: StageInteraction
    maps_to: str
    mandatory: bool = True


StageHook = Callable[[Any], Any]


@dataclass(frozen=True)
class StageHooks:
    """An extension stage's behaviour: called with the run's context (esc-ai-orchestrator's RunContext: contracts,
    repository, run directory, `changed_root` (the tree the agent changed), plan, ...) before dispatch and after it, in procedure order. A hook returns None when
    the stage passes, or a list of blockers: a `before` hook's stop the run before the agent is dispatched, an
    `after` hook's fail it. The core's own stages are run by the runtime (STAGE_RUNNERS) and register no hooks."""

    before: StageHook | None = None
    after: StageHook | None = None


@dataclass(frozen=True)
class WorkType:
    name: str
    stages: tuple[Stage, ...]
    read_only: bool
    source: str


@dataclass(frozen=True)
class ContextProvider:
    """Something that adds to an agent's context for a task's `context:` entry of this kind (step 5 defines the
    call). Registered now so the names are reserved and clash-checked with everything else."""

    name: str
    provide: Callable[..., Any]
    source: str


class Registry:
    def __init__(self) -> None:
        self.stages: dict[str, Stage] = {}
        self.stage_hooks: dict[str, StageHooks] = {}
        self.stage_sources: dict[str, str] = {}
        self.work_types: dict[str, WorkType] = {}
        self.context_providers: dict[str, ContextProvider] = {}
        self.extensions: dict[str, str] = {}  # loaded extension name -> "package version"

    def api(self, source: str) -> ExtensionAPI:
        """The API one source registers through: `CORE` for the core, otherwise the extension's name, which is the
        prefix of everything it registers."""
        if source != CORE and not _NAME.match(source):
            raise RegistrationError(f"extension name {source!r} must match {_NAME.pattern}")
        return ExtensionAPI(self, source)

    def procedure_for(self, work_type: str) -> tuple[Stage, ...]:
        if work_type not in self.work_types:
            raise ValueError(f"work_type must be one of: {', '.join(self.work_types)}")
        return self.work_types[work_type].stages

    def procedures(self, source: str | None = None) -> dict[str, tuple[Stage, ...]]:
        """Each work type's stages, in registration order; only `source`'s when given."""
        return {
            name: work_type.stages
            for name, work_type in self.work_types.items()
            if source is None or work_type.source == source
        }


class ExtensionAPI:
    """What `register(api)` receives. Every name passed in is bare; the registry stores it prefixed with the source's
    name (except for the core)."""

    def __init__(self, registry: Registry, source: str) -> None:
        self._registry = registry
        self.source = source
        self.api_version = API_VERSION

    def stage(
        self,
        name: str,
        kind: StageKind,
        *,
        interaction: StageInteraction = "fixed",
        maps_to: str | None = None,
        before: StageHook | None = None,
        after: StageHook | None = None,
    ) -> Stage:
        full = self._full_name(name, self._registry.stages, "stage")
        if kind not in ("gate", "question", "action"):
            raise RegistrationError(f"stage {full!r}: kind must be gate, question or action")
        if interaction not in ("fixed", "variable"):
            raise RegistrationError(f"stage {full!r}: interaction must be fixed or variable")
        if self.source != CORE:
            if before is None and after is None:
                raise RegistrationError(f"stage {full!r}: an extension stage needs a before or after hook")
            if kind == "gate" and interaction != "fixed":
                raise RegistrationError(f"stage {full!r}: an extension's gate must be fixed, never auto-resolved")
        stage = Stage(name=full, kind=kind, interaction=interaction, maps_to=maps_to or f"extension {self.source}")
        self._registry.stages[full] = stage
        self._registry.stage_sources[full] = self.source
        if before is not None or after is not None:
            self._registry.stage_hooks[full] = StageHooks(before=before, after=after)
        return stage

    def work_type(self, name: str, stages: Iterable[Stage | str], *, read_only: bool = False) -> WorkType:
        full = self._full_name(name, self._registry.work_types, "work type")
        resolved = tuple(self._resolve_stage(stage, full) for stage in stages)
        _check_contract(full, resolved, read_only, self._registry)
        work_type = WorkType(name=full, stages=resolved, read_only=read_only, source=self.source)
        self._registry.work_types[full] = work_type
        return work_type

    def context_provider(self, name: str, provide: Callable[..., Any]) -> ContextProvider:
        full = self._full_name(name, self._registry.context_providers, "context provider")
        if not callable(provide):
            raise RegistrationError(f"context provider {full!r}: provide must be callable")
        provider = ContextProvider(name=full, provide=provide, source=self.source)
        self._registry.context_providers[full] = provider
        return provider

    def _full_name(self, name: str, taken: dict[str, Any], what: str) -> str:
        if not isinstance(name, str) or not _NAME.match(name):
            raise RegistrationError(f"{what} name {name!r} must match {_NAME.pattern} (the prefix is added for you)")
        full = name if self.source == CORE else f"{self.source}:{name}"
        if full in taken:
            raise RegistrationError(f"{what} {full!r} is already registered")
        return full

    def _resolve_stage(self, stage: Stage | str, work_type: str) -> Stage:
        """A stage by object or by name. A bare name means this extension's own stage if it has one, else the
        core's; another extension's stage is named in full (`other:name`)."""
        stages = self._registry.stages
        if isinstance(stage, Stage):
            if stages.get(stage.name) is not stage:
                raise ContractError(f"work type {work_type!r}: stage {stage.name!r} is not a registered stage")
            return stage
        if not isinstance(stage, str):
            raise ContractError(f"work type {work_type!r}: a stage is a Stage or a name, not {stage!r}")
        candidates = [stage] if ":" in stage else ([f"{self.source}:{stage}"] if self.source != CORE else []) + [stage]
        for candidate in candidates:
            if candidate in stages:
                return stages[candidate]
        raise ContractError(f"work type {work_type!r}: no stage named {stage!r}")


def _check_contract(name: str, stages: tuple[Stage, ...], read_only: bool, registry: Registry) -> None:
    if not stages:
        raise ContractError(f"work type {name!r} has no stages")
    names = [stage.name for stage in stages]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise ContractError(f"work type {name!r} repeats stages: {', '.join(duplicates)}")

    def core(stage_name: str) -> Stage | None:
        stage = registry.stages.get(stage_name)
        return stage if stage is not None and registry.stage_sources.get(stage_name) == CORE else None

    report, implement, verify = core("report"), core("implement"), core("verify")
    if report is None or stages[-1] is not report:
        raise ContractError(f"work type {name!r} must end with the core's report stage")
    if read_only:
        if implement is not None and implement in stages:
            raise ContractError(f"work type {name!r} is read-only and must not include implement")
        return
    if implement is None or implement not in stages:
        raise ContractError(f"work type {name!r} changes the repository and must include implement")
    if verify is None or verify not in stages[stages.index(implement) + 1:]:
        raise ContractError(f"work type {name!r} must run the core's verify after implement")


# The one registry escape-ai runs from. The core's work types and stages are in it once `esc_exec.procedures` has
# been imported; use `default_registry()` rather than this name to be sure of that.
REGISTRY = Registry()


def default_registry() -> Registry:
    import esc_exec.procedures  # noqa: F401  (registers the core)

    return REGISTRY
