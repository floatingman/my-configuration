#!/usr/bin/env python3
"""
Profile Dispatcher - Core Resolver and CLI

Pure function for resolving Ansible profile configuration into boolean flags.
Supports both profile mode (profile name) and manual mode (explicit variables).

This is a standalone Python module with no Ansible dependency,
making the dispatch logic unit-testable.

All role resolution logic delegates to the PlaybookGenerator class,
which is the single source of truth for deriving role lists from
profile definitions.

CLI subcommands:
  resolve              Resolve a profile to JSON (for Ansible script module)
  resolve-role-manifest Resolve a complete role manifest with computed conditions
  sync-playbook        Compare play.yml roles with profile-derived expected roles
  generate-playbook    Generate play.yml from profile definitions
  validate             Validate all profiles and overlays in a directory (for CI)
  list-profiles        List available profile names or a human-readable table
  make-args            Output -e flag string for Makefile consumption
"""

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence, Set, Tuple, Union

import jinja2
import yaml

# Public API surface. Everything not listed here is module-private.
__all__ = [
    # Primary interface
    "PlaybookGenerator",
    "PlaybookRole",
    "SyncResult",
    # Playbook emission/parsing helpers (resilient wrappers, sync, rerun)
    "resilient_role_wrapper_lines",
    "extract_playbook_roles",
    # Condition translation
    "ConditionTranslator",
    "AnsibleConditionTranslator",
    "DefaultTranslator",
    "Jinja2Evaluator",
    # Profile/overlay loading and validation
    "load_profile",
    "validate_profile",
    "validate_overlays",
    "list_profiles",
    "load_sections",
    # Overlay variable plumbing (resolve-role-manifest)
    "discover_overlay_variables",
    "generate_host_vars_template",
    "generate_overlay_facts_task",
    # Resolution entry points
    "resolve",
    # ManifestResolver module
    "EvalMode",
    "ManifestResolver",
    "ManualTarget",
    "RoleGate",
    "RoleManifest",
    "manifest_to_json",
    # CLI
    "main",
]

# Default profiles directory relative to this script's location
_DEFAULT_PROFILES_DIR = str(Path(__file__).parent.parent / "profiles")

# Allowed values for profile fields (internal to validate_profile)
_ALLOWED_DISPLAY_MANAGERS = {"", "lightdm", "gdm", "sddm"}
_ALLOWED_DESKTOP_ENVIRONMENTS = {"", "i3", "hyprland", "gnome", "awesomewm", "kde"}

# Allowed values for role `os:` annotations (scalar or list form). An
# absent/null annotation is universal: the role runs on every OS.
_ALLOWED_OS_VALUES = ("archlinux", "debian", "fedora")

# Legacy scalar `os:` translations, byte-identical to the pre-Fedora
# dispatcher: golden manifests (tests/golden/) and committed play.yml pin
# these exact strings, so `os: debian` keeps meaning "not Arch" (the frozen
# 2-OS vocabulary) rather than "Debian strictly". The list form
# (_os_list_condition) is the Fedora-aware syntax.
_SCALAR_OS_CONDITIONS = {
    "archlinux": "_is_arch",
    "debian": "not _is_arch",
    "fedora": "_is_fedora",
}


def _normalize_os_annotation(os_spec: Any, where: str) -> Tuple[str, ...]:
    """Validate an `os:` annotation and normalize it to a tuple of values.

    Accepts a scalar string or a non-empty list of strings, all drawn from
    _ALLOWED_OS_VALUES. `where` prefixes every rejection message so unknown
    values are reported against the offending profile role or overlay entry,
    e.g. "role 'x'" or "Overlay '/path': role entry 0 ('bluetooth')".

    Raises:
        ValueError: On a non-string/non-list form, an empty list, a
            non-string list member, or any value outside _ALLOWED_OS_VALUES.
    """
    if isinstance(os_spec, str):
        values: Tuple[str, ...] = (os_spec,)
    elif isinstance(os_spec, list):
        if not os_spec:
            raise ValueError(f"{where}: 'os' must not be an empty list")
        for i, value in enumerate(os_spec):
            if not isinstance(value, str):
                raise ValueError(
                    f"{where}: 'os[{i}]' must be a string, got {type(value).__name__}"
                )
        values = tuple(os_spec)
    else:
        raise ValueError(
            f"{where}: 'os' must be a string or a list of strings, "
            f"got {type(os_spec).__name__}"
        )
    unknown = [v for v in dict.fromkeys(values) if v not in _ALLOWED_OS_VALUES]
    if unknown:
        raise ValueError(
            f"{where}: unsupported os value(s) {unknown} "
            f"(allowed: {', '.join(_ALLOWED_OS_VALUES)})"
        )
    return values


def _os_list_condition(os_values: Tuple[str, ...]) -> str:
    """Translate a list-form `os:` annotation into a Jinja2 condition.

    List form is the Fedora-aware syntax: the condition is true exactly on
    the listed operating systems, expressed only over pre-resolved facts
    (repo rule 4):
      [archlinux]                 -> _is_arch
      [debian]                    -> not _is_arch and not _is_fedora
      [fedora]                    -> _is_fedora
      [archlinux, debian]         -> not _is_fedora
      [debian, fedora]            -> not _is_arch
      [archlinux, fedora]         -> _is_arch or _is_fedora
      [archlinux, debian, fedora] -> "" (equivalent to universal)
    """
    selected = set(os_values)
    if selected == set(_ALLOWED_OS_VALUES):
        return ""
    if selected == {"archlinux", "debian"}:
        return "not _is_fedora"
    if selected == {"debian", "fedora"}:
        return "not _is_arch"
    terms = []
    if "archlinux" in selected:
        terms.append("_is_arch")
    if "debian" in selected:
        terms.append("not _is_arch and not _is_fedora")
    if "fedora" in selected:
        terms.append("_is_fedora")
    return " or ".join(terms)


# ---------------------------------------------------------------------------
# Condition Translator Protocol (Slice 1 - Issue #104)
# ---------------------------------------------------------------------------


class ConditionTranslator(Protocol):
    """Protocol for translating role annotations to Jinja2 conditions.

    This protocol enables test doubles and alternative implementations
    for condition translation. The default implementation is
    AnsibleConditionTranslator which implements condition translation logic
    directly.

    Methods:
        translate_annotation: Convert role annotations to Jinja2 condition
        translate_profile_gate: Compute profile-gating conditions
        combine_conditions: Combine annotation and profile-gate conditions
    """

    def translate_annotation(
        self,
        annotation: str | dict[str, Any],
        host_vars: dict,
    ) -> str:
        """Translate role annotations to a Jinja2 condition string.

        Args:
            annotation: Role entry as either a plain role name string or a role
                        dict with annotations (role, tags, os, requires_display,
                        requires_config, config_check)
            host_vars: Host variables dict for config_check evaluation

        Returns:
            Jinja2 condition string (empty string if no condition)
        """
        ...

    def translate_profile_gate(
        self,
        role_name: str,
        member_profiles: list[str],
        all_profiles: list[str],
        de_profile_map: dict[str, str],
    ) -> str:
        """Translate profile membership into a Jinja2 condition.

        For roles that are exclusive to certain desktop environment profiles,
        this generates the appropriate profile-gating condition (e.g., _is_i3).

        Args:
            role_name: The role name
            member_profiles: List of profile names that include this role
            all_profiles: List of all valid profile names
            de_profile_map: Mapping of desktop environment names to profile names

        Returns:
            Jinja2 condition string for profile-gating (empty string if no gate)

        Note:
            In Slice 1, this is a pass-through that returns empty string.
            Profile-gating logic will be implemented in Slice 3.
        """
        ...

    def combine_conditions(
        self,
        annotation_condition: str,
        profile_gate: str,
    ) -> str:
        """Combine annotation and profile-gating conditions with AND.

        Args:
            annotation_condition: Condition from translate_annotation (may be empty)
            profile_gate: Condition from translate_profile_gate (may be empty)

        Returns:
            Combined Jinja2 condition (AND of both, or whichever is non-empty,
            or empty string if both are empty)
        """
        ...


class AnsibleConditionTranslator:
    """Concrete implementation of ConditionTranslator.

    Implements condition translation logic directly, converting role annotations
    (os, requires_display, requires_config, config_check) into Jinja2 expressions.
    Supports test injection and alternative implementations via the
    ConditionTranslator protocol.
    """

    def __init__(
        self,
        os_family: str = "Archlinux",
        evaluator: Any = None,
        preserve_config_check: bool = False,
    ) -> None:
        """Initialize the translator.

        Args:
            os_family: OS family ('Archlinux' or 'Debian')
            evaluator: Optional evaluator for config_check expressions
            preserve_config_check: Keep config_check as raw Jinja2 (for static comparison)
        """
        self._os_family = os_family
        self._evaluator = evaluator
        self._preserve_config_check = preserve_config_check

    def translate_annotation(
        self,
        annotation: str | dict[str, Any],
        host_vars: dict,
    ) -> str:
        """Translate role annotations into a Jinja2 when: condition string.

        Maps role annotations (os, requires_display, requires_config, config_check)
        into Jinja2 expressions using facts like _is_arch, _has_display, _dm, etc.

        Args:
            annotation: Role name string or dict with annotations (role, tags, os,
                        requires_display, requires_config, config_check)
            host_vars: Host variables dict for config_check evaluation

        Returns:
            Jinja2 condition string (empty string if no condition)
        """
        conditions: List[str] = []

        # Normalize annotation: handle both string "role" and dict {"role": "..."}
        if isinstance(annotation, str):
            role_dict: dict = {}
        else:
            role_dict = annotation

        # OS condition. Scalar form keeps the exact pre-Fedora bytes
        # (`os: debian` -> `not _is_arch`; see _SCALAR_OS_CONDITIONS for why
        # this legacy vocabulary is frozen); list form is the new
        # Fedora-aware syntax (see _os_list_condition). Unknown values raise
        # ValueError naming the role; validate_profile and overlay loading
        # report the same rejection with full profile/overlay context.
        os_spec = role_dict.get("os")
        if os_spec is not None:
            where = f"role '{role_dict.get('role', '<unknown>')}'"
            os_values = _normalize_os_annotation(os_spec, where)
            if isinstance(os_spec, str):
                conditions.append(_SCALAR_OS_CONDITIONS[os_spec])
            else:
                conditions.append(_os_list_condition(os_values))

        # Display condition: requires_display: true → _has_display
        if role_dict.get("requires_display"):
            conditions.append("_has_display")

        # Config condition: requires_config: {display_manager: lightdm} → _has_display and _dm == 'lightdm'
        requires_config = role_dict.get("requires_config")
        if requires_config and isinstance(requires_config, dict):
            if "display_manager" in requires_config:
                dm_value = requires_config["display_manager"]
                conditions.append("_has_display")
                conditions.append(f"_dm == '{dm_value}'")

        # config_check: evaluate the expression and return boolean result
        config_check = role_dict.get("config_check")
        if config_check:
            if self._preserve_config_check:
                # Keep as-is for static comparison (sync-playbook); don't evaluate
                conditions.append(config_check)
            elif self._evaluator:
                # Evaluate config_check against host_vars using the evaluator
                try:
                    result = self._evaluator.evaluate(config_check, host_vars)
                    # config_check becomes a boolean in the condition
                    conditions.append("true" if result else "false")
                except Exception:
                    # If evaluation fails, use false to be safe
                    conditions.append("false")
            else:
                # No evaluator provided - fall back to string evaluation
                # This is a simplified path for basic cases
                try:
                    # Handle simple "dotfiles is defined" style checks
                    if " is defined" in config_check:
                        var_name = config_check.split()[0]
                        is_defined = var_name in host_vars and host_vars[var_name] is not None
                        conditions.append("true" if is_defined else "false")
                    elif " is defined" not in config_check and " or " not in config_check and " and " not in config_check and " | " not in config_check:
                        # Simple boolean check
                        var_path = config_check.split(".")
                        value = host_vars
                        exists = True
                        for key in var_path:
                            if isinstance(value, dict) and key in value:
                                value = value[key]
                            else:
                                exists = False
                                break
                        # For enabled flags like cursor_theme.enabled
                        if isinstance(value, bool):
                            conditions.append("true" if value else "false")
                        elif isinstance(value, dict) and "enabled" in value:
                            conditions.append("true" if value["enabled"] else "false")
                        else:
                            conditions.append("true" if exists and value else "false")
                    else:
                        # Complex expression - keep as-is for Jinja2 to evaluate
                        conditions.append(config_check)
                except Exception:
                    # On any error, be conservative and include the role
                    conditions.append("true")

        # Join all conditions with AND (implicit in Jinja2 when: list)
        if conditions:
            return " and ".join(conditions)

        return ""

    def translate_profile_gate(
        self,
        role_name: str,
        member_profiles: list[str],
        all_profiles: list[str],
        de_profile_map: dict[str, str],
    ) -> str:
        """Translate profile membership into a Jinja2 condition.

        Note: This is a pass-through implementation for Slice 1.
        Profile-gating logic will be implemented in Slice 3.
        """
        # Slice 1: Pass-through (profile-gating not implemented yet)
        return ""

    def combine_conditions(
        self,
        annotation_condition: str,
        profile_gate: str,
    ) -> str:
        """Combine annotation and profile-gating conditions with AND."""
        if annotation_condition and profile_gate:
            return f"{annotation_condition} and {profile_gate}"
        elif annotation_condition:
            return annotation_condition
        elif profile_gate:
            return profile_gate
        else:
            return ""


class DefaultTranslator(AnsibleConditionTranslator):
    """Convenience default translator with Ansible semantics.

    This preserves the existing constructor-style API while ensuring the
    CapWords name refers to an actual class rather than a factory function.
    Inherits all behavior from AnsibleConditionTranslator with default settings.
    """

    def __init__(
        self,
        os_family: str = "Archlinux",
        evaluator: Any = None,
        preserve_config_check: bool = False,
    ) -> None:
        """Initialize the default Ansible translator.

        Args:
            os_family: OS family ('Archlinux', 'Debian', or 'Fedora')
            evaluator: Optional evaluator for config_check expressions
            preserve_config_check: Keep config_check as raw Jinja2
        """
        super().__init__(
            os_family=os_family,
            evaluator=evaluator,
            preserve_config_check=preserve_config_check,
        )

# ---------------------------------------------------------------------------
# Overlay data model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _ResolvedOverlayRole:
    """
    Result of overlay role resolution.

    Attributes:
        role: Role name
        tags: Tuple of tags for this role
        applies: Whether this role applies (based on OS-specific conditions)
    """
    role: str
    tags: Tuple[str, ...]
    applies: bool


