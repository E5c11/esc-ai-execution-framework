from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any

from esc_exec.model import ManifestState, ValidationResult
from esc_exec.yaml_io import load_yaml, write_yaml


# Framework IDs that were renamed after routes/manifests may already reference the old
# name. Kept so a stale reference gets an exact repair action instead of either a
# generic "not registered" error or a silently tolerated second identity.
RENAMED_FRAMEWORK_IDS: dict[str, str] = {
    "esc-ai-framework": "esc-ai-architecture-framework",
}

# The catalog's previous filename. system.yaml replaces it; migrate_legacy_registry
# is the explicit, non-interactive path from one to the other -- never automatic.
LEGACY_REGISTRY_FILENAME = "repositories.yaml"


def default_registry_path() -> Path:
    override = os.environ.get("ESC_AI_REGISTRY")
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        return base / "esc-ai" / "system.yaml"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "esc-ai" / "system.yaml"
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "esc-ai" / "system.yaml"


def empty_registry() -> dict[str, Any]:
    return {"schema_version": 1, "repositories": {}, "frameworks": {}, "ecosystems": {}}


def read_registry(path: Path) -> dict[str, Any]:
    return load_yaml(path) if path.exists() else empty_registry()


def migrate_legacy_registry(new_path: Path) -> Path | None:
    """
    Migrate a legacy repositories.yaml sibling into new_path (system.yaml), explicitly
    and only when asked -- never as a side effect of reading or resolving a route.

    Returns new_path on a successful migration, or None if there was nothing to do
    (new_path already exists, or no legacy file was found beside it).
    """
    if new_path.exists():
        return None
    legacy_path = new_path.parent / LEGACY_REGISTRY_FILENAME
    if not legacy_path.exists():
        return None
    data = load_yaml(legacy_path)
    data.setdefault("schema_version", 1)
    write_yaml(new_path, data)
    return new_path


def add_route(path: Path, category: str, route_id: str, target: Path) -> None:
    data = read_registry(path)
    data.setdefault("schema_version", 1)
    routes = data.setdefault(category, {})
    routes[route_id] = {"path": str(target.expanduser().resolve())}
    write_yaml(path, data)


def add_ecosystem(path: Path, name: str, repository_ids: list[str]) -> None:
    data = read_registry(path)
    data.setdefault("schema_version", 1)
    ecosystems = data.setdefault("ecosystems", {})
    ecosystems[name] = {"repositories": list(repository_ids)}
    write_yaml(path, data)


# The providers currently offered. Extensible later (see native-cli-provider-
# adapters.md's community-adapter goal) -- not a hard ceiling, just today's known
# set, so an unrecognized name fails loudly instead of being silently accepted and
# then failing later at task-run time.
#
# gemini deliberately excluded as of 2026-07-19 -- see
# plan/reintroduce-gemini-provider.md. Not removed because nothing works for it:
# Antigravity's subscription billing is confirmed real, but three live attempts all
# failed to reliably execute a given headless task. Removed for picker simplicity
# (nothing offered doesn't work), which also means the separately-working, unrelated
# OpenCode API-key route for gemini isn't offered right now either -- a deliberate
# trade, not a technical necessity; see that doc before re-adding either route.
KNOWN_PROVIDERS: tuple[str, ...] = ("claude", "openai")

# Claude (ClaudeCodeAdapter) and OpenAI (CodexAdapter, via `codex exec`) both have a
# verified first-party subscription-route adapter -- see native-cli-provider-
# adapters.md.
SUBSCRIPTION_CAPABLE_PROVIDERS: tuple[str, ...] = ("claude", "openai")

PROVIDER_ROUTES: tuple[str, ...] = ("subscription", "api-key")


def set_provider(path: Path, provider_id: str, route: str) -> None:
    """
    Record a provider connection and make it the active one -- lazy, per-provider, one
    at a time (see native-cli-provider-adapters.md open question 5: asked once, per
    provider, not a global upfront wizard). There is no per-task provider override yet;
    `active` is the whole model until that's designed.
    """
    if provider_id not in KNOWN_PROVIDERS:
        raise ValueError(f"unknown provider `{provider_id}`; known providers: {', '.join(KNOWN_PROVIDERS)}")
    if route not in PROVIDER_ROUTES:
        raise ValueError(f"route must be one of {PROVIDER_ROUTES}")
    if route == "subscription" and provider_id not in SUBSCRIPTION_CAPABLE_PROVIDERS:
        raise ValueError(f"`{provider_id}` has no subscription-route adapter yet; use route=api-key")
    data = read_registry(path)
    data.setdefault("schema_version", 1)
    providers = data.setdefault("providers", {})
    providers[provider_id] = {"route": route}
    providers["active"] = provider_id
    write_yaml(path, data)


