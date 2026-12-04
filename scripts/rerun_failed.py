#!/usr/bin/env python3
"""Pick the roles to rerun from the resilience failure report.

Reads the report written during every playbook run (the newest report this
machine wrote in ``~/.cache/my-configuration/``: ``failures.json``, or
``failures.<host>.json`` after a multi-host run; honors a
``resilience_report_path`` set in group_vars, see
tasks/resilience/write-report.yml), maps each failed
role to its playbook tags by parsing play.yml, and prints the comma-separated
tag list plus the -e arguments that restore the original run's profile
context, for:

    make configure TAGS="<tags>" ANSIBLE_EXTRA="<-e ... restore args>"

which is what ``make rerun-failed`` runs for you.

Exit codes:
    0 - tags printed on stdout (possibly empty when there is nothing to do)
    1 - the report exists but cannot be parsed, or play.yml cannot be read

Diagnostics always go to stderr; stdout carries only the requested values.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from profile_dispatcher import extract_playbook_roles  # noqa: E402

DEFAULT_REPORT = Path("~/.cache/my-configuration/failures.json").expanduser()
# A multi-host run names each host's report failures.<inventory host>.json.
_REPORT_STEM = "failures"
ENV_REPORT_VAR = "RESILIENCE_FAILURES_PATH"
GROUP_VARS_DIR = REPO_ROOT / "group_vars" / "all"
# group_vars precedence: base.yml first, machine-local local.yml overrides.
GROUP_VARS_FILES = ("base.yml", "local.yml")

# Profile context keys recorded in the report and restored via -e on rerun.
PROFILE_KEYS = ("profile", "display_manager", "desktop_environment")
DISABLE_FLAGS = ("i3", "hyprland", "gnome", "awesomewm", "kde")
# Name of the extra-vars file written next to the failure report when a
# rerun needs to restore selection context (see write_extra_vars_file).
EXTRA_VARS_FILENAME = "rerun-extra-vars.json"
# Prefix for the securely-created fallback file in the shared temp dir
# (see _write_fallback_extra_vars).
_FALLBACK_PREFIX = "rerun-extra-vars-"

_HOME_LOOKUP_RE = re.compile(
    r"\{\{\s*lookup\(\s*[\"']env[\"']\s*,\s*[\"']HOME[\"']\s*\)\s*\}\}", re.IGNORECASE
)


def _expand_home_lookup(value: str) -> Optional[str]:
    """Expand the lookup('env','HOME') idiom; None if other Jinja remains."""
    expanded = _HOME_LOOKUP_RE.sub(os.environ.get("HOME", "~"), value)
    if "{{" in expanded or "{%" in expanded:
        return None
    return expanded


def report_path_from_group_vars() -> Optional[Path]:
    """Read resilience_report_path from group_vars (local.yml overrides base).

    Keeps the reader on the same path the playbook writer uses when a machine
    overrides it in group_vars/all/local.yml, so `make rerun-failed` can never
    read a different (stale) report than the run just wrote.
    """
    try:
        import yaml
    except ImportError:
        return None

    path_value: Optional[str] = None
    for name in GROUP_VARS_FILES:
        gv = GROUP_VARS_DIR / name
        if not gv.is_file():
            continue
        try:
            data = yaml.safe_load(gv.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001 - a broken group_vars file is fatal elsewhere
            return None
        if isinstance(data, dict) and data.get("resilience_report_path"):
            path_value = str(data["resilience_report_path"])

    if not path_value:
        return None
    expanded = _expand_home_lookup(path_value)
    if expanded is None:
        print(
            "note: group_vars resilience_report_path uses unsupported Jinja;"
            " falling back to the default report path",
            file=sys.stderr,
        )
        return None
    return Path(expanded).expanduser()


def _machine_label(value: str) -> str:
    """Lower-cased first label of a hostname (`Tracks.LAN` -> `tracks`)."""
    return value.strip().split(".")[0].lower()


def _is_per_host_report(path: Path) -> bool:
    """True for the writer's multi-host name, `failures.<inventory host>.json`."""
    return path.name != DEFAULT_REPORT.name and path.name.startswith(
        f"{_REPORT_STEM}."
    )


def _name_claims_this_machine(path: Path) -> bool:
    """True when the file name alone denotes a report of this machine."""
    if path.name == DEFAULT_REPORT.name:
        return True
    suffix = path.name[len(_REPORT_STEM) + 1 : -len(".json")]
    here = _machine_label(socket.gethostname())
    # The inventory name is written verbatim: `Tracks` and `tracks.lan` name
    # this machine as surely as `tracks`.
    return _machine_label(suffix) in ("localhost", here)