@dataclass(frozen=True)
class _ResolvedOverlay:
    """
    Result of overlay resolution with per-role applies status.

    Attributes:
        overlay: The loaded overlay data
        applies: Whether the overlay-level applies_when evaluated to True
        resolved_roles: List of tuples (role_entry, applies) where applies is per-role boolean
    """
    overlay: "_Overlay"
    applies: bool
    resolved_roles: Tuple[tuple["_RoleEntry", bool], ...]


@dataclass(frozen=True)
class _OverlayDefinition:
    """
    Parsed overlay YAML file.

    Attributes:
        name: Overlay name from YAML
        description: Optional description from YAML
        applies_when: Jinja2 condition string for when this overlay applies
        roles: List of role entries (each is a dict with 'role' key and optional annotations)
    """
    name: str
    description: Optional[str]
    applies_when: str
    roles: List[dict]


# ---------------------------------------------------------------------------
# Expression Evaluation
# ---------------------------------------------------------------------------


class _EvaluationError(Exception):
    """Raised when an expression cannot be evaluated.

    This typically indicates a syntax error in the expression or
    an undefined variable that cannot be resolved.
    """
    pass


class _ConditionEvaluator(Protocol):
    """Private protocol for condition expression evaluation.

    Any object with evaluate(expression, context) -> bool can be injected
    into resolve_overlays(). Kept module-private: the public API exposes
    only the concrete Jinja2Evaluator.
    """

    def evaluate(self, expression: str, context: dict) -> bool:
        """Evaluate a condition expression against a context dict."""
        ...


class Jinja2Evaluator:
    """Evaluates conditions using Jinja2 template syntax.

    Supports the full range of Jinja2 expressions:
    - Variable existence: "laptop", "bluetooth is defined"
    - Default values: "laptop | default(false)"
    - Boolean operators: "laptop and not (desktop | default(false))"
    - Nested dict access: "bluetooth.disable", "laptop.hardware.trackpad"
    - Parenthesized expressions: "(laptop or desktop) and gui"

    This evaluator is used in production to evaluate overlay conditions.
    """

    def __init__(self) -> None:
        # Use StrictUndefined to catch missing variables explicitly
        # (rather than rendering them as empty strings)
        self._env = jinja2.Environment(
            undefined=jinja2.StrictUndefined,
            autoescape=False,
        )

    def evaluate(self, expression: str, context: dict) -> bool:
        """Evaluate a Jinja2 condition expression.

        Wraps the expression in an if-else template to extract a boolean result.

        Args:
            expression: Jinja2 condition expression
            context: Variables available to the expression

        Returns:
            True if the expression is truthy, False otherwise

        Raises:
            _EvaluationError: If the expression cannot be parsed or contains
                            undefined variables (without default filters)
        """
        # Wrap expression in a template that outputs __TRUE__ or __FALSE__
        template_str = (
            "{% if " + expression + " %}__TRUE__{% else %}__FALSE__{% endif %}"
        )

        try:
            template = self._env.from_string(template_str)
            result = template.render(**context)
        except (jinja2.TemplateError, jinja2.UndefinedError) as exc:
            raise _EvaluationError(
                f"Failed to evaluate expression '{expression}': {exc}"
            ) from exc

        return result.strip() == "__TRUE__"


@dataclass(frozen=True)
class _ResolvedProfile:
    """
    Immutable result of profile resolution.

    Attributes:
        profile: The profile name that was resolved (or 'manual' for manual mode)
        display_manager: The display manager to use ('gdm', 'lightdm', or None)
        has_display: Whether this machine has any display/GUI
        desktop_environment: The desktop environment name (or None for headless/dual-desktop)
        is_i3: Whether to install i3 window manager
        is_hyprland: Whether to install Hyprland compositor
        is_gnome: Whether to install GNOME desktop
        is_awesomewm: Whether to install AwesomeWM window manager
        is_kde: Whether to install KDE Plasma desktop
    """
    profile: str
    display_manager: Optional[str]
    has_display: bool
    desktop_environment: Optional[str]
    is_i3: bool
    is_hyprland: bool
    is_gnome: bool
    is_awesomewm: bool
    is_kde: bool


# ---------------------------------------------------------------------------
# Overlay Data Model (Slice 2)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _RoleEntry:
    """
    A single role within an overlay with optional annotations.

    Attributes:
        role: The role name (e.g., 'laptop', 'bluetooth')
        tags: List of tags to apply when this role is activated
        os: OS constraint: None (universal), a scalar value
            ('archlinux'/'debian'/'fedora'), or a tuple of those values
            (list-form annotation; the role runs only on the listed OSes)
        requires_display: Whether this role requires a display server
    """
    role: str
    tags: Tuple[str, ...]
    os: Optional[Union[str, Tuple[str, ...]]] = None
    requires_display: bool = False


@dataclass(frozen=True)
class _Overlay:
    """
    An overlay loaded from a YAML file.

    Attributes:
        stem: File stem (e.g. 'laptop' from laptop.yml)
        name: Human-readable name for the overlay
        description: Free-form description
        applies_when: Jinja2 expression string to evaluate against facts
        roles: Tuple of role entries with their annotations
    """
    stem: str
    name: str
    description: str
    applies_when: str
    roles: Tuple[_RoleEntry, ...]


def load_profile(profiles_dir: str, name: str) -> dict:
    """
    Load a profile by name, merging its extends chain.

    Child values override parent values for scalar fields.
    Role lists are concatenated (parent roles first, child roles appended).

    Args:
        profiles_dir: Directory containing profile YAML files
        name: Profile name with or without .yml extension (e.g. 'i3' or 'i3.yml')

    Returns:
        Merged profile data as a dict

    Raises:
        ValueError: If the profile file does not exist, a cycle is detected,
                    or the name contains path separators
    """
    return _load_profile_inner(profiles_dir, name, visited=frozenset())


def _load_profile_inner(profiles_dir: str, name: str, visited: frozenset) -> dict:
    """Internal recursive loader that tracks the visited chain to detect cycles."""
    name = name.removesuffix(".yml")

    # Guard against path traversal: reject names with separators or parent references
    if "/" in name or "\\" in name or ".." in name:
        raise ValueError(
            f"Profile name '{name}' contains invalid path characters. "
            "Profile names must not include path separators or '..'."
        )

    if name in visited:
        cycle_path = " -> ".join([*sorted(visited), name])
        raise ValueError(f"Circular extends detected: {cycle_path}")

    profiles_root = Path(profiles_dir).resolve()
    profile_path = profiles_root / f"{name}.yml"

    # Enforce the path stays inside profiles_dir even after resolution
    try:
        profile_path.resolve().relative_to(profiles_root)
    except ValueError:
        raise ValueError(
            f"Profile '{name}' resolves outside the profiles directory."
        )

    if not profile_path.exists():
        raise ValueError(f"Profile '{name}' not found at {profile_path}")

    with open(profile_path) as f:
        data = yaml.safe_load(f) or {}

    extends = data.get("extends")
    if not extends:
        return data

    parent_name = str(extends).removesuffix(".yml")
    parent_data = _load_profile_inner(profiles_dir, parent_name, visited | {name})
    # Merge child over parent: role lists concatenate, other keys override
    result = dict(parent_data)
    for key, value in data.items():
        if key == "extends":
            continue
        if key == "roles" and isinstance(result.get("roles"), list) and isinstance(value, list):
            result["roles"] = result["roles"] + value
        else:
            result[key] = value
    return result


def _discover_overlay_names(profiles_dir: str) -> List[str]:
    """
    Discover all available overlay names in profiles/overlays/.

    Scans for *.yml files in profiles/overlays/, returning sorted names.
    Excludes files starting with '_'.

    Args:
        profiles_dir: Directory containing profile YAML files

    Returns:
        Sorted list of overlay names (without .yml extension)
    """
    overlays_root = Path(profiles_dir) / "overlays"
    if not overlays_root.exists():
        return []

    overlays = [
        p.stem
        for p in overlays_root.glob("*.yml")
        if not p.stem.startswith("_")
    ]
    return sorted(overlays)



def _normalize_condition(cond: Optional[str]) -> str:
    """Normalize a condition string for comparison.

    Strips '| bool' filters, sorts AND terms alphabetically
    so that semantically equivalent conditions compare equal.
    """
    if not cond:
        return ""
    s = cond.strip()
    # Strip Ansible '| bool' filter (semantically redundant for booleans)
    s = s.replace(" | bool", "")
    # Sort AND terms for commutativity
    parts = sorted(p.strip() for p in s.split(" and "))
    return " and ".join(parts)



def validate_profile(profiles_dir: str, name: str) -> list:
    """
    Validate a profile, returning a list of error strings.

    Checks: required fields present, extends chain resolvable,
    display_manager_default in allowed set, desktop_environment in known set,
    per-role section key present and known (profiles/_sections.yml),
    per-role os annotation a scalar/list of known OS values
    (archlinux/debian/fedora; issue #234).

    Args:
        profiles_dir: Directory containing profile YAML files
        name: Profile name (with or without .yml extension)

    Returns:
        List of error strings. Empty list means the profile is valid.
    """
    try:
        profile = load_profile(profiles_dir, name)
    except (ValueError, yaml.YAMLError, RecursionError) as exc:
        return [f"Failed to load profile '{name}': {exc}"]

    errors = []

    for field in ("display_manager_default", "desktop_environment"):
        if field not in profile:
            errors.append(f"Missing required field: {field}")

    if "display_manager_default" in profile:
        dm = profile["display_manager_default"]
        if not isinstance(dm, str):
            errors.append(
                f"Field 'display_manager_default' must be a string, got {type(dm).__name__}"
            )
        elif dm not in _ALLOWED_DISPLAY_MANAGERS:
            errors.append(
                f"display_manager_default '{dm}' not in allowed set: "
                f"{sorted(_ALLOWED_DISPLAY_MANAGERS)}"
            )

    if "desktop_environment" in profile:
        de = profile["desktop_environment"]
        if not isinstance(de, str):
            errors.append(
                f"Field 'desktop_environment' must be a string, got {type(de).__name__}"
            )
        elif de not in _ALLOWED_DESKTOP_ENVIRONMENTS:
            errors.append(
                f"desktop_environment '{de}' not in known set: "
                f"{sorted(_ALLOWED_DESKTOP_ENVIRONMENTS)}"
            )

    roles_field = profile.get("roles")
    if roles_field is not None and not isinstance(roles_field, list):
        errors.append(f"Field 'roles' must be a list, got {type(roles_field).__name__}")

    # Section field checks (PRD-159 FR6): every dict role entry must carry a
    # section key that exists in profiles/_sections.yml. Skipped when the
    # sections file itself is unloadable — that error is reported once by
    # _cmd_validate.
    try:
        valid_sections = {s["name"] for s in load_sections(profiles_dir)}
    except ValueError:
        valid_sections = None
    if valid_sections is not None and isinstance(roles_field, list):
        for entry in roles_field:
            if not isinstance(entry, dict):
                errors.append(f"role entry must be a mapping (cannot carry section:): {entry!r}")
                continue
            rname = entry.get("role", "")
            if not rname:
                errors.append("role entry missing required field: role")
                continue
            if not isinstance(rname, str):
                errors.append(f"role entry has non-string 'role' field: {rname!r}")
                continue
            section = entry.get("section", "")
            if not section:
                errors.append(f"role '{rname}' missing required field: section")
            elif not isinstance(section, str):
                errors.append(f"role '{rname}' has non-string 'section' field: {section!r}")
            elif section not in valid_sections:
                errors.append(
                    f"role '{rname}' has unknown section '{section}' "
                    f"(see profiles/_sections.yml)"
                )

    # os annotation checks: scalar or list, known values only. Independent
    # of the sections checks above so a missing/unloadable _sections.yml
    # never hides an invalid os annotation.
    if isinstance(roles_field, list):
        for entry in roles_field:
            os_value = entry.get("os") if isinstance(entry, dict) else None
            if os_value is None:
                continue
            rname = entry.get("role", "")
            if not isinstance(rname, str) or not rname:
                rname = "<unnamed>"
            try:
                _normalize_os_annotation(os_value, f"role '{rname}'")
            except ValueError as exc:
                errors.append(str(exc))

    return errors


def list_profiles(profiles_dir: str) -> list:
    """
    Discover all valid profile names in profiles_dir, excluding _base.

    Scans for *.yml files directly in profiles_dir (not subdirectories),
    excludes files starting with '_', and filters to only profiles that
    pass validation (parseable, required fields present, allowed values).

    Args:
        profiles_dir: Directory containing profile YAML files

    Returns:
        Sorted list of valid profile names (without .yml extension)
    """
    profiles_path = Path(profiles_dir)
    candidates = [
        p.stem
        for p in profiles_path.glob("*.yml")
        if not p.stem.startswith("_")
    ]
    valid = [
        name for name in candidates
        if validate_profile(profiles_dir, name) == []
    ]
    return sorted(valid)


def load_sections(profiles_dir: str) -> List[Dict[str, Any]]:
    """
    Load ordered section definitions from <profiles_dir>/_sections.yml.

    The file is directory-global (not a profile), so unlike load_profile()
    there is no per-file equivalent. Fail-fast: any structural problem
    raises ValueError with a message naming the file.

    Args:
        profiles_dir: Directory containing _sections.yml

    Returns:
        Ordered list of section dicts with the validated keys name, comment

    Raises:
        ValueError: If the file is missing, contains malformed YAML, is
            missing the sections key, is empty, has entries missing
            name/comment, or has duplicate section names
    """
    path = Path(profiles_dir) / "_sections.yml"
    if not path.exists():
        raise ValueError(f"profiles/_sections.yml not found in {profiles_dir}")
    try:
        raw = path.read_text()
    except OSError as exc:
        raise ValueError(f"profiles/_sections.yml: cannot read file: {exc}") from exc
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ValueError(f"profiles/_sections.yml: invalid YAML: {exc}") from exc
    if not isinstance(data, dict) or "sections" not in data:
        raise ValueError("profiles/_sections.yml: missing top-level 'sections' key")
    entries = data["sections"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("profiles/_sections.yml: 'sections' must be a non-empty list")
    seen = set()
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"profiles/_sections.yml: section #{i + 1} is not a mapping")
        for key in ("name", "comment"):
            if not entry.get(key):
                raise ValueError(
                    f"profiles/_sections.yml: section #{i + 1} missing required field: {key}"
                )
            if not isinstance(entry[key], str):
                raise ValueError(
                    f"profiles/_sections.yml: section #{i + 1} has non-string '{key}' field: {entry[key]!r}"
                )
        name = entry["name"]
        if name in seen:
            raise ValueError(f"profiles/_sections.yml: duplicate section name: {name}")
        seen.add(name)
    return [
        {"name": entry["name"], "comment": entry["comment"]} for entry in entries
    ]