def active_provider(path: Path) -> dict[str, Any] | None:
    """None means no provider has been connected yet -- callers must not invent a
    default; see escape_ai_cli.py's lazy first-use prompt."""
    providers = read_registry(path).get("providers", {})
    active_id = providers.get("active")
    if not active_id or active_id not in providers:
        return None
    return {"id": active_id, **providers[active_id]}


def set_default_policy(path: Path, profile_id: str) -> None:
    """
    Records which named policy profile a task starts from by default (see
    plan/done/configure-system-policy-profiles.md) -- a single scalar field, not a
    nested mapping like providers, since only one default is ever active at a
    time. The universe of valid profile ids is owned by the orchestrator's own
    named-profile set, not this module: validate_registry below only checks this
    is a non-empty string, the same discipline already applied to
    credentials.provider, which is also a pointer this module doesn't resolve.
    """
    if not profile_id or not profile_id.strip():
        raise ValueError("profile_id must be a non-empty string")
    data = read_registry(path)
    data.setdefault("schema_version", 1)
    data["default_policy"] = profile_id
    write_yaml(path, data)


def default_policy_id(path: Path) -> str | None:
    """None means no default has been configured yet -- callers must not invent
    one; see escape_ai_cli.py's resolve_default_policy fallback."""
    value = read_registry(path).get("default_policy")
    return value if isinstance(value, str) and value.strip() else None


HOOK_EVENTS: tuple[str, ...] = ("on_run_complete",)


def run_hook_command(path: Path, event: str) -> list[str] | None:
    """
    The machine-local command (an argument list) configured for `event` under `hooks`, or None. Machine-local on
    purpose: how a person wants to hear that a run finished (a desktop notification, a message to another machine)
    belongs to the machine, not to any repository.
    """
    if event not in HOOK_EVENTS:
        raise ValueError(f"unknown hook event `{event}`; known events: {', '.join(HOOK_EVENTS)}")
    command = (read_registry(path).get("hooks") or {}).get(event)
    return list(command) if command else None


def _hooks_errors(hooks: Any) -> list[str]:
    if hooks is None:
        return []
    if not isinstance(hooks, dict):
        return ["hooks must be a mapping of event to command"]
    messages: list[str] = []
    for event, command in hooks.items():
        if event not in HOOK_EVENTS:
            messages.append(f"hooks.{event} must be a known hook event ({', '.join(HOOK_EVENTS)})")
        elif not isinstance(command, list) or not command or not all(isinstance(part, str) and part for part in command):
            messages.append(f"hooks.{event} must be a non-empty list of non-empty strings (an argument list)")
    return messages


ACCESS_LEVELS: tuple[str, ...] = ("read-only", "sandboxed", "trusted")
_GROUP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def configured_access_level(path: Path, repository_id: str) -> str | None:
    """
    The access level configured for `repository_id` under `access:` (its own entry, else `access.default`), or
    None when neither is set; esc_exec.sandbox.resolve_access_level applies the built-in default and the read-only
    work types. Machine-local on purpose: a repository must never be able to declare itself trusted.
    """
    access = read_registry(path).get("access") or {}
    level = (access.get("repositories") or {}).get(repository_id) or access.get("default")
    return level if isinstance(level, str) and level else None


def set_access_level(path: Path, repository_id: str | None, level: str) -> None:
    """Sets `access.repositories.<repository_id>`, or `access.default` when `repository_id` is None."""
    if level not in ACCESS_LEVELS:
        raise ValueError(f"unknown access level `{level}`; known levels: {', '.join(ACCESS_LEVELS)}")
    data = read_registry(path)
    data.setdefault("schema_version", 1)
    access = data.setdefault("access", {})
    if repository_id is None:
        access["default"] = level
    else:
        access.setdefault("repositories", {})[repository_id] = level
    write_yaml(path, data)


def sandbox_settings(path: Path) -> dict[str, Any]:
    """The registry's `sandbox:` section (sandbox home root, extra toolchains, per-repository passthrough)."""
    settings = read_registry(path).get("sandbox") or {}
    return settings if isinstance(settings, dict) else {}


def framework_paths(path: Path) -> list[Path]:
    """The checkouts of every registered framework (`frameworks.<id>.path`)."""
    frameworks = read_registry(path).get("frameworks") or {}
    return [Path(entry["path"]) for entry in frameworks.values() if isinstance(entry, dict) and entry.get("path")]


def ecosystem_members(path: Path) -> dict[str, list[str]]:
    """Ecosystem name -> its repository ids (esc_exec.sandbox.home_group shares a sandbox home per ecosystem)."""
    ecosystems = read_registry(path).get("ecosystems") or {}
    return {
        name: list(ecosystem.get("repositories") or [])
        for name, ecosystem in ecosystems.items() if isinstance(ecosystem, dict)
    }