def _written_on_this_machine(path: Path, report: dict) -> bool:
    """True when `report`, loaded from `path`, was written on this machine.

    A report records the hostname of the machine that wrote it. Reports
    without that field (older playbook, or a run that gathered no facts)
    can only be judged by their file name.
    """
    recorded = _machine_label(str(report.get("hostname") or ""))
    if recorded:
        return recorded == _machine_label(socket.gethostname())
    return _name_claims_this_machine(path)


def _read_report_quietly(path: Path) -> Optional[dict]:
    """Like load_report(), but an unreadable file counts as absent."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def newest_report_path(directory: Path) -> Optional[Path]:
    """Newest report in `directory` that this machine wrote; None if there is none.

    Single-host and multi-host runs leave differently named reports next to
    each other, and a shared home directory also holds other machines'
    reports, so only this machine's newest report describes the last run.
    A report that a run starting meanwhile removes counts as absent.
    """
    candidates = [
        path
        for pattern in (DEFAULT_REPORT.name, f"{_REPORT_STEM}.*.json")
        for path in directory.glob(pattern)
    ]
    owned: List[Tuple[float, Path]] = []
    for candidate in sorted(candidates):
        report = _read_report_quietly(candidate)
        if report is None or not _written_on_this_machine(candidate, report):
            continue
        try:
            owned.append((candidate.stat().st_mtime, candidate))
        except OSError:
            # A run that started meanwhile removed it after it was read.
            continue
    # Newest first; the stable sort keeps name order among equal mtimes.
    owned.sort(key=lambda entry: entry[0], reverse=True)
    for _, candidate in owned:
        # A report removed meanwhile must not shadow one that is still there.
        if candidate.is_file():
            return candidate
    return None


def default_report_path() -> Path:
    """Report path: $RESILIENCE_FAILURES_PATH, group_vars, else the newest own."""
    env = os.environ.get(ENV_REPORT_VAR)
    if env:
        return Path(env).expanduser()
    from_group_vars = report_path_from_group_vars()
    if from_group_vars is not None:
        return from_group_vars
    newest = newest_report_path(DEFAULT_REPORT.parent)
    if newest is not None:
        return newest
    default = _read_report_quietly(DEFAULT_REPORT)
    if default is not None and not _written_on_this_machine(DEFAULT_REPORT, default):
        # Another machine's `failures.json` (shared home directory) must not read
        # as this machine's last run. The name this machine's own report takes
        # loads as absent: newest_report_path() skips it only when unreadable.
        return DEFAULT_REPORT.with_name(
            f"{_REPORT_STEM}.{_machine_label(socket.gethostname())}.json"
        )
    return DEFAULT_REPORT


def load_report(path: Path) -> Optional[dict]:
    """Load the failure report; None when missing or empty."""
    if not path.is_file():
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        print(f"error: cannot parse failure report {path}: {exc}", file=sys.stderr)
        raise SystemExit(1)
    return data if isinstance(data, dict) else None


def role_to_tags_map(playbook_path: Path) -> dict:
    """Map role name -> tag list from play.yml (resilient wrapper format)."""
    import yaml

    try:
        with open(playbook_path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except (yaml.YAMLError, OSError) as exc:
        print(f"error: cannot parse playbook {playbook_path}: {exc}", file=sys.stderr)
        raise SystemExit(1)

    mapping: dict = {}
    for entry in extract_playbook_roles(data):
        if entry.role not in mapping and entry.tags:
            mapping[entry.role] = list(entry.tags)
    return mapping


def failed_role_tags(report: dict, playbook_path: Path) -> List[str]:
    """Ordered, deduplicated tags covering every failure in the report."""
    failures = report.get("failures", [])
    if not isinstance(failures, list):
        return []

    tag_map = role_to_tags_map(playbook_path)
    tags: List[str] = []
    unmapped: List[str] = []

    for failure in failures:
        if not isinstance(failure, dict):
            continue
        role = failure.get("role")
        if not role:
            continue
        role_tags = tag_map.get(role)
        if role_tags is None:
            unmapped.append(str(role))
            continue
        for tag in role_tags:
            if tag not in tags:
                tags.append(tag)

    if unmapped:
        print(
            "note: failure role(s) not present in play.yml (no tag to rerun,"
            " fix or remove them): " + ", ".join(sorted(set(unmapped))),
            file=sys.stderr,
        )
    return tags


def load_group_vars() -> dict:
    """Merged group_vars/all/{base,local}.yml values (local overrides base).

    Used to filter restore args: values the rerun would read from group_vars
    anyway are not re-passed, so only genuine command-line overrides from the
    failed run (values that differ from the machine's current group_vars)
    are restored. Returns {} when the files are missing or unparseable.
    """
    try:
        import yaml
    except ImportError:
        return {}

    merged: dict = {}
    for name in GROUP_VARS_FILES:
        gv = GROUP_VARS_DIR / name
        if not gv.is_file():
            continue
        try:
            data = yaml.safe_load(gv.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            return {}
        if isinstance(data, dict):
            merged.update(data)
    return merged


def _write_fallback_extra_vars(restore: dict) -> Path:
    """Write the overrides into the shared temp dir, securely.

    The fallback is only used when the report-path-derived location is not
    shell-safe (e.g. spaces in resilience_report_path). The shared temp dir
    is world-writable, so the file is created atomically with mkstemp
    (O_EXCL, unpredictable name): another local user can neither pre-create
    the path nor plant a symlink for Path.write_text to follow. Only the
    newest fallback file is kept.
    """
    stale = _fallback_extra_vars_paths()
    fd, name = tempfile.mkstemp(
        prefix=f"{_FALLBACK_PREFIX}{os.getuid()}-",
        suffix=".json",
        dir=str(Path(tempfile.gettempdir())),
    )
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(restore, indent=2, sort_keys=True))
    for p in stale:
        p.unlink(missing_ok=True)
    return Path(name)


def _fallback_extra_vars_paths() -> List[Path]:
    """Fallback files previously written by this user (best-effort cleanup)."""
    return sorted(
        Path(tempfile.gettempdir()).glob(f"{_FALLBACK_PREFIX}{os.getuid()}-*.json")
    )


def _as_bool(value) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1")
    return None


def profile_restore_dict(report: dict, group_vars: Optional[dict] = None) -> dict:
    """Selection-context overrides to restore on rerun, as a plain dict.

    A plain `make configure` on a host whose local vars select a different
    (or no) profile would skip the very roles that failed -- e.g. a failed
    hyprland role is skipped when nothing sets desktop_environment=hyprland,
    and a failed laptop role is skipped when laptop is not enabled locally.
    Restoring the recorded values makes the rerun re-select them. Values that
    match the machine's current group_vars are skipped: the rerun reads them
    from there anyway, so only real command-line overrides come back.

    Returns {} when the rerun needs no overrides.
    """
    if group_vars is None:
        group_vars = load_group_vars()

    restore: dict = {}
    for key in PROFILE_KEYS:
        value = report.get(key)
        if isinstance(value, str) and value.strip():
            if str(group_vars.get(key, "")).strip() != value.strip():
                restore[key] = value.strip()

    disabled = report.get("disabled_roles")
    if isinstance(disabled, list):
        for role in disabled:
            if role in DISABLE_FLAGS and not _as_bool(group_vars.get(f"disable_{role}")):
                restore[f"disable_{role}"] = True

    laptop = _as_bool(report.get("laptop"))
    if laptop is not None and laptop != bool(group_vars.get("laptop", False)):
        restore["laptop"] = laptop

    user_env = _as_bool(report.get("user_environment"))
    if user_env is not None and user_env != bool(group_vars.get("user_environment", True)):
        restore["user_environment"] = user_env

    bt_disable = _as_bool(report.get("bluetooth_disable"))
    gv_bt = group_vars.get("bluetooth")
    gv_bt_disable = (
        _as_bool(gv_bt.get("disable")) if isinstance(gv_bt, dict) else None
    )
    if bt_disable is not None and bt_disable != (gv_bt_disable or False):
        # Merge over the machine's current bluetooth dict so other keys (if
        # the dict ever grows beyond `disable`) survive the override.
        restore["bluetooth"] = {
            **(gv_bt if isinstance(gv_bt, dict) else {}),
            "disable": bt_disable,
        }

    return restore


def _shell_safe(path: Path) -> bool:
    """True when the absolute path survives unquoted $(ANSIBLE_EXTRA) expansion.

    The configure recipe expands ANSIBLE_EXTRA unquoted, so the @file operand
    must be a single shell word: no spaces, no glob characters, no quotes.
    Embedding quotes inside the value does not help (quote removal does not
    apply to variable-expansion results), so hostile paths fall back to a
    safe location instead.
    """
    return bool(re.fullmatch(r"[A-Za-z0-9._/+-]+", str(path)))


def write_extra_vars_file(report: dict, report_path: Path) -> str:
    """Write the restore overrides to a JSON file; return the -e argument.

    The overrides are passed as `-e @<absolute path>` (a single word: no
    spaces, commas or braces) because inline JSON is mangled by the shell
    when the Makefile expands $(ANSIBLE_EXTRA) unquoted -- bash brace
    expansion splits `{"a":1,"b":2}` into separate words -- and k=v strings
    lose native types. The file is written next to the failure report when
    that path is shell-safe, otherwise in a space-free temp location; it is
    removed again when no overrides are needed, so it never goes stale.
    """
    restore = profile_restore_dict(report)
    if not restore:
        (report_path.parent / EXTRA_VARS_FILENAME).unlink(missing_ok=True)
        for p in _fallback_extra_vars_paths():
            p.unlink(missing_ok=True)
        return ""

    path = report_path.parent / EXTRA_VARS_FILENAME
    if not _shell_safe(path.resolve()):
        path = _write_fallback_extra_vars(restore)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(restore, indent=2, sort_keys=True), encoding="utf-8")
    resolved = path.resolve()
    assert _shell_safe(resolved), f"extra-vars path is not shell-safe: {resolved}"
    return f"-e @{resolved}"


def _warn_incomplete(report: dict) -> None:
    status = report.get("status")
    if status and status != "complete":
        print(
            f"note: the report status is '{status}' (the run did not reach its"
            " end-of-run report); the failures listed are those collected"
            " before the abort and may be partial",
            file=sys.stderr,
        )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rerun_failed.py",
        description="Derive the roles to rerun from the resilience failure report.",
    )
    parser.add_argument(
        "--report",
        default=None,
        help=f"Failure report path (default: ${ENV_REPORT_VAR}, group_vars resilience_report_path, or the newest of {DEFAULT_REPORT.parent}/failures*.json written by this machine)",
    )
    parser.add_argument(
        "--playbook",
        default=str(REPO_ROOT / "play.yml"),
        help="play.yml used to map role names to tags (default: repo play.yml)",
    )
    parser.add_argument(
        "--tags-only",
        action="store_true",
        help="Print only the comma-separated tag list (for scripting)",
    )
    parser.add_argument(
        "--write-extra-vars",
        action="store_true",
        help="Write the selection-context overrides as JSON next to the report"
        " and print the `-e @<file>` argument that loads them",
    )
    args = parser.parse_args(argv)

    report_path = Path(args.report).expanduser() if args.report else default_report_path()
    report = load_report(report_path)
    if report is None:
        if not args.tags_only and not args.write_extra_vars:
            print(
                f"No failure report at {report_path}: the last run either had no"
                " failures or did not reach the end-of-run report"
                " (e.g. it was aborted).",
                file=sys.stderr,
            )
        print("")
        return 0

    if not args.report and not args.write_extra_vars and _is_per_host_report(report_path):
        print(
            f"note: {report_path} is this machine's report of a multi-host run;"
            " make rerun-failed covers this machine only (another host:"
            " make push LIMIT=<host> TAGS=<failed tags>)",
            file=sys.stderr,
        )
    _warn_incomplete(report)

    if args.write_extra_vars:
        print(write_extra_vars_file(report, report_path))
        return 0

    tags = failed_role_tags(report, Path(args.playbook))
    failures = report.get("failures", [])

    if not failures:
        if not args.tags_only:
            print(
                f"Nothing to rerun: the last run ({report_path}) recorded no failures.",
                file=sys.stderr,
            )
        print("")
        return 0

    if args.tags_only:
        print(",".join(tags))
        return 0

    print(f"Failure report: {report_path}")
    print(f"Failures recorded: {len(failures)}")
    for failure in failures:
        if isinstance(failure, dict):
            where = failure.get("role", "?")
            if failure.get("package"):
                where += f" (package {failure['package']})"
            print(f"  - {where}: {failure.get('error', '?')}")
    print()
    extra = write_extra_vars_file(report, report_path)
    if tags:
        print("Rerun just the affected roles with:")
        line = f'  make configure TAGS="{",".join(tags)}"'
        if extra:
            line += f' ANSIBLE_EXTRA="{extra}"'
        print(line)
        print("or simply: make rerun-failed")
    else:
        print("No rerunnable roles could be derived from the report.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