# ---------------------------------------------------------------------------
# Overlay Discovery and Loading (Slice 2)
# ---------------------------------------------------------------------------


def _load_overlay(path: Path) -> _Overlay:
    """
    Load a single overlay from a YAML file.

    Args:
        path: Path to overlay YAML file

    Returns:
        Overlay dataclass instance

    Raises:
        ValueError: If the file cannot be parsed or has invalid structure
    """
    try:
        with open(path) as f:
            data = yaml.safe_load(f) or {}
    except (yaml.YAMLError, OSError) as exc:
        raise ValueError(f"Failed to load overlay '{path}': {exc}")

    # Validate required fields
    if "name" not in data:
        raise ValueError(f"Overlay '{path}': missing required field 'name'")
    if "applies_when" not in data:
        raise ValueError(f"Overlay '{path}': missing required field 'applies_when'")
    if "roles" not in data:
        raise ValueError(f"Overlay '{path}': missing required field 'roles'")

    # Validate applies_when is a string
    applies_when = data["applies_when"]
    if not isinstance(applies_when, str) or not applies_when.strip():
        raise ValueError(
            f"Overlay '{path}': 'applies_when' must be a non-empty string, "
            f"got {type(applies_when).__name__}"
        )

    # Validate roles is a list
    roles_raw = data["roles"]
    if not isinstance(roles_raw, list):
        raise ValueError(
            f"Overlay '{path}': 'roles' must be a list, got {type(roles_raw).__name__}"
        )

    # Parse role entries
    roles = []
    for i, role_entry in enumerate(roles_raw):
        if not isinstance(role_entry, dict):
            raise ValueError(
                f"Overlay '{path}': role entry {i} must be a dict, "
                f"got {type(role_entry).__name__}"
            )

        if "role" not in role_entry:
            raise ValueError(
                f"Overlay '{path}': role entry {i} missing required field 'role'"
            )

        role_name = role_entry["role"]
        if not isinstance(role_name, str):
            raise ValueError(
                f"Overlay '{path}': role entry {i} 'role' must be a string, "
                f"got {type(role_name).__name__}"
            )

        # Validate tags (required)
        if "tags" not in role_entry:
            raise ValueError(
                f"Overlay '{path}': role entry {i} missing required field 'tags'"
            )

        tags = role_entry["tags"]
        if not isinstance(tags, list):
            raise ValueError(
                f"Overlay '{path}': role entry {i} 'tags' must be a list, "
                f"got {type(tags).__name__}"
            )

        for j, tag in enumerate(tags):
            if not isinstance(tag, str):
                raise ValueError(
                    f"Overlay '{path}': role entry {i} 'tags[{j}]' must be a string, "
                    f"got {type(tag).__name__}"
                )

        # Parse optional annotations
        os_constraint = role_entry.get("os")
        if os_constraint is not None:
            os_values = _normalize_os_annotation(
                os_constraint,
                f"Overlay '{path}': role entry {i} ('{role_name}')",
            )
            # Scalar stays scalar (resolve-overlays JSON emits it verbatim);
            # list form normalizes to a tuple for the frozen dataclass.
            if not isinstance(os_constraint, str):
                os_constraint = os_values

        requires_display = role_entry.get("requires_display", False)
        if not isinstance(requires_display, bool):
            raise ValueError(
                f"Overlay '{path}': role entry {i} 'requires_display' must be a bool, "
                f"got {type(requires_display).__name__}"
            )

        roles.append(_RoleEntry(
            role=role_name,
            tags=tuple(tags),
            os=os_constraint,
            requires_display=requires_display,
        ))

    return _Overlay(
        stem=path.stem,
        name=data["name"],
        description=data.get("description", ""),
        applies_when=applies_when,
        roles=tuple(roles),
    )


# ---------------------------------------------------------------------------
# Overlay Resolution and Validation (Slice 3)
# ---------------------------------------------------------------------------

def resolve_overlays(
    facts: dict,
    has_display: bool,
    is_arch: bool,
    profiles_dir: str = _DEFAULT_PROFILES_DIR,
    evaluator: Optional[_ConditionEvaluator] = None,
    is_fedora: bool = False,
) -> list[_ResolvedOverlay]:
    """
    Discover and resolve overlays against host facts.

    Args:
        facts: Dictionary of host facts (e.g., from group_vars/all/local.yml)
        has_display: Whether this machine has a display server
        is_arch: Whether this is an Arch Linux system
        profiles_dir: Directory containing profiles/ subdirectory
        evaluator: Optional _ConditionEvaluator (any object implementing
            evaluate(expression, context) -> bool); defaults to Jinja2Evaluator
        is_fedora: Whether this is a Fedora system (takes precedence over
            is_arch; with both false the host is treated as Debian)

    Returns:
        Sorted list of _ResolvedOverlay instances with per-role applies status

    Raises:
        ValueError: If an overlay fails to load or contains invalid expressions
    """
    if evaluator is None:
        evaluator = Jinja2Evaluator()

    # The host's single OS identity, matched against role os constraints.
    host_os = "fedora" if is_fedora else ("archlinux" if is_arch else "debian")

    overlay_names = _discover_overlay_names(profiles_dir)
    overlays_root = Path(profiles_dir) / "overlays"
    results = []

    for name in overlay_names:
        overlay = _load_overlay(overlays_root / f"{name}.yml")

        # Evaluate overlay-level applies_when
        try:
            overlay_applies = evaluator.evaluate(overlay.applies_when, facts)
        except (ValueError, _EvaluationError) as exc:
            raise ValueError(
                f"Overlay '{overlay.name}': failed to evaluate applies_when: {exc}"
            ) from exc

        # Resolve each role with per-role conditions
        resolved_roles = []
        for role_entry in overlay.roles:
            # Per-role applies = AND of:
            # 1. Overlay-level applies result
            # 2. OS constraint (if specified)
            # 3. requires_display constraint (if specified)
            role_applies = overlay_applies

            # Check OS constraint (scalar or list form): the role applies
            # only when the host's OS is listed.
            if role_entry.os is not None:
                os_values = (
                    (role_entry.os,)
                    if isinstance(role_entry.os, str)
                    else tuple(role_entry.os)
                )
                if host_os not in os_values:
                    role_applies = False

            # Check requires_display constraint
            if role_entry.requires_display and not has_display:
                role_applies = False

            resolved_roles.append((role_entry, role_applies))

        results.append(_ResolvedOverlay(
            overlay=overlay,
            applies=overlay_applies,
            resolved_roles=tuple(resolved_roles),
        ))

    results.sort(key=lambda resolved: resolved.overlay.name)
    return results
def validate_overlays(
    profiles_dir: str = _DEFAULT_PROFILES_DIR,
) -> list[tuple[str, list[str]]]:
    """
    Validate all overlay YAML files in profiles/overlays/.

    Checks:
    - Overlay files can be parsed as YAML
    - Required fields present (name, applies_when, roles)
    - applies_when is a non-empty string
    - roles is a list
    - Each role entry has required fields (role, tags) with correct types
    - Each dict role entry carries a valid section key (profiles/_sections.yml)

    Args:
        profiles_dir: Directory containing profiles/ subdirectory

    Returns:
        List of (overlay_name, errors) tuples. Empty error list means valid.
    """
    overlay_names = _discover_overlay_names(profiles_dir)
    results = []
    overlays_root = Path(profiles_dir) / "overlays"

    # Section field checks (PRD-159 FR6); skipped when the sections file
    # itself is unloadable — that error is reported once by _cmd_validate.
    try:
        valid_sections = {s["name"] for s in load_sections(profiles_dir)}
    except ValueError:
        valid_sections = None

    for overlay_name in overlay_names:
        errors = []

        try:
            # Attempt to load the overlay - this validates all fields
            _load_overlay(overlays_root / f"{overlay_name}.yml")
        except ValueError as exc:
            errors.append(str(exc))

        try:
            raw = yaml.safe_load((overlays_root / f"{overlay_name}.yml").read_text())
        except (yaml.YAMLError, OSError):
            raw = None  # parse/load errors already reported above
        # A non-list roles field is already reported once by _load_overlay
        # above; this gate just prevents per-entry noise below.
        raw_roles = raw.get("roles") if isinstance(raw, dict) else None
        if not errors and valid_sections is not None and isinstance(raw_roles, list):
            for entry in raw_roles:
                if not isinstance(entry, dict):
                    errors.append(f"role entry must be a mapping (cannot carry section:): {entry!r}")
                    continue
                rname = entry.get("role", "")
                if not rname:
                    errors.append("role entry missing required field: role")
                    continue
                if not isinstance(rname, str):
                    errors.append(f"role entry has non-string 'role' field: {rname!r}")
                    continue
                section = entry.get("section", "")
                if not section:
                    errors.append(f"role '{rname}' missing required field: section")
                elif not isinstance(section, str):
                    errors.append(f"role '{rname}' has non-string 'section' field: {section!r}")
                elif section not in valid_sections:
                    errors.append(
                        f"role '{rname}' has unknown section '{section}' "
                        f"(see profiles/_sections.yml)"
                    )

        results.append((overlay_name, errors))

    return results



def discover_overlay_variables(profiles_dir: str = _DEFAULT_PROFILES_DIR) -> list[str]:
    """
    Discover overlay variable names from overlay applies_when expressions.

    Parses all overlay YAML files from overlays/ under profiles_dir and extracts
    top-level variable names referenced in applies_when expressions.

    Args:
        profiles_dir: Profiles root directory containing the overlays/ subdirectory

    Returns:
        Sorted, deduplicated list of variable names

    Raises:
        ValueError: If the overlays/ directory under profiles_dir doesn't exist
    """
    overlays_path = Path(profiles_dir) / "overlays"
    if not overlays_path.exists():
        raise ValueError(f"Overlays directory not found: {overlays_path}")

    variables: set[str] = set()

    for overlay_path in overlays_path.glob("*.yml"):
        if overlay_path.stem.startswith("_"):
            continue

        try:
            with open(overlay_path) as f:
                data = yaml.safe_load(f) or {}
        except (yaml.YAMLError, OSError) as exc:
            raise ValueError(f"Failed to load overlay '{overlay_path}': {exc}") from exc

        applies_when = data.get("applies_when", "")
        if not isinstance(applies_when, str):
            continue

        # Extract top-level variable names from applies_when expression
        # Pattern: variable_name | default(...) or variable_name is defined
        # We extract the variable name before these operators

        # Match patterns like:
        # - laptop | default(...)
        # - bluetooth is defined
        # - dotfiles is defined and not (dotfiles.disable | default(...))
        # Use negative lookbehind to avoid matching dotted attributes
        for match in re.finditer(r'(?<!\.|\w)\b([a-z_][a-z0-9_]*)\s*\|\s*default\b', applies_when):
            variables.add(match.group(1))

        for match in re.finditer(r'(?<!\.|\w)\b([a-z_][a-z0-9_]*)\s+is\s+defined\b', applies_when):
            variables.add(match.group(1))

    return sorted(variables)


def generate_host_vars_template(variables: list[str]) -> str:
    """
    Generate the _host_vars_json Jinja2 template string.

    Produces a Jinja2 template that combines all specified overlay variables
    into a JSON object, with each variable only included if defined.

    Args:
        variables: List of variable names to include in template

    Returns:
        Jinja2 template string matching the format used in play.yml

    Example:
        >>> generate_host_vars_template(['laptop', 'bluetooth'])
        "{{\\n  {}\\n  | combine({\\"bluetooth\\": bluetooth} if bluetooth is defined else {})\\n  | combine({\\"laptop\\": laptop} if laptop is defined else {})\\n  | to_json\\n}}"
    """
    if not variables:
        # Empty template - no variables to combine
        return "{{ {} | to_json }}"

    lines = ["{{"]
    lines.append("  {}")
    for var in sorted(variables):
        lines.append(f'  | combine({{"{var}": {var}}} if {var} is defined else {{}})')
    lines.append("  | to_json")
    lines.append("}}")

    return "\n".join(lines)


def generate_overlay_facts_task(variables: list[str]) -> str:
    """
    Generate the "Set overlay facts" pre-task YAML dynamically.

    Produces a YAML pre_task that sets overlay flag facts for each
    discovered overlay variable.

    Args:
        variables: List of variable names to generate facts for

    Returns:
        YAML string for the pre-task

    Example:
        >>> generate_overlay_facts_task(['laptop', 'bluetooth'])
        '- name: Set overlay facts from resolved manifest\\n  vars:\\n    _manifest: "{{ _manifest_result.stdout | from_json }}"\\n    _of: "{{ _manifest.overlay_flags }}"\\n  set_fact:\\n    _overlay_laptop: "{{ _of._overlay_laptop | default(false) }}"\\n    _overlay_bluetooth: "{{ _of._overlay_bluetooth | default(false) }}"\\n  tags: always'
    """
    if not variables:
        # No overlay facts to set
        return ""

    fact_lines = [
        "- name: Set overlay facts from resolved manifest",
        "  vars:",
        '    _manifest: "{{ _manifest_result.stdout | from_json }}"',
        '    _of: "{{ _manifest.overlay_flags }}"',
        "  set_fact:"
    ]

    for var in sorted(variables):
        fact_lines.append(f'    _overlay_{var}: "{{{{ _of._overlay_{var} | default(false) }}}}"')

    fact_lines.append("  tags: always")

    return "\n".join(fact_lines)



def resolve(
    profile: Optional[str] = None,
    display_manager: Optional[str] = None,
    desktop_environment: Optional[str] = None,
    disable_i3: bool = False,
    disable_hyprland: bool = False,
    disable_gnome: bool = False,
    disable_awesomewm: bool = False,
    disable_kde: bool = False,
    profiles_dir: str = _DEFAULT_PROFILES_DIR,
) -> _ResolvedProfile:
    """Resolve profile configuration into boolean flags.

    Re-implemented over ManifestResolver (PRD-176 FR8); consumers are the
    `resolve` and `make-args` CLI subcommands. In profile mode the profile
    file wins; None / '' / 'manual' select manual mode from the explicit
    variables.
    """
    resolver = ManifestResolver(profiles_dir=profiles_dir)
    normalized = profile.strip() if profile else ""
    if normalized in ("", "manual"):
        return resolver._resolve_target(
            ManualTarget(
                display_manager=display_manager,
                desktop_environment=desktop_environment,
                disable=tuple(
                    de
                    for de, disabled in (
                        ("i3", disable_i3),
                        ("hyprland", disable_hyprland),
                        ("gnome", disable_gnome),
                        ("awesomewm", disable_awesomewm),
                        ("kde", disable_kde),
                    )
                    if disabled
                ),
            )
        )
    return resolver._resolve_target(normalized)