def _access_errors(access: Any) -> list[str]:
    if access is None:
        return []
    if not isinstance(access, dict) or not set(access) <= {"default", "repositories"}:
        return ["access must be a mapping with optional 'default' and 'repositories' fields"]
    messages: list[str] = []
    if "default" in access and access["default"] not in ACCESS_LEVELS:
        messages.append(f"access.default must be one of {', '.join(ACCESS_LEVELS)}")
    repositories = access.get("repositories", {})
    if not isinstance(repositories, dict):
        messages.append("access.repositories must be a mapping of repository id to access level")
    else:
        for repository_id, level in repositories.items():
            if level not in ACCESS_LEVELS:
                messages.append(f"access.repositories.{repository_id} must be one of {', '.join(ACCESS_LEVELS)}")
    return messages


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def _sandbox_errors(sandbox: Any) -> list[str]:
    if sandbox is None:
        return []
    if not isinstance(sandbox, dict) or not set(sandbox) <= {"root", "toolchains", "repositories", "shared_caches"}:
        return ["sandbox must be a mapping with optional 'root', 'toolchains', 'shared_caches' and 'repositories' fields"]
    messages: list[str] = []
    if "root" in sandbox and (not isinstance(sandbox["root"], str) or not sandbox["root"].strip()):
        messages.append("sandbox.root must be a non-empty path")
    if "toolchains" in sandbox and not _string_list(sandbox["toolchains"]):
        messages.append("sandbox.toolchains must be a list of paths")
    if "shared_caches" in sandbox and not isinstance(sandbox["shared_caches"], bool):
        messages.append("sandbox.shared_caches must be true or false")
    repositories = sandbox.get("repositories", {})
    if not isinstance(repositories, dict):
        messages.append("sandbox.repositories must be a mapping of repository id to settings")
        return messages
    for repository_id, settings in repositories.items():
        if not isinstance(settings, dict) or not set(settings) <= {"env_passthrough", "read_paths", "home_group"}:
            messages.append(
                f"sandbox.repositories.{repository_id} must be a mapping with optional 'env_passthrough', "
                "'read_paths' and 'home_group'"
            )
            continue
        if "home_group" in settings and (
            not isinstance(settings["home_group"], str) or not _GROUP_NAME.match(settings["home_group"])
        ):
            messages.append(
                f"sandbox.repositories.{repository_id}.home_group must be letters, digits, '.', '_' or '-'"
            )
        if "env_passthrough" in settings and not _string_list(settings["env_passthrough"]):
            messages.append(f"sandbox.repositories.{repository_id}.env_passthrough must be a list of variable names")
        if "read_paths" in settings and (
            not _string_list(settings["read_paths"])
            or not all(Path(item).expanduser().is_absolute() for item in settings["read_paths"])
        ):
            messages.append(f"sandbox.repositories.{repository_id}.read_paths must be a list of absolute paths")
    return messages


def resolve_route(path: Path, category: str, route_id: str) -> Path:
    data = read_registry(path)
    route = data.get(category, {}).get(route_id)
    if not route:
        if category == "frameworks" and route_id in RENAMED_FRAMEWORK_IDS:
            renamed = RENAMED_FRAMEWORK_IDS[route_id]
            if renamed in data.get(category, {}):
                raise KeyError(
                    f"Framework `{route_id}` was renamed to `{renamed}`. "
                    f"Update the reference (manifest `frameworks` field or route id) to `{renamed}`."
                )
        kind = {"repositories": "repository", "frameworks": "framework"}[category]
        raise KeyError(
            f"{kind.capitalize()} route `{route_id}` is not registered. "
            f"Run: esc-exec route add {kind} {route_id} /path/to/{route_id}"
        )
    target = Path(route.get("path", "")).expanduser()
    if not target.is_dir():
        raise FileNotFoundError(
            f"Route `{route_id}` points to missing directory: {target}. "
            "Update or remove the stale route."
        )
    return target.resolve()