# ---------------------------------------------------------------------------
# ManifestResolver module
#
# One concept — "given profiles + overlays + host vars, produce the
# deduplicated role list with gating conditions and flags" — owned by a
# single bound context. Overlay applies_when is evaluated by the injected
# Jinja2Evaluator behind the _ConditionEvaluator protocol; the golden-JSON
# matrix (tests/test_golden.py) and the recorded parity matrix arbitrate
# byte stability.
# ---------------------------------------------------------------------------


class EvalMode(Enum):
    RUNTIME = "runtime"  # config_check EVALUATED against host_vars (play.yml pre_tasks path)
    BUILD = "build"      # config_check kept RAW for static play.yml gating (generate/sync path)


@dataclass(frozen=True)
class RoleGate:
    """One role + its gating condition (was ``_RoleCondition``)."""

    role: str
    tags: Tuple[str, ...]
    condition: str         # Jinja2 when: expr; byte-identical to today
    source: str            # provenance: "<profile>", "<overlay>", or "<profile>+<overlays sorted>"


@dataclass(frozen=True)
class RoleManifest:
    """Full role manifest (was ``_ResolvedManifest``); field names mirror the JSON keys."""

    profile: str
    display_manager: Optional[str]
    has_display: bool
    profile_flags: Dict[str, Any]     # _is_arch, _is_fedora (Fedora os_family only), _is_i3.._is_kde, _has_display, _dm — same keys, same order
    overlay_flags: Dict[str, bool]    # _overlay_<name> + _overlay_<role> — same keys, same construction order
    roles: Tuple[RoleGate, ...]       # sorted by _sections.yml order, then role name


@dataclass(frozen=True)
class ManualTarget:
    """Manual mode: explicit flags replace the profile file."""

    display_manager: Optional[str] = None
    desktop_environment: Optional[str] = None
    disable: Tuple[str, ...] = ()    # DE names to suppress; unknown names -> ValueError


_KNOWN_DES = ("i3", "hyprland", "gnome", "awesomewm", "kde")


@dataclass(frozen=True)
class _RoleSpec:
    """One normalized role entry, produced once at the repository boundary.

    ``raw`` is the untouched original entry (str or dict) handed verbatim to
    AnsibleConditionTranslator.translate_annotation, keeping condition bytes
    identical by construction. ``origin`` is the contributing source name
    (profile or overlay) — provenance is recorded here, at collection time.
    """

    role: str
    tags: Tuple[str, ...]
    section: str
    origin: str
    raw: Any


class _ProfileRepository:
    """Parses profiles/, overlays/ and _sections.yml once per instance.

    One repository = one logical build/run: construct a fresh resolver after
    YAML changes (AC7). Overlay application is re-evaluated per manifest()
    call against that call's host_vars.
    """

    def __init__(self, profiles_dir: str) -> None:
        self._profiles_dir = profiles_dir
        self._sections: Optional[List[Dict[str, Any]]] = None
        self._overlay_names: Optional[List[str]] = None
        self._profiles: Dict[str, dict] = {}
        self._overlays: Dict[str, "_OverlayDefinition"] = {}

    @property
    def profiles_dir(self) -> str:
        return self._profiles_dir

    @property
    def sections(self) -> List[Dict[str, Any]]:
        if self._sections is None:
            self._sections = load_sections(self._profiles_dir)
        return self._sections

    @property
    def overlay_names(self) -> List[str]:
        if self._overlay_names is None:
            self._overlay_names = _discover_overlay_names(self._profiles_dir)
        return self._overlay_names

    def profile(self, name: str) -> dict:
        if name not in self._profiles:
            self._profiles[name] = load_profile(self._profiles_dir, name)
        return self._profiles[name]

    def overlay(self, name: str) -> "_OverlayDefinition":
        """Load (and cache) an overlay, validating structure (FR8: the
        repository owns the former load-overlay loading logic)."""
        if name in self._overlays:
            return self._overlays[name]
        if "/" in name or "\\" in name or ".." in name:
            raise ValueError(
                f"Overlay name '{name}' contains invalid path characters. "
                "Overlay names must not include path separators or '..'."
            )
        profiles_root = Path(self._profiles_dir).resolve()
        overlays_root = profiles_root / "overlays"
        overlay_path = overlays_root / f"{name}.yml"
        try:
            overlay_path.resolve().relative_to(overlays_root)
        except ValueError:
            raise ValueError(
                f"Overlay '{name}' resolves outside the overlays directory."
            )
        if not overlay_path.exists():
            raise ValueError(f"Overlay '{name}' not found at {overlay_path}")
        with open(overlay_path) as f:
            try:
                data = yaml.safe_load(f)
            except yaml.YAMLError as exc:
                # Fail loud: name the overlay, matching the
                # validate_overlays message pattern - never a silent skip.
                raise ValueError(f"Overlay '{name}': invalid YAML: {exc}") from exc
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError(
                f"Overlay '{name}': invalid YAML: expected a mapping at top level, "
                f"got {type(data).__name__}"
            )
        required_fields = ["name", "applies_when", "roles"]
        missing = [field for field in required_fields if field not in data]
        if missing:
            raise ValueError(
                f"Overlay '{name}' is missing required fields: {', '.join(missing)}"
            )
        definition = _OverlayDefinition(
            name=data["name"],
            description=data.get("description"),
            applies_when=data["applies_when"],
            roles=data["roles"],
        )
        self._overlays[name] = definition
        return definition

    @staticmethod
    def normalize_role(entry: Any, origin: str) -> _RoleSpec:
        """Normalize a raw role entry (str | dict | dataclass) exactly once.

        Eliminates the per-consumer isinstance branch trees: name, tags and
        section are extracted here with the same semantics the merge loop
        previously applied inline. ``origin`` tags the contributing source.
        """
        if isinstance(entry, str):
            return _RoleSpec(role=entry, tags=(), section="", origin=origin, raw=entry)
        if isinstance(entry, dict):
            role_name = entry.get("role", "")
            raw_section = entry.get("section", "")
            section = raw_section if isinstance(raw_section, str) and raw_section else ""
            tags_list = entry.get("tags", [])
            tags = tuple(tags_list) if isinstance(tags_list, list) else ()
            return _RoleSpec(role=role_name, tags=tags, section=section, origin=origin, raw=entry)
        return _RoleSpec(
            role=getattr(entry, "role", ""),
            tags=tuple(getattr(entry, "tags", ()) or ()),
            section="",
            origin=origin,
            raw=entry,
        )


class _RoleCollector:
    """Dedup / disjunct-merge / tag-union / section-sort (PRD-176 FR1,
    behavior pinned by the golden matrix). Conditions come from the untouched
    AnsibleConditionTranslator, so bytes are identical by construction.
    Provenance (FR4) is recorded at collection: each spec's origin contributes
    to its role's source, rendered as "<profile>", "<overlay>", or
    "<profile>+<overlays sorted>" (profile first, overlays sorted).
    """

    def __init__(
        self,
        translator: AnsibleConditionTranslator,
        sections: List[Dict[str, Any]],
    ) -> None:
        self._translator = translator
        self._sections = sections

    def collect(
        self,
        role_specs: List[_RoleSpec],
        profile_name: str,
        host_vars: Dict[str, Any],
    ) -> Tuple[RoleGate, ...]:
        role_map: Dict[str, RoleGate] = {}
        role_disjuncts: Dict[str, Set[str]] = {}
        section_of: Dict[str, str] = {}
        contributors: Dict[str, Set[str]] = {}

        for spec in role_specs:
            role_name = spec.role
            if not role_name:
                continue
            if spec.section:
                section_of[role_name] = spec.section
            if spec.origin:
                contributors.setdefault(role_name, set()).add(spec.origin)

            condition = self._translator.translate_annotation(spec.raw, host_vars)
            norm_cond = _normalize_condition(condition)

            if role_name in role_map:
                existing = role_map[role_name]
                merged_tags = tuple(sorted(set(existing.tags + spec.tags)))
                disjuncts = role_disjuncts[role_name]
                if condition and norm_cond not in disjuncts:
                    disjuncts.add(norm_cond)
                    if existing.condition:
                        merged_condition = f"({existing.condition}) or ({condition})"
                    else:
                        merged_condition = condition
                else:
                    merged_condition = existing.condition
                role_map[role_name] = RoleGate(
                    role=role_name,
                    tags=merged_tags,
                    condition=merged_condition,
                    source="",
                )
            else:
                role_map[role_name] = RoleGate(
                    role=role_name,
                    tags=spec.tags,
                    condition=condition,
                    source="",
                )
                role_disjuncts[role_name] = {norm_cond} if norm_cond else set()

        def _source_for(role_name: str) -> str:
            contributed = contributors.get(role_name, set())
            parts = [profile_name] if profile_name in contributed else []
            parts += sorted(c for c in contributed if c != profile_name)
            return "+".join(parts)

        order = {s["name"]: i for i, s in enumerate(self._sections)}
        return tuple(sorted(
            (
                RoleGate(
                    role=g.role,
                    tags=g.tags,
                    condition=g.condition,
                    source=_source_for(g.role),
                )
                for g in role_map.values()
            ),
            key=lambda r: (order.get(section_of.get(r.role, ""), len(order)), r.role),
        ))


class ManifestResolver:
    """Bound resolution context: construct once per logical run, call manifest() N times.

    Parses profiles/overlays/_sections.yml once per instance (the build loop
    reads disk once, not once per profile). Overlay application is re-evaluated
    per call against that call's host_vars. One resolver = one logical build/run
    — construct a fresh one after YAML changes.
    """

    def __init__(
        self,
        profiles_dir: str = _DEFAULT_PROFILES_DIR,
        os_family: str = "Archlinux",
        mode: EvalMode = EvalMode.RUNTIME,
        evaluator: Optional[Jinja2Evaluator] = None,
    ) -> None:
        self._repo = _ProfileRepository(profiles_dir)
        self._os_family = os_family
        self._mode = mode
        self._evaluator = evaluator
        # FR5: applies_when is evaluated for real; None -> Jinja2Evaluator().
        # (self._evaluator as passed still drives the translator's config_check.)
        self._applies_evaluator = evaluator if evaluator is not None else Jinja2Evaluator()

    def manifest(
        self,
        target: Union[str, ManualTarget, None],        # "i3" | ManualTarget(...) | None (= manual defaults)
        host_vars: Optional[Dict[str, Any]] = None,    # {} when None
    ) -> RoleManifest:
        if host_vars is None:
            host_vars = {}

        resolved = self._resolve_target(target)

        translator = AnsibleConditionTranslator(
            os_family=self._os_family,
            evaluator=self._evaluator,
            preserve_config_check=(self._mode is EvalMode.BUILD),
        )

        profile_flags: Dict[str, Any] = {
            "_is_arch": self._os_family == "Archlinux",
            # Fedora-only key: absent on Arch/Debian so the golden manifest
            # JSON (tests/golden/) stays byte-identical. play.yml emits the
            # matching set_fact line (defaulting false) once any profile or
            # overlay declares fedora.
            **({"_is_fedora": True} if self._os_family == "Fedora" else {}),
            "_is_i3": resolved.is_i3,
            "_is_hyprland": resolved.is_hyprland,
            "_is_gnome": resolved.is_gnome,
            "_is_awesomewm": resolved.is_awesomewm,
            "_is_kde": resolved.is_kde,
            "_has_display": resolved.has_display,
            "_dm": resolved.display_manager or "",
        }

        profile_roles: List[Any] = []
        if resolved.profile != "manual":
            profile_data = self._repo.profile(resolved.profile)
            profile_roles = profile_data.get("roles", [])

        overlay_flags: Dict[str, bool] = {}
        overlay_specs: List[_RoleSpec] = []

        for overlay_name in self._repo.overlay_names:
            # FR6: load/evaluation errors propagate — malformed overlays are
            # an error naming the overlay, never a silent skip.
            overlay_data = self._repo.overlay(overlay_name)
            applies_when = overlay_data.applies_when
            overlay_roles_list = overlay_data.roles
            if not applies_when:
                continue

            try:
                applies = self._applies_evaluator.evaluate(applies_when, host_vars)
            except (ValueError, _EvaluationError) as exc:
                raise ValueError(
                    f"Overlay '{overlay_name}': failed to evaluate applies_when: {exc}"
                ) from exc

            if applies:
                overlay_flags[f"_overlay_{overlay_name}"] = True
                for overlay_role in overlay_roles_list:
                    if isinstance(overlay_role, str):
                        rname = overlay_role
                    elif isinstance(overlay_role, dict):
                        rname = overlay_role.get("role", "")
                    else:
                        rname = getattr(overlay_role, "role", "")
                    if rname:
                        overlay_flags[f"_overlay_{rname}"] = True
                overlay_specs.extend(
                    self._repo.normalize_role(entry, origin=overlay_name)
                    for entry in overlay_roles_list
                )

        profile_specs = [
            self._repo.normalize_role(e, origin=resolved.profile)
            for e in profile_roles
        ]
        roles_tuple = _RoleCollector(translator, self._repo.sections).collect(
            profile_specs + overlay_specs, resolved.profile, host_vars
        )

        return RoleManifest(
            profile=resolved.profile,
            display_manager=resolved.display_manager,
            has_display=resolved.has_display,
            profile_flags=profile_flags,
            overlay_flags=overlay_flags,
            roles=roles_tuple,
        )

    def overlays(
        self, host_vars: Dict[str, Any], has_display: bool,
    ) -> List["_ResolvedOverlay"]:
        """Diagnostic view (resolve-overlays CLI); shared apply predicate."""
        return resolve_overlays(
            facts=host_vars,
            has_display=has_display,
            is_arch=(self._os_family == "Archlinux"),
            is_fedora=(self._os_family == "Fedora"),
            profiles_dir=self._repo.profiles_dir,
            evaluator=self._evaluator,
        )

    def _resolve_target(self, target: Union[str, ManualTarget, None]) -> "_ResolvedProfile":
        """Target normalization (FR8 fold of the former profile-mode and
        manual-mode helpers): a ManualTarget carries explicit flags; a str
        is a profile name; None means manual defaults."""
        if isinstance(target, ManualTarget):
            unknown = sorted(set(target.disable) - set(_KNOWN_DES))
            if unknown:
                raise ValueError(
                    "Unknown desktop environment(s) in ManualTarget.disable: "
                    + ", ".join(unknown)
                    + f". Known desktop environments: {', '.join(_KNOWN_DES)}"
                )
            dm = target.display_manager if target.display_manager else None
            de = target.desktop_environment if target.desktop_environment else None
            has_display = dm is not None
            disabled = target.disable
            return _ResolvedProfile(
                profile="manual",
                display_manager=dm,
                has_display=has_display,
                desktop_environment=de,
                is_i3=(has_display and "i3" not in disabled and (de is None or de == "i3")),
                is_hyprland=(has_display and "hyprland" not in disabled and (de is None or de == "hyprland")),
                is_gnome=("gnome" not in disabled and de == "gnome"),
                is_awesomewm=("awesomewm" not in disabled and de == "awesomewm"),
                is_kde=("kde" not in disabled and de == "kde"),
            )

        normalized = target.strip() if target else ""
        if normalized == "manual":
            normalized = ""
        effective_profile = normalized or "manual"

        if normalized:
            profile_file = Path(self._repo.profiles_dir) / f"{normalized}.yml"
            if not profile_file.exists():
                valid_profiles = list_profiles(self._repo.profiles_dir)
                raise ValueError(
                    f"Unknown profile '{normalized}'. "
                    f"Available profiles: {', '.join(sorted(valid_profiles))}"
                )

        if effective_profile != "manual":
            errors = validate_profile(self._repo.profiles_dir, effective_profile)
            if errors:
                raise ValueError(
                    f"Profile '{effective_profile}' is invalid:\n"
                    + "\n".join(f"  - {e}" for e in errors)
                )
            profile_data = self._repo.profile(effective_profile)
            dm_raw = profile_data["display_manager_default"]
            de_raw = profile_data["desktop_environment"]
            dm = dm_raw if dm_raw else None
            de = de_raw if de_raw else None
            has_display = dm is not None
            return _ResolvedProfile(
                profile=effective_profile,
                display_manager=dm,
                has_display=has_display,
                desktop_environment=de,
                is_i3=(de == "i3"),
                is_hyprland=(de == "hyprland"),
                is_gnome=(de == "gnome"),
                is_awesomewm=(de == "awesomewm"),
                is_kde=(de == "kde"),
            )

        return _ResolvedProfile(
            profile="manual",
            display_manager=None,
            has_display=False,
            desktop_environment=None,
            is_i3=False,
            is_hyprland=False,
            is_gnome=False,
            is_awesomewm=False,
            is_kde=False,
        )


def resilient_role_wrapper_lines(
    role_name: str,
    condition: Optional[str],
    tags: Sequence[str],
) -> List[str]:
    """Emit the block/rescue task lines that run one profile role resiliently.

    Each role is statically imported inside a block whose rescue records the
    failure (task name and error) via tasks/resilience/record-role-failure.yml
    and lets the play continue, instead of aborting the whole run at the
    first failing role.

    ansible.builtin.import_role (not include_role) on purpose: the static
    import keeps tasks tagged inside the role directly selectable with
    --tags/--skip-tags (e.g. the system role's asdf-tagged tasks via
    TAGS=asdf), preserves roles:-keyword `when` semantics (the condition is
    ANDed into every imported task), and registers role handlers even when
    the import itself is skipped. The import task carries the role's tags
    (for the Makefile tag greps); imported tasks keep their own tags too.

    Args:
        role_name: Role to import
        condition: Jinja2 when: expression (or None)
        tags: Tags for the role (imported tasks keep their own tags as well)

    Returns:
        List of playbook text lines (no trailing blank line)
    """
    yaml_tags = "[" + ", ".join(f'"{t}"' for t in tags) + "]"
    lines = [
        f"    - name: Resilient role wrapper for {role_name}",
        "      block:",
        f"        - name: Run role {role_name}",
        "          ansible.builtin.import_role:",
        f"            name: {role_name}",
    ]
    if condition:
        lines.append(f"          when: {condition}")
    lines.extend([
        f"          tags: {yaml_tags}",
        "      rescue:",
        f"        - name: Record failure of role {role_name}",
        "          ansible.builtin.include_tasks:",
        "            file: tasks/resilience/record-role-failure.yml",
        "            apply:",
        "              tags: always",
        "          vars:",
        f"            _resilience_role: {role_name}",
        "          tags: always",
    ])
    return lines


def manifest_to_json(manifest: RoleManifest, indent: int = 2) -> str:
    """Single owner of the wire format. Keys/order identical to today's hand-rolled dict."""
    output = {
        "profile": manifest.profile,
        "display_manager": manifest.display_manager,
        "has_display": manifest.has_display,
        "profile_flags": manifest.profile_flags,
        "overlay_flags": manifest.overlay_flags,
        "roles": [
            {
                "role": gate.role,
                "tags": list(gate.tags),
                "condition": gate.condition,
                "source": gate.source,
            }
            for gate in manifest.roles
        ],
    }
    return json.dumps(output, indent=indent)


@dataclass(frozen=True)
class PlaybookRole:
    """
    A single role in a playbook with its tags and condition.

    Attributes:
        role: Role name
        tags: Ansible tags for selective execution
        condition: Jinja2 when: expression (or None for no condition)
    """
    role: str
    tags: Tuple[str, ...]
    condition: Optional[str]


@dataclass(frozen=True)
class SyncResult:
    """
    Result of comparing a playbook against profile-derived expectations.

    Attributes:
        in_sync: True if playbook matches expected roles exactly
        missing_roles: Roles in generated output but not in playbook
        extra_roles: Roles in playbook but not in generated output
        condition_mismatches: Roles with different conditions (dict with role, actual, expected)
    """
    in_sync: bool
    missing_roles: Tuple[PlaybookRole, ...]
    extra_roles: Tuple[PlaybookRole, ...]
    condition_mismatches: Tuple[Dict[str, Any], ...]


def extract_playbook_roles(playbook_data: Any) -> List[PlaybookRole]:
    """Extract roles (name, tags, condition) from parsed playbook data.

    Understands both playbook shapes this repo has used:
    - legacy ``roles:`` entries (``- role: x, when: ...``)
    - resilient wrappers: ``tasks:`` blocks whose block runs
      ``ansible.builtin.include_role`` and whose rescue records the failure

    Args:
        playbook_data: Parsed playbook (a play dict, or a list of plays)

    Returns:
        Roles in playbook order, one entry per role occurrence
    """
    plays = playbook_data if isinstance(playbook_data, list) else [playbook_data]

    actual_roles: List[PlaybookRole] = []
    for play in plays:
        if not isinstance(play, dict):
            continue

        def _entry_from(role_name: str, entry: Dict[str, Any]) -> PlaybookRole:
            raw_tags = entry.get("tags", [])
            tags = tuple(raw_tags) if isinstance(raw_tags, list) else ()
            return PlaybookRole(
                role=role_name,
                tags=tags,
                condition=entry.get("when"),
            )

        # Legacy shape: roles: keyword entries
        for role_entry in play.get("roles", []) or []:
            if isinstance(role_entry, str):
                actual_roles.append(
                    PlaybookRole(role=role_entry, tags=(), condition=None)
                )
            elif isinstance(role_entry, dict):
                role_name = role_entry.get("role")
                if not role_name:
                    continue
                actual_roles.append(_entry_from(role_name, role_entry))

        # Resilient shape: block/rescue wrappers around statically imported
        # roles (import_role), and the earlier include_role-based wrappers
        # from the first resilience iteration
        for task in play.get("tasks", []) or []:
            if not isinstance(task, dict) or "block" not in task:
                continue
            for sub in task["block"]:
                if not isinstance(sub, dict):
                    continue
                include = (
                    sub.get("ansible.builtin.import_role")
                    or sub.get("import_role")
                    or sub.get("ansible.builtin.include_role")
                    or sub.get("include_role")
                )
                if not include:
                    continue
                role_name = (
                    include.get("name") if isinstance(include, dict) else include
                )
                if not role_name:
                    continue
                actual_roles.append(_entry_from(role_name, sub))

    return actual_roles