def validate_registry(path: Path) -> ValidationResult:
    if not path.exists():
        return ValidationResult(
            ManifestState.INCOMPLETE,
            str(path),
            ["Route registry does not exist; add the first repository or framework route."],
        )
    try:
        data = load_yaml(path)
    except (OSError, ValueError) as exc:
        return ValidationResult(ManifestState.INVALID, str(path), [str(exc)])
    messages: list[str] = []
    if data.get("schema_version") != 1:
        messages.append("schema_version must be 1")
    known_top_level = {
        "schema_version", "repositories", "frameworks", "ecosystems",
        "orchestrator", "ui", "credentials", "providers", "default_policy", "hooks", "access", "sandbox",
    }
    unknown = sorted(set(data) - known_top_level)
    for key in unknown:
        messages.append(f"unknown top-level field: {key}")
    stale = False
    kind_by_category = {"repositories": "repository", "frameworks": "framework"}
    for category in ("repositories", "frameworks"):
        routes = data.get(category, {})
        if not isinstance(routes, dict):
            messages.append(f"{category} must be a mapping")
            continue
        for route_id, route in routes.items():
            if not isinstance(route, dict) or not isinstance(route.get("path"), str):
                messages.append(f"{category}.{route_id}.path must be a string")
            elif not Path(route["path"]).expanduser().is_dir():
                stale = True
                messages.append(
                    f"{category}.{route_id} points to missing directory: {route['path']}. "
                    f"Run: esc-exec route add {kind_by_category[category]} {route_id} /new/path"
                )
            if category == "frameworks" and route_id in RENAMED_FRAMEWORK_IDS:
                stale = True
                messages.append(
                    f"frameworks.{route_id} uses a renamed framework ID; "
                    f"re-register it as `{RENAMED_FRAMEWORK_IDS[route_id]}`. "
                    f"Run: esc-exec route add framework {RENAMED_FRAMEWORK_IDS[route_id]} /path/to/it"
                )
    orchestrator = data.get("orchestrator")
    if orchestrator is not None:
        if not isinstance(orchestrator, dict) or not set(orchestrator) <= {"endpoint"}:
            messages.append("orchestrator must be a mapping with only an optional 'endpoint' field")
        elif "endpoint" in orchestrator and (
            not isinstance(orchestrator["endpoint"], str) or not orchestrator["endpoint"].strip()
        ):
            messages.append("orchestrator.endpoint must be a non-empty string")
    ui = data.get("ui")
    if ui is not None and not isinstance(ui, dict):
        messages.append("ui must be a mapping")
    credentials = data.get("credentials")
    if credentials is not None:
        # This is a pointer to which credential provider is configured (e.g. "env", a
        # secrets-manager name) -- never an actual secret value. Real secrets belong in
        # the environment or the named provider, not in this file.
        if not isinstance(credentials, dict) or not set(credentials) <= {"provider"}:
            messages.append("credentials must be a mapping with only an optional 'provider' field")
        elif "provider" in credentials and (
            not isinstance(credentials["provider"], str) or not credentials["provider"].strip()
        ):
            messages.append("credentials.provider must be a non-empty string naming the provider")
    messages.extend(_hooks_errors(data.get("hooks")))
    messages.extend(_access_errors(data.get("access")))
    messages.extend(_sandbox_errors(data.get("sandbox")))
    default_policy = data.get("default_policy")
    if default_policy is not None and (not isinstance(default_policy, str) or not default_policy.strip()):
        messages.append("default_policy must be a non-empty string naming a policy profile")
    providers = data.get("providers")
    if providers is not None:
        if not isinstance(providers, dict):
            messages.append("providers must be a mapping")
        else:
            active = providers.get("active")
            for provider_id, config in providers.items():
                if provider_id == "active":
                    continue
                if provider_id not in KNOWN_PROVIDERS:
                    messages.append(f"providers.{provider_id} is not a known provider ({', '.join(KNOWN_PROVIDERS)})")
                if not isinstance(config, dict) or config.get("route") not in PROVIDER_ROUTES:
                    messages.append(f"providers.{provider_id}.route must be one of {PROVIDER_ROUTES}")
                elif config["route"] == "subscription" and provider_id not in SUBSCRIPTION_CAPABLE_PROVIDERS:
                    messages.append(f"providers.{provider_id} has no subscription-route adapter; route must be api-key")
            if active is not None and active not in providers:
                messages.append(f"providers.active references unconfigured provider: {active}")
    ecosystems = data.get("ecosystems", {})
    if not isinstance(ecosystems, dict):
        messages.append("ecosystems must be a mapping")
    else:
        registered_repositories = data.get("repositories", {})
        registered_repository_ids = set(registered_repositories) if isinstance(registered_repositories, dict) else set()
        for name, ecosystem in ecosystems.items():
            if not isinstance(ecosystem, dict) or not isinstance(ecosystem.get("repositories"), list) or not ecosystem["repositories"]:
                messages.append(f"ecosystems.{name}.repositories must be a non-empty list")
                continue
            for repository_id in ecosystem["repositories"]:
                if repository_id not in registered_repository_ids:
                    messages.append(f"ecosystems.{name} references unregistered repository: {repository_id}")
    if any(
        "must" in message
        or message.startswith("unknown")
        or "references unregistered repository" in message
        or "is not a known provider" in message
        or "references unconfigured provider" in message
        for message in messages
    ):
        return ValidationResult(ManifestState.INVALID, str(path), messages)
    if stale:
        return ValidationResult(ManifestState.STALE, str(path), messages)
    return ValidationResult(ManifestState.VALID, str(path), messages)