class PlaybookGenerator:
    """
    Generates playbook role sections from profile definitions.

    Produces the expected roles list for a given OS family and host vars,
    with conditions computed from profile/overlay annotations.
    """

    def __init__(
        self,
        profiles_dir: str = _DEFAULT_PROFILES_DIR,
        os_family: str = "Archlinux",
        host_vars: Optional[Dict[str, Any]] = None,
    ):
        """
        Initialize the generator.

        Args:
            profiles_dir: Directory containing profile YAML files
            os_family: OS family for OS-specific role filtering
            host_vars: Host variables for overlay resolution (e.g. laptop, bluetooth).
                Note: generate() resolves each profile through a BUILD-mode ManifestResolver,
                so config_check expressions are kept as raw Jinja2 rather than evaluated.
        """
        self.profiles_dir = profiles_dir
        self.os_family = os_family
        self.host_vars = host_vars or {}

        # Validate profiles_dir at construction time for clear error messages
        profiles_path = Path(self.profiles_dir)
        if not profiles_path.exists():
            raise ValueError(f"Profiles directory does not exist: {profiles_path}")
        if not profiles_path.is_dir():
            raise ValueError(f"Profiles path is not a directory: {profiles_path}")

    @classmethod
    def _merged_role_data(
        cls,
        profiles_dir: str,
        os_family: str,
        host_vars: Optional[Dict[str, Any]],
        include_overlays: bool,
    ) -> Tuple[Dict[str, set], Dict[str, Optional[str]], Dict[str, set], list, Dict[str, str]]:
        """Merge role manifests from all profiles and apply profile-gating.

        Single implementation of the cross-profile merge used by generate(),
        _write_merged_playbook(), and the generate-playbook CLI.

        Args:
            profiles_dir: Directory containing profile YAML files
            os_family: OS family for condition translation
            host_vars: Host variables for config_check evaluation
            include_overlays: Also inject overlay roles gated by _overlay_* flags
                (generate() and the merged play.yml both include them so
                sync_check compares overlay-gated roles like any other role)

        Returns:
            (role_to_profiles, expected_role_map, role_tags, profile_names, role_sections)

        Raises:
            ValueError: If any profile file in profiles_dir fails validation
                (reported loudly rather than silently excluded — see below),
                or if any listed profile fails to resolve mid-run. Silent
                skipping would produce an incomplete expected-role set.
        """
        profile_names = list_profiles(profiles_dir)
        # Fail loud when a profile file fails validation: list_profiles()
        # filters to valid profiles, so an invalid one (e.g. a role missing
        # section:) would otherwise be silently excluded and its roles
        # vanish from generate(), sync_check, and the generate-playbook
        # manifest without any error.
        invalid_profiles = []
        for path in sorted(Path(profiles_dir).glob("*.yml")):
            if path.stem.startswith("_"):
                continue
            errors = validate_profile(profiles_dir, path.stem)
            if errors:
                invalid_profiles.append(f"profile {path.stem}: " + "; ".join(errors))
        if invalid_profiles:
            raise ValueError(
                "Cannot merge role manifests: invalid profile definition(s):\n  "
                + "\n  ".join(invalid_profiles)
            )

        role_to_profiles: Dict[str, set] = {}
        expected_role_map: Dict[str, Optional[str]] = {}
        role_tags: Dict[str, set] = {}
        role_sections: Dict[str, str] = {}

        build_resolver = ManifestResolver(
            profiles_dir=profiles_dir, os_family=os_family, mode=EvalMode.BUILD
        )
        for profile_name in profile_names:
            manifest = build_resolver.manifest(profile_name, host_vars=host_vars)
            for role_cond in manifest.roles:
                role_name = role_cond.role
                condition = role_cond.condition or None
                role_to_profiles.setdefault(role_name, set()).add(profile_name)
                role_tags.setdefault(role_name, set()).update(role_cond.tags)
                if role_name not in expected_role_map:
                    expected_role_map[role_name] = condition
                    continue
                existing_condition = expected_role_map[role_name]
                if existing_condition is None or condition is None:
                    expected_role_map[role_name] = None
                elif existing_condition != condition:
                    expected_role_map[role_name] = (
                        f"({existing_condition}) or ({condition})"
                    )

        all_profile_set = set(profile_names)
        for role_name, profiles in role_to_profiles.items():
            existing = expected_role_map.get(role_name)
            if existing is not None:
                continue
            if profiles >= all_profile_set:
                continue
            de_members = profiles & _DE_PROFILES
            if not de_members:
                continue
            if de_members == _DE_PROFILES:
                gate = "_has_display"
            elif len(de_members) == 1:
                gate = _PROFILE_TO_FLAG[next(iter(de_members))]
            else:
                gate = " or ".join(_PROFILE_TO_FLAG[p] for p in sorted(de_members))
            expected_role_map[role_name] = gate

        if include_overlays:
            # Roles declared in profile FILES (independent of overlays).
            # the resolver folds default-true overlays into every
            # profile's manifest, so membership alone can't distinguish them.
            profile_file_roles: set = set()
            for profile_name in profile_names:
                for entry in load_profile(profiles_dir, profile_name).get("roles", []):
                    rname = entry if isinstance(entry, str) else entry.get("role", "")
                    if not rname:
                        continue
                    profile_file_roles.add(rname)
                    section = entry.get("section", "") if isinstance(entry, dict) else ""
                    if section:
                        prior = role_sections.get(rname)
                        if prior and prior != section:
                            raise ValueError(
                                f"Role '{rname}' has conflicting sections: "
                                f"'{prior}' vs '{section}'"
                            )
                        role_sections[rname] = section
            for role_name, (condition, tags, section) in _discover_overlay_role_conditions(
                profiles_dir, os_family,
            ).items():
                if role_name not in profile_file_roles:
                    # Overlay-exclusive role: annotations ∧ overlay flag is
                    # the authoritative gate (do not OR with manifest-derived
                    # conditions, which ignore the overlay-level applies_when).
                    expected_role_map[role_name] = condition
                else:
                    existing = expected_role_map.get(role_name)
                    if existing is None:
                        # Universal role stays universal; overlay branch is a subset
                        pass
                    elif existing == condition or condition.startswith(f"({existing}) and "):
                        # Overlay branch adds no reach beyond the profile condition
                        pass
                    else:
                        expected_role_map[role_name] = f"({existing}) or ({condition})"
                if section:
                    prior = role_sections.get(role_name)
                    if prior and prior != section:
                        raise ValueError(
                            f"Role '{role_name}' has conflicting sections: "
                            f"'{prior}' vs '{section}'"
                        )
                    role_sections[role_name] = section
                role_to_profiles.setdefault(role_name, set())
                role_tags.setdefault(role_name, set()).update(tags)

        return role_to_profiles, expected_role_map, role_tags, profile_names, role_sections

    def generate(self) -> Tuple[PlaybookRole, ...]:
        """
        Generate the expected playbook role list.

        Resolves all profiles, builds the complete role manifest with
        computed conditions, and returns roles in a deterministic order.

        Returns:
            Tuple of PlaybookRole objects with role names and conditions
        """
        _, expected_role_map, role_tags, _, _ = self._merged_role_data(
            profiles_dir=self.profiles_dir,
            os_family=self.os_family,
            host_vars=self.host_vars,
            include_overlays=True,
        )

        # Convert to PlaybookRole tuple in sorted order for determinism
        return tuple(
            PlaybookRole(
                role=role,
                tags=tuple(sorted(role_tags.get(role, ()))),
                condition=cond,
            )
            for role, cond in sorted(expected_role_map.items())
        )

    def sync_check(self, playbook_path: str) -> SyncResult:
        """
        Compare a playbook against the generated expected roles.

        Parses the existing playbook, extracts roles and conditions,
        and compares them to the generated output.

        Args:
            playbook_path: Path to the playbook YAML file

        Returns:
            SyncResult with in_sync flag and lists of differences
        """
        playbook = Path(playbook_path)
        if not playbook.exists():
            raise ValueError(f"Playbook not found: {playbook_path}")

        # Load actual playbook
        with open(playbook) as f:
            playbook_data = yaml.safe_load(f)

        # Validate playbook_data is usable (empty file yields None)
        if playbook_data is None:
            playbook_data = []

        actual_roles = extract_playbook_roles(playbook_data)

        # Get expected roles
        expected_roles = self.generate()

        # Build role maps for comparison
        actual_role_map: Dict[str, Optional[str]] = {
            r.role: r.condition for r in actual_roles
        }
        expected_role_map: Dict[str, Optional[str]] = {
            r.role: r.condition for r in expected_roles
        }

        # Find differences. Overlay-gated roles are compared like any other
        # role: generate() includes them (profiles/overlays/ is their source).
        missing_role_names = expected_role_map.keys() - actual_role_map.keys()
        extra_role_names = actual_role_map.keys() - expected_role_map.keys()
        common_role_names = actual_role_map.keys() & expected_role_map.keys()

        # Build PlaybookRole tuples for missing and extra
        missing_roles = tuple(
            PlaybookRole(role=name, tags=(), condition=expected_role_map[name])
            for name in sorted(missing_role_names)
        )
        extra_roles = tuple(
            PlaybookRole(role=name, tags=(), condition=actual_role_map[name])
            for name in sorted(extra_role_names)
        )

        # Check for condition mismatches
        condition_mismatches = []
        for role_name in sorted(common_role_names):
            actual_cond = actual_role_map[role_name]
            expected_cond = expected_role_map[role_name]

            actual_normalized = _normalize_condition(actual_cond)
            expected_normalized = _normalize_condition(expected_cond)

            if actual_normalized != expected_normalized:
                condition_mismatches.append({
                    "role": role_name,
                    "actual": actual_cond,
                    "expected": expected_cond,
                })

        # Check if in sync
        in_sync = (
            not missing_roles and
            not extra_roles and
            not condition_mismatches
        )

        return SyncResult(
            in_sync=in_sync,
            missing_roles=missing_roles,
            extra_roles=extra_roles,
            condition_mismatches=tuple(condition_mismatches),
        )

    def resolve(
        self,
        profile: str,
        host_vars: Optional[Dict[str, Any]] = None,
    ) -> Tuple[PlaybookRole, ...]:
        """
        Generate the role list scoped to a single profile.

        Returns only roles that would run for the specified profile,
        with conditions evaluated against the provided host_vars
        (or unevaluated if no host_vars given).

        This is the single-profile equivalent of generate().

        Args:
            profile: Profile name to resolve
            host_vars: Optional host variables for overlay evaluation

        Returns:
            Tuple of PlaybookRole objects for this profile
        """
        # Use provided host_vars or fall back to instance's host_vars
        hv = host_vars if host_vars is not None else self.host_vars

        # Resolve the profile manifest
        manifest = ManifestResolver(
            profiles_dir=self.profiles_dir, os_family=self.os_family, mode=EvalMode.BUILD
        ).manifest(profile, host_vars=hv)

        # Convert RoleCondition to PlaybookRole
        return tuple(
            PlaybookRole(role=rc.role, tags=rc.tags, condition=rc.condition or None)
            for rc in manifest.roles
        )

    def explain(self, role_name: str) -> str:
        """
        Return a human-readable explanation of why a role has its condition.

        Shows the chain: which profiles contain the role, what annotations
        it carries, what the annotation-based condition is, what the
        profile-gate condition is, and how they combine.

        Args:
            role_name: Name of the role to explain

        Returns:
            Human-readable explanation string
        """
        # DE profiles and their corresponding _is_<de> flags
        de_profiles = {"i3", "hyprland", "gnome", "awesomewm", "kde"}
        profile_to_flag = {
            "i3": "_is_i3",
            "hyprland": "_is_hyprland",
            "gnome": "_is_gnome",
            "awesomewm": "_is_awesomewm",
            "kde": "_is_kde",
        }

        # Find all profiles that contain this role
        profile_names = list_profiles(self.profiles_dir)
        containing_profiles = []
        role_annotations = {}  # profile -> annotations dict

        for profile_name in profile_names:
            try:
                profile_data = load_profile(self.profiles_dir, profile_name)
                roles = profile_data.get("roles", [])

                for role_entry in roles:
                    if isinstance(role_entry, str):
                        if role_entry == role_name:
                            containing_profiles.append(profile_name)
                            role_annotations[profile_name] = {}
                        continue

                    entry_role = role_entry.get("role", "")
                    if entry_role == role_name:
                        containing_profiles.append(profile_name)
                        # Extract annotations
                        role_annotations[profile_name] = {
                            k: v for k, v in role_entry.items()
                            if k in ("os", "requires_display", "requires_config", "config_check", "tags")
                        }
            except (ValueError, KeyError):
                # Skip profiles that can't be loaded
                continue

        # Build explanation
        lines = [f"Role: {role_name}"]
        lines.append("")

        if not containing_profiles:
            lines.append("  This role is not defined in any profile.")
            return "\n".join(lines)

        # List containing profiles
        lines.append(f"  Found in {len(containing_profiles)} profile(s):")
        for profile in sorted(containing_profiles):
            lines.append(f"    - {profile}")
        lines.append("")

        # Show annotations per profile
        lines.append("  Annotations by profile:")
        for profile in sorted(containing_profiles):
            lines.append(f"    {profile}:")
            annotations = role_annotations.get(profile, {})
            if annotations:
                for key, value in sorted(annotations.items()):
                    lines.append(f"      {key}: {value}")
            else:
                lines.append(f"      (no annotations)")
        lines.append("")

        # Compute annotation-based conditions
        lines.append("  Annotation-based conditions:")
        profile_conditions = {}  # profile -> condition string
        translator = AnsibleConditionTranslator(preserve_config_check=True)

        for profile in sorted(containing_profiles):
            annotations = role_annotations.get(profile, {})
            if annotations:
                condition = translator.translate_annotation(
                    annotations,
                    self.host_vars,
                )
                profile_conditions[profile] = condition
                if condition:
                    lines.append(f"    {profile}: {condition}")
                else:
                    lines.append(f"    {profile}: (no condition)")
            else:
                profile_conditions[profile] = ""
                lines.append(f"    {profile}: (no annotations → no condition)")
        lines.append("")

        # Compute profile-gating condition
        all_profile_set = set(profile_names)
        de_members = set(containing_profiles) & de_profiles

        if not de_members:
            profile_gate = ""
            lines.append("  Profile-gating: (none - role not in any DE profile)")
        elif set(containing_profiles) >= all_profile_set:
            profile_gate = ""
            lines.append("  Profile-gating: (none - role in all profiles including headless)")
        elif de_members == de_profiles:
            profile_gate = "_has_display"
            lines.append("  Profile-gating: _has_display (role in all DE profiles)")
        elif len(de_members) == 1:
            profile_gate = profile_to_flag[next(iter(de_members))]
            lines.append(f"  Profile-gating: {profile_gate} (role exclusive to one DE profile)")
        else:
            profile_gate = " or ".join(
                profile_to_flag[p] for p in sorted(de_members)
            )
            lines.append(f"  Profile-gating: {profile_gate} (role in subset of DE profiles)")
        lines.append("")

        # Show final combined condition
        lines.append("  Final condition:")
        annotation_conditions = [c for c in profile_conditions.values() if c]

        if annotation_conditions and profile_gate:
            # Both annotation and profile-gating conditions exist
            combined = f"({profile_gate}) and ({' or '.join(annotation_conditions)})"
            lines.append(f"    {combined}")
        elif annotation_conditions:
            # Only annotation-based conditions
            if len(annotation_conditions) == 1:
                lines.append(f"    {annotation_conditions[0]}")
            else:
                combined = f"({' or '.join(annotation_conditions)})"
                lines.append(f"    {combined}")
        elif profile_gate:
            # Only profile-gating condition
            lines.append(f"    {profile_gate}")
        else:
            # No condition at all
            lines.append("    (unconditional - runs on all systems)")

        return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI subcommands
# ---------------------------------------------------------------------------

def _cmd_resolve(args: argparse.Namespace) -> int:
    """Output _ResolvedProfile as JSON to stdout; exit 1 on error."""
    try:
        result = resolve(
            profile=args.profile,
            display_manager=args.display_manager,
            desktop_environment=args.desktop_environment,
            disable_i3=args.disable_i3,
            disable_hyprland=args.disable_hyprland,
            disable_gnome=args.disable_gnome,
            disable_awesomewm=args.disable_awesomewm,
            disable_kde=args.disable_kde,
            profiles_dir=args.profiles_dir,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(asdict(result)))
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    """Validate all profiles and overlays; write errors to stderr; exit 1 on any failure."""
    # Validate profiles
    profiles_path = Path(args.profiles_dir)
    all_names = [
        p.stem
        for p in profiles_path.glob("*.yml")
        if not p.stem.startswith("_")
    ]

    any_invalid = False
    for name in sorted(all_names):
        errors = validate_profile(args.profiles_dir, name)
        if errors:
            any_invalid = True
            for error in errors:
                print(f"profile {name}: {error}", file=sys.stderr)

    # Validate overlays
    overlay_results = validate_overlays(profiles_dir=args.profiles_dir)
    for overlay_name, errors in overlay_results:
        if errors:
            any_invalid = True
            for error in errors:
                print(f"overlay {overlay_name}: {error}", file=sys.stderr)

    # _sections.yml load + cross-file section conflict check (PRD-159 FR6);
    # collect-all ordering: reported alongside profile/overlay errors above.
    try:
        load_sections(args.profiles_dir)
    except ValueError as exc:
        any_invalid = True
        print(f"_sections.yml: {exc}", file=sys.stderr)
    else:
        conflict_seen = {}  # role -> (section, file label)
        candidates = []
        for path in sorted(profiles_path.glob("*.yml")):
            # _base.yml participates: its roles fold into every profile via
            # extends, so a base-vs-profile conflict is a generation failure
            # and must be reported here. Other '_' files are not profiles.
            if path.stem.startswith("_") and path.stem != "_base":
                continue
            candidates.append((f"profile {path.stem}", path))
        overlays_dir = profiles_path / "overlays"
        if overlays_dir.exists():
            for path in sorted(overlays_dir.glob("*.yml")):
                candidates.append((f"overlay {path.stem}", path))
        for label, path in candidates:
            try:
                data = yaml.safe_load(path.read_text())
            except (yaml.YAMLError, OSError):
                continue  # parse/load errors reported by the loops above
            entries = data.get("roles", []) if isinstance(data, dict) else []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                rname = entry.get("role", "")
                section = entry.get("section", "")
                if (
                    not isinstance(rname, str) or not rname
                    or not isinstance(section, str) or not section
                ):
                    continue  # malformed entries reported by the validators above
                prior = conflict_seen.get(rname)
                if prior and prior[0] != section:
                    print(
                        f"role '{rname}' has conflicting sections: "
                        f"'{prior[0]}' ({prior[1]}) vs '{section}' ({label})",
                        file=sys.stderr,
                    )
                    any_invalid = True
                elif not prior:
                    conflict_seen[rname] = (section, label)

    return 1 if any_invalid else 0


def _cmd_list_profiles(args: argparse.Namespace) -> int:
    """List profiles as space-separated names or a human-readable table."""
    names = list_profiles(args.profiles_dir)

    if args.format == "names":
        print(" ".join(names))
        return 0

    # pretty format: table with name, description, display_manager, desktop_environment
    col_widths = {"name": 14, "description": 40, "display_manager": 16, "desktop_environment": 20}
    header = (
        f"{'NAME':<{col_widths['name']}}"
        f"{'DESCRIPTION':<{col_widths['description']}}"
        f"{'DISPLAY_MANAGER':<{col_widths['display_manager']}}"
        f"DESKTOP_ENVIRONMENT"
    )
    print(header)
    print("-" * len(header))

    for name in names:
        try:
            data = load_profile(args.profiles_dir, name)
        except (ValueError, yaml.YAMLError):
            continue
        description = str(data.get("description", "")).splitlines()[0] if data.get("description") else ""
        dm = str(data.get("display_manager_default", "") or "")
        de = str(data.get("desktop_environment", "") or "")
        print(
            f"{name:<{col_widths['name']}}"
            f"{description:<{col_widths['description']}}"
            f"{dm:<{col_widths['display_manager']}}"
            f"{de}"
        )

    # Also list overlays in pretty format
    overlay_names = _discover_overlay_names(args.profiles_dir)
    if overlay_names:
        print()
        print("Available overlays:")
        listings_repo = _ProfileRepository(args.profiles_dir)
        for name in overlay_names:
            try:
                overlay = listings_repo.overlay(name)
            except (ValueError, yaml.YAMLError, OSError):
                continue
            description = str(overlay.description).splitlines()[0] if overlay.description else ""
            print(f"  {name}: {description}")

    return 0


def _cmd_make_args(args: argparse.Namespace) -> int:
    """Output an Ansible -e flag string suitable for Makefile consumption; exit 1 on error."""
    try:
        result = resolve(profile=args.profile, profiles_dir=args.profiles_dir)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    parts = [f"profile={result.profile}"]
    if result.desktop_environment:
        parts.append(f"desktop_environment={result.desktop_environment}")
    if result.display_manager:
        parts.append(f"display_manager={result.display_manager}")

    print(f'-e "{" ".join(parts)}"')
    return 0


def _cmd_resolve_overlays(args: argparse.Namespace) -> int:
    """Resolve overlays and output JSON with overlays list and flat facts dict; exit 1 on error."""
    try:
        facts = json.loads(args.facts_json) if args.facts_json else {}
    except json.JSONDecodeError as exc:
        print(f"Invalid JSON in --facts-json: {exc}", file=sys.stderr)
        return 1

    if not isinstance(facts, dict):
        print(
            "Invalid --facts-json: top-level JSON value must be an object (mapping).",
            file=sys.stderr,
        )
        return 1

    try:
        resolved_list = resolve_overlays(
            facts=facts,
            has_display=args.has_display,
            is_arch=args.is_arch,
            is_fedora=args.is_fedora,
            profiles_dir=args.profiles_dir,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    # Convert _ResolvedOverlay objects to dict format
    overlays_output = []
    flat_facts = {}

    for resolved in resolved_list:
        overlay_dict = {
            "name": resolved.overlay.name,
            "description": resolved.overlay.description,
            "applies": resolved.applies,
            "roles": []
        }

        for role_entry, applies in resolved.resolved_roles:
            role_dict = {
                "role": role_entry.role,
                "tags": list(role_entry.tags),
                "applies": applies,
                "os": role_entry.os,
                "requires_display": role_entry.requires_display,
            }
            overlay_dict["roles"].append(role_dict)

        overlays_output.append(overlay_dict)

        # One fact per overlay (matching _overlay_<file_stem> convention)
        flat_facts[f"_overlay_{resolved.overlay.stem}"] = resolved.applies

    output = {
        "overlays": overlays_output,
        "facts": flat_facts,
    }

    print(json.dumps(output, indent=2))
    return 0
def _cmd_resolve_role_manifest(args: argparse.Namespace) -> int:
    """Output the resolved RoleManifest as JSON to stdout; exit 1 on error.

    Constructs a RUNTIME-mode ManifestResolver and prints manifest_to_json()
    (PRD-176 FR2): this JSON is the wire contract consumed by the play.yml
    pre_tasks.
    """
    try:
        # Parse host_vars JSON
        host_vars = {}
        if args.host_vars:
            try:
                host_vars = json.loads(args.host_vars)
            except json.JSONDecodeError as exc:
                print(f"Invalid JSON in --host-vars: {exc}", file=sys.stderr)
                return 1

        normalized = args.profile.strip() if args.profile else ""
        if normalized in ("", "manual"):
            target: Union[str, ManualTarget] = ManualTarget(
                display_manager=args.display_manager,
                desktop_environment=args.desktop_environment,
                disable=tuple(
                    de
                    for de, disabled in (
                        ("i3", args.disable_i3),
                        ("hyprland", args.disable_hyprland),
                        ("gnome", args.disable_gnome),
                        ("awesomewm", args.disable_awesomewm),
                        ("kde", args.disable_kde),
                    )
                    if disabled
                ),
            )
        else:
            target = args.profile

        resolver = ManifestResolver(
            profiles_dir=args.profiles_dir,
            os_family=args.os_family,
            mode=EvalMode.RUNTIME,
        )
        manifest = resolver.manifest(target, host_vars=host_vars)
    except (ValueError, yaml.YAMLError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(manifest_to_json(manifest))
    return 0


def _generate_host_vars_json_template(overlay_vars: List[str]) -> str:
    """Generate _host_vars_json Jinja2 template with overlay variables.

    Creates a Jinja2 template that combines all overlay variables
    into JSON format for passing to resolve-role-manifest.

    Args:
        overlay_vars: List of overlay variable names

    Returns:
        Jinja2 template string for _host_vars_json
    """
    if not overlay_vars:
        # Fallback to hardcoded template if no overlays discovered
        return """{{
  {}
  | combine({"laptop": laptop} if laptop is defined else {})
  | combine({"bluetooth": bluetooth} if bluetooth is defined else {})
  | combine({"dotfiles": dotfiles} if dotfiles is defined else {})
  | combine({"goesimage": goesimage} if goesimage is defined else {})
  | combine({"regdomain": regdomain} if regdomain is defined else {})
  | to_json
}}"""

    # Generate dynamic template from discovered overlay variables
    # Use proper Jinja2 formatting with quoted dict keys
    lines = ["{{"]
    lines.append("  {}")
    for var in overlay_vars:
        lines.append(f'  | combine({{"{var}": {var}}} if {var} is defined else {{}})')
    lines.append("  | to_json")
    lines.append("}}")
    return "\n".join(lines)


def _discover_overlay_role_conditions(
    profiles_dir: str,
    os_family: str,
) -> Dict[str, Tuple[str, List[str], str]]:
    """Discover all overlay roles and their gating conditions dynamically.

    Each role's condition combines its declared annotations (os,
    requires_display, config_check — translated exactly like profile
    roles) with the overlay-level flag: ``(<annotations>) and
    _overlay_<name>``. Dropping the annotations would run overlay roles
    on unsupported platforms (e.g. os: archlinux on Debian) or whenever
    the overlay applies regardless of config_check.

    Raises:
        ValueError: If any overlay file fails to load. Generation must
            fail fast here: silently skipping a broken overlay would
            produce an incomplete play.yml; surfacing the error beats a
            CI sync failure with a missing-role diff.
    """
    result: Dict[str, Tuple[str, List[str], str]] = {}
    translator = AnsibleConditionTranslator(
        os_family=os_family,
        preserve_config_check=True,
    )
    overlays_path = Path(profiles_dir) / "overlays"
    if not overlays_path.exists():
        return result
    repo = _ProfileRepository(profiles_dir)
    for overlay_file in sorted(overlays_path.glob("*.yml")):
        overlay_name = overlay_file.stem
        overlay_flag = f"_overlay_{overlay_name}"
        overlay_data = repo.overlay(overlay_name)
        roles_list = overlay_data.roles
        for role_entry in roles_list:
            annotation_cond = ""
            section = ""
            if isinstance(role_entry, str):
                rname = role_entry
                tags = [rname]
            elif isinstance(role_entry, dict):
                rname = role_entry.get("role", "")
                tags = role_entry.get("tags", [rname])
                annotation_cond = translator.translate_annotation(role_entry, {})
                raw_section = role_entry.get("section", "")
                section = raw_section if isinstance(raw_section, str) else ""
            else:
                rname = getattr(role_entry, "role", "")
                tags = getattr(role_entry, "tags", [rname])
            if rname:
                if annotation_cond:
                    condition = f"({annotation_cond}) and {overlay_flag}"
                else:
                    condition = overlay_flag
                result[rname] = (
                    condition, tags if isinstance(tags, list) else [tags], section
                )
    return result

_DE_PROFILES = {"i3", "hyprland", "gnome", "awesomewm", "kde"}
_PROFILE_TO_FLAG = {
    "i3": "_is_i3", "hyprland": "_is_hyprland", "gnome": "_is_gnome",
    "awesomewm": "_is_awesomewm", "kde": "_is_kde",
}


def _profiles_reference_fedora(profiles_dir: str) -> bool:
    """True when any profile or overlay role entry constrains on fedora via os:.

    Scans every profile file (including _base.yml, whose roles fold into all
    profiles) and every overlay. Entries that fail to load are skipped here —
    their load errors surface through the validate/generate paths with full
    context; this scan only decides whether generated play.yml should emit
    the _is_fedora set_fact line.
    """
    for path in sorted(Path(profiles_dir).glob("*.yml")):
        if path.stem.startswith("_") and path.stem != "_base":
            continue
        try:
            data = load_profile(profiles_dir, path.stem)
        except (ValueError, yaml.YAMLError, OSError, RecursionError):
            continue
        for entry in data.get("roles", []):
            if not isinstance(entry, dict) or entry.get("os") is None:
                continue
            try:
                if "fedora" in _normalize_os_annotation(entry["os"], path.stem):
                    return True
            except ValueError:
                continue
    overlays_root = Path(profiles_dir) / "overlays"
    if overlays_root.exists():
        for path in sorted(overlays_root.glob("*.yml")):
            try:
                overlay = _load_overlay(path)
            except (ValueError, yaml.YAMLError, OSError):
                continue
            for role_entry in overlay.roles:
                if role_entry.os is None:
                    continue
                os_values = (
                    (role_entry.os,)
                    if isinstance(role_entry.os, str)
                    else tuple(role_entry.os)
                )
                if "fedora" in os_values:
                    return True
    return False


def _write_merged_playbook(
    profiles_dir: str,
    playbook_path: str,
    os_family: str = "Archlinux",
) -> int:
    """Generate play.yml from profile definitions.

    Reads all profile YAML files, generates the expected play.yml structure
    (with pre_tasks and roles), and writes it to the specified path.

    Preserves:
    - pre_tasks structure (resolve-role-manifest call)
    - Section comments in roles
    - Resilient role wrappers (block/rescue per role, pre_tasks init and
      post_tasks report includes; see resilient_role_wrapper_lines())

    The _host_vars_json template is auto-generated from discovered overlay variables.

    Args:
        profiles_dir: Path to profiles directory
        playbook_path: Path where play.yml should be written
        os_family: OS family for role resolution (default: Archlinux)

    Returns:
        0 on success, 1 on error
    """
    profiles_path = Path(profiles_dir)
    if not profiles_path.exists():
        print(f"Error: Profiles directory does not exist: {profiles_path}", file=sys.stderr)
        return 1
    if not profiles_path.is_dir():
        print(f"Error: Profiles path is not a directory: {profiles_path}", file=sys.stderr)
        return 1

    # Emit the _is_fedora pre_task fact only when some profile or overlay
    # actually constrains on fedora (see _profiles_reference_fedora).
    emit_fedora_fact = _profiles_reference_fedora(profiles_dir)

    # Discover overlay variables for _host_vars_json template
    # Only treat a missing overlays/ directory as non-fatal; let parse errors surface.
    overlays_path = Path(profiles_dir) / "overlays"
    if overlays_path.exists():
        overlay_vars = discover_overlay_variables(profiles_dir)
    else:
        overlay_vars = []
    host_vars_template = _generate_host_vars_json_template(overlay_vars)

    # Merge all profile manifests (includes profile-gating and overlay roles)
    _, expected_role_map, role_tags, _, role_sections = PlaybookGenerator._merged_role_data(
        profiles_dir, os_family, {}, include_overlays=True,
    )

    # Organize roles into emit buckets keyed by section name; section order
    # follows profiles/_sections.yml (dict preserves insertion order). Role
    # order WITHIN a section is merge first-encounter order — profiles are
    # processed in sorted order with section-sorted roles, then overlay
    # roles append — which is deterministic across runs and preserves the
    # committed play.yml's established within-section order (roles are NOT
    # re-sorted alphabetically here).
    sections = load_sections(profiles_dir)
    buckets = {s["name"]: [] for s in sections}
    comments = {s["name"]: s["comment"] for s in sections}

    missing_section_roles = []
    unknown_section_roles = []
    for role_name, condition in expected_role_map.items():
        section_name = role_sections.get(role_name, "")
        if not section_name:
            missing_section_roles.append(role_name)
            continue
        if section_name not in buckets:
            unknown_section_roles.append(
                f"{role_name} has unknown section '{section_name}' "
                f"(not in profiles/_sections.yml)"
            )
            continue
        # Use tags unioned from profile definitions (preserves [fonts], etc.)
        tags = sorted(role_tags.get(role_name, {role_name}))
        buckets[section_name].append((role_name, condition, tags))

    # Fail loud rather than silently dropping roles. Without this guard,
    # adding a role to profiles/ without a section: field yields a playbook
    # silently missing the role (only caught later by sync-playbook).
    if missing_section_roles:
        raise ValueError(
            f"Cannot generate playbook: {len(missing_section_roles)} profile "
            f"role(s) have no section: field: "
            f"{', '.join(sorted(missing_section_roles))}. Add section: <key> "
            f"to each role entry; valid keys are listed in profiles/_sections.yml."
        )
    if unknown_section_roles:
        raise ValueError(
            f"Cannot generate playbook: {len(unknown_section_roles)} profile "
            f"role(s) with unknown section: {', '.join(sorted(unknown_section_roles))}."
        )

    # Write playbook to file with manual YAML formatting
    playbook_file = Path(playbook_path)
    playbook_file.parent.mkdir(parents=True, exist_ok=True)

    with open(playbook_file, "w") as f:
        # Add header comment
        f.write("---\n")
        f.write("# ---------------------------------------------------------------------------\n")
        f.write("# AUTO-GENERATED FILE - DO NOT EDIT BY HAND\n")
        f.write("#\n")
        f.write("# This file is generated from profile definitions in profiles/\n")
        f.write('# To regenerate, run: make generate-playbook\n')
        f.write("# ---------------------------------------------------------------------------\n\n")

        # Write play definition
        f.write("- name: Configure machines\n")
        f.write("  hosts: all\n\n")

        # Write pre_tasks
        f.write("  pre_tasks:\n")
        # Resilience: every run starts with an empty failure collector and no
        # stale report from a previous run (see tasks/resilience/init.yml).
        f.write("    - name: Initialize resilience failure collection\n")
        f.write("      ansible.builtin.include_tasks:\n")
        f.write("        file: tasks/resilience/init.yml\n")
        f.write("        apply:\n")
        f.write("          tags: always\n")
        f.write("      tags: always\n\n")
        f.write('    - name: Resolve unified role manifest\n')
        f.write("      ansible.builtin.command: >-\n")
        f.write("        {{ ansible_playbook_python | default(ansible_python_interpreter) | default('/usr/bin/python3') }}\n")
        f.write("        {{ playbook_dir }}/scripts/profile_dispatcher.py resolve-role-manifest\n")
        f.write("        --profiles-dir \"{{ playbook_dir }}/profiles\"\n")
        f.write("        --profile \"{{ profile | default('manual') }}\"\n")
        f.write("        --os-family \"{{ ansible_facts['os_family'] }}\"\n")
        f.write("        {{ (display_manager is defined) | ternary('--display-manager \"' ~ (display_manager | default('')) ~ '\"', '') }}\n")
        f.write("        {{ (desktop_environment is defined) | ternary('--desktop-environment \"' ~ (desktop_environment | default('')) ~ '\"', '') }}\n")
        f.write("        {{ (disable_i3 is defined and disable_i3) | ternary('--disable-i3', '') }}\n")
        f.write("        {{ (disable_hyprland is defined and disable_hyprland) | ternary('--disable-hyprland', '') }}\n")
        f.write("        {{ (disable_gnome is defined and disable_gnome) | ternary('--disable-gnome', '') }}\n")
        f.write("        {{ (disable_awesomewm is defined and disable_awesomewm) | ternary('--disable-awesomewm', '') }}\n")
        f.write("        {{ (disable_kde is defined and disable_kde) | ternary('--disable-kde', '') }}\n")
        f.write("        --host-vars '{{ _host_vars_json }}'\n")
        f.write("      vars:\n")
        f.write(f"        _host_vars_json: >-\n")
        # Write the host_vars template with proper indentation
        for line in host_vars_template.split("\n"):
            f.write(f"          {line}\n")
        f.write("      register: _manifest_result\n")
        f.write("      changed_when: false\n")
        f.write("      check_mode: false\n")
        # Controller-side on purpose: profiles/ and scripts/profile_dispatcher.py
        # exist only where ansible-playbook runs. Delegation changes where the
        # command executes, not whose variables and facts template it, so each
        # host still resolves its own manifest.
        f.write("      delegate_to: localhost\n")
        f.write("      tags: always\n\n")

        f.write('    - name: Set profile facts from resolved manifest\n')
        f.write("      vars:\n")
        f.write("        _manifest: \"{{ _manifest_result.stdout | from_json }}\"\n")
        f.write("        _pf: \"{{ _manifest.profile_flags }}\"\n")
        f.write("      ansible.builtin.set_fact:\n")
        f.write("        _profile: \"{{ _manifest.profile }}\"\n")
        f.write("        _dm: \"{{ _pf._dm | default('', true) }}\"\n")
        f.write("        _has_display: \"{{ _pf._has_display }}\"\n")
        f.write("        _is_i3: \"{{ _pf._is_i3 }}\"\n")
        f.write("        _is_hyprland: \"{{ _pf._is_hyprland }}\"\n")
        f.write("        _is_gnome: \"{{ _pf._is_gnome }}\"\n")
        f.write("        _is_awesomewm: \"{{ _pf._is_awesomewm }}\"\n")
        f.write("        _is_kde: \"{{ _pf._is_kde }}\"\n")
        f.write("        _is_arch: \"{{ _pf._is_arch }}\"\n")
        if emit_fedora_fact:
            # Emitted only when some profile/overlay constrains on fedora, so
            # generated play.yml stays byte-identical to the committed file
            # until the wiring wave adds fedora annotations (check-sync gate).
            # `| default(false)` keeps Arch/Debian hosts — whose runtime
            # manifest omits the flag — well-defined.
            f.write("        _is_fedora: \"{{ _pf._is_fedora | default(false) }}\"\n")
        f.write("      tags: always\n\n")

        f.write('    - name: Set overlay facts from resolved manifest\n')
        f.write("      vars:\n")
        f.write("        _manifest: \"{{ _manifest_result.stdout | from_json }}\"\n")
        f.write("        _of: \"{{ _manifest.overlay_flags }}\"\n")
        f.write("      ansible.builtin.set_fact:\n")
        for var_name in sorted(overlay_vars):
            f.write(f"        _overlay_{var_name}: \"{{{{ _of._overlay_{var_name} | default(false) }}}}\"\n")
        # Also emit per-role overlay flags from all discovered overlays
        # These are derived from the overlay roles themselves
        all_overlay_role_flags = set()
        writer_repo = _ProfileRepository(profiles_dir)
        for overlay_name in _discover_overlay_names(profiles_dir):
            try:
                od = writer_repo.overlay(overlay_name)
                roles_list = od.roles
                for r in roles_list:
                    rname = r if isinstance(r, str) else r.get("role", "")
                    if rname:
                        flag = f"_overlay_{rname}"
                        if flag not in {f"_overlay_{v}" for v in overlay_vars}:
                            all_overlay_role_flags.add((rname, flag))
            except (ValueError, yaml.YAMLError):
                pass
        for rname, flag in sorted(all_overlay_role_flags):
            f.write(f"        {flag}: \"{{{{ _of.{flag} | default(false) }}}}\"\n")
        f.write("      tags: always\n\n")

        # Write roles as resilient task wrappers: each role runs inside a
        # block/rescue so a failing role is recorded and skipped instead of
        # aborting the whole run (see resilient_role_wrapper_lines()).
        f.write("  tasks:\n")
        for section_name, section_roles in buckets.items():
            if section_roles:
                # Add section comment
                f.write("    # -------------------------------------------------------------------------\n")
                f.write(f"    # {comments[section_name]}\n")
                f.write("    # -------------------------------------------------------------------------\n")
                # Write roles in this section (double-quoted tags for Makefile grep compat)
                for role_name, condition, tags in section_roles:
                    for line in resilient_role_wrapper_lines(role_name, condition, tags):
                        f.write(line + "\n")

        # End-of-run report: summarizes every rescued failure and writes the
        # machine-readable report consumed by `make rerun-failed`.
        f.write("\n  post_tasks:\n")
        f.write("    - name: Report resilience failures at the end of the run\n")
        f.write("      ansible.builtin.include_tasks:\n")
        f.write("        file: tasks/resilience/failure-report.yml\n")
        f.write("        apply:\n")
        f.write("          tags: always\n")
        f.write("      tags: always\n")

    print(f"Generated {playbook_path} from profile definitions")
    return 0


def _cmd_generate_playbook(args: argparse.Namespace) -> int:
    """Generate play.yml from profile definitions.

    When --write is provided, writes the complete play.yml structure
    (with pre_tasks and roles) to the specified path.

    When --write is omitted, outputs merged role manifest JSON to stdout
    (aggregated from all profiles, same as what would be written to play.yml).
    """
    profiles_path = Path(args.profiles_dir)
    if not profiles_path.exists():
        print(f"Error: Profiles directory does not exist: {profiles_path}", file=sys.stderr)
        return 1
    if not profiles_path.is_dir():
        print(f"Error: Profiles path is not a directory: {profiles_path}", file=sys.stderr)
        return 1

    os_family = args.os_family or "Archlinux"
    if args.write_path:
        # Write mode: generate complete playbook
        try:
            return _write_merged_playbook(
                profiles_dir=args.profiles_dir,
                playbook_path=args.write_path,
                os_family=os_family,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    else:
        # Stdout mode: output merged role manifest JSON
        try:
            role_to_profiles, expected_role_map, role_tags, profile_names, _ = \
                PlaybookGenerator._merged_role_data(
                    args.profiles_dir, os_family, {}, include_overlays=True,
                )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        # Build output JSON
        roles_output = []
        for role_name in sorted(expected_role_map.keys()):
            roles_output.append({
                "role": role_name,
                "tags": sorted(role_tags[role_name]),
                "condition": expected_role_map[role_name],
                "source": sorted(role_to_profiles[role_name]),
            })

        output = {
            "os_family": os_family,
            "profiles": profile_names,
            "roles": roles_output,
        }

        print(json.dumps(output, indent=2))
        return 0


def _cmd_sync_playbook(args: argparse.Namespace) -> int:
    """
    Compare actual play.yml roles with profile-derived expected roles.

    Uses PlaybookGenerator.sync_check() to compare the playbook against
    all profile definitions. Outputs a human-readable diff on drift.

    Exits 1 on drift in --check mode; otherwise outputs diff to stdout.
    """
    try:
        generator = PlaybookGenerator(
            profiles_dir=args.profiles_dir,
            os_family="Archlinux",
            host_vars={},
        )
        result = generator.sync_check(args.playbook)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if result.in_sync:
        print("play.yml is in sync with profile definitions")
        return 0

    # Output the diff
    print("play.yml is out of sync with profile definitions:\n")

    if result.missing_roles:
        print("Missing roles (in profiles but not in play.yml):")
        for role in result.missing_roles:
            if role.condition:
                print(f"  - {role.role} (when: {role.condition})")
            else:
                print(f"  - {role.role}")
        print()

    if result.extra_roles:
        print("Extra roles (in play.yml but not in any profile):")
        for role in result.extra_roles:
            if role.condition:
                print(f"  - {role.role} (when: {role.condition})")
            else:
                print(f"  - {role.role}")
        print()

    if result.condition_mismatches:
        print("Condition mismatches:")
        for mismatch in result.condition_mismatches:
            print(f"  - {mismatch['role']}:")
            print(f"      actual:   {mismatch['actual']}")
            print(f"      expected: {mismatch['expected']}")
        print()

    if args.check:
        return 1

    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="profile_dispatcher.py",
        description="Profile Dispatcher: resolve and inspect Ansible profiles.",
    )
    subparsers = parser.add_subparsers(dest="subcommand")

    # --- resolve ---
    p_resolve = subparsers.add_parser(
        "resolve",
        help="Resolve a profile to JSON (suitable for Ansible script module).",
    )
    p_resolve.add_argument("--profile", default=None, help="Profile name (e.g. i3, headless)")
    p_resolve.add_argument("--display-manager", dest="display_manager", default=None)
    p_resolve.add_argument("--desktop-environment", dest="desktop_environment", default=None)
    p_resolve.add_argument("--disable-i3", dest="disable_i3", action="store_true")
    p_resolve.add_argument("--disable-hyprland", dest="disable_hyprland", action="store_true")
    p_resolve.add_argument("--disable-gnome", dest="disable_gnome", action="store_true")
    p_resolve.add_argument("--disable-awesomewm", dest="disable_awesomewm", action="store_true")
    p_resolve.add_argument("--disable-kde", dest="disable_kde", action="store_true")
    p_resolve.add_argument(
        "--profiles-dir", dest="profiles_dir", default=_DEFAULT_PROFILES_DIR
    )

    # --- validate ---
    p_validate = subparsers.add_parser(
        "validate",
        help="Validate all profiles; exit 1 if any are invalid.",
    )
    p_validate.add_argument(
        "--profiles-dir", dest="profiles_dir", default=_DEFAULT_PROFILES_DIR
    )

    # --- list-profiles ---
    p_list = subparsers.add_parser(
        "list-profiles",
        help="List available profile names.",
    )
    p_list.add_argument(
        "--format",
        choices=["names", "pretty"],
        default="names",
        help="Output format: 'names' (space-separated) or 'pretty' (table).",
    )
    p_list.add_argument(
        "--profiles-dir", dest="profiles_dir", default=_DEFAULT_PROFILES_DIR
    )

    # --- make-args ---
    p_make_args = subparsers.add_parser(
        "make-args",
        help='Output -e "profile=X ..." string for Makefile consumption.',
    )
    p_make_args.add_argument("--profile", required=True, help="Profile name")
    p_make_args.add_argument(
        "--profiles-dir", dest="profiles_dir", default=_DEFAULT_PROFILES_DIR
    )

    # --- resolve-role-manifest ---
    p_manifest = subparsers.add_parser(
        "resolve-role-manifest",
        help="Resolve a complete role manifest with computed conditions.",
    )
    p_manifest.add_argument("--profile", default=None, help="Profile name (e.g. i3, headless)")
    p_manifest.add_argument("--display-manager", dest="display_manager", default=None)
    p_manifest.add_argument("--desktop-environment", dest="desktop_environment", default=None)
    p_manifest.add_argument("--disable-i3", dest="disable_i3", action="store_true")
    p_manifest.add_argument("--disable-hyprland", dest="disable_hyprland", action="store_true")
    p_manifest.add_argument("--disable-gnome", dest="disable_gnome", action="store_true")
    p_manifest.add_argument("--disable-awesomewm", dest="disable_awesomewm", action="store_true")
    p_manifest.add_argument("--disable-kde", dest="disable_kde", action="store_true")
    p_manifest.add_argument(
        "--host-vars",
        dest="host_vars",
        default=None,
        help="Host variables as JSON string for config_check evaluation",
    )
    p_manifest.add_argument(
        "--os-family",
        dest="os_family",
        default="Archlinux",
        type=_normalize_os_family,
        choices=["Archlinux", "Debian", "Fedora"],
        help="OS family for condition translation (ansible os_family aliases like RedHat map to Fedora)",
    )
    p_manifest.add_argument(
        "--profiles-dir", dest="profiles_dir", default=_DEFAULT_PROFILES_DIR
    )

    # --- resolve-overlays ---
    p_overlays = subparsers.add_parser(
        "resolve-overlays",
        help="Resolve overlays against host facts and output JSON.",
    )
    p_overlays.add_argument(
        "--facts-json",
        dest="facts_json",
        default=None,
        help="Host facts as JSON string",
    )
    p_overlays.add_argument(
        "--has-display",
        dest="has_display",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Whether this machine has a display server",
    )
    p_overlays.add_argument(
        "--is-arch",
        dest="is_arch",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Whether this is an Arch Linux system (default: true)",
    )
    p_overlays.add_argument(
        "--is-fedora",
        dest="is_fedora",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Whether this is a Fedora system (default: false; overrides --is-arch)",
    )
    p_overlays.add_argument(
        "--profiles-dir", dest="profiles_dir", default=_DEFAULT_PROFILES_DIR
    )

    # --- generate-playbook ---
    p_generate = subparsers.add_parser(
        "generate-playbook",
        help="Generate play.yml from profile definitions.",
    )
    p_generate.add_argument(
        "--write",
        dest="write_path",
        default=None,
        help="Path to write play.yml file (if omitted, outputs role manifest JSON to stdout)",
    )
    p_generate.add_argument(
        "--os-family", dest="os_family", default=None,
        help="OS family for role resolution (default: Archlinux)"
    )
    p_generate.add_argument(
        "--profiles-dir", dest="profiles_dir", default=_DEFAULT_PROFILES_DIR
    )

    # --- sync-playbook ---
    p_sync = subparsers.add_parser(
        "sync-playbook",
        help="Compare play.yml roles with profile-derived expected roles.",
    )
    p_sync.add_argument(
        "--playbook",
        default=str(Path(__file__).parent.parent / "play.yml"),
        help="Path to play.yml file",
    )
    p_sync.add_argument(
        "--check",
        action="store_true",
        help="CI mode: exit 1 on drift, no output changes",
    )
    p_sync.add_argument(
        "--profiles-dir", dest="profiles_dir", default=_DEFAULT_PROFILES_DIR
    )

    return parser


# ansible_facts['os_family'] is "RedHat" on Fedora; the generated play.yml
# pre-task passes it to resolve-role-manifest verbatim, so the CLI boundary
# accepts the alias and resolves it to Fedora. Canonical values pass through
# unchanged; anything else keeps argparse's exact-match rejection.
_OS_FAMILY_ALIASES = {"RedHat": "Fedora"}


def _normalize_os_family(value: str) -> str:
    """CLI type hook: map ansible os_family aliases onto dispatcher families."""
    return _OS_FAMILY_ALIASES.get(value, value)


def main(argv: Optional[list] = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse calls sys.exit(0) for --help and sys.exit(2) for parse errors.
        # Re-raise for --help (exit code 0); convert parse errors to return 1.
        if exc.code == 0:
            return 0
        parser.print_usage(sys.stderr)
        return 1

    if args.subcommand is None:
        parser.print_usage(sys.stderr)
        return 1

    dispatch = {
        "resolve": _cmd_resolve,
        "resolve-role-manifest": _cmd_resolve_role_manifest,
        "resolve-overlays": _cmd_resolve_overlays,
        "sync-playbook": _cmd_sync_playbook,
        "generate-playbook": _cmd_generate_playbook,
        "validate": _cmd_validate,
        "list-profiles": _cmd_list_profiles,
        "make-args": _cmd_make_args,
    }
    return dispatch[args.subcommand](args)


if __name__ == "__main__":
    sys.exit(main())
