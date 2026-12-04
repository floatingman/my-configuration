#!/usr/bin/env python3
"""Rerun the roles that failed in the last playbook run, where they failed.

``--rerun`` (what ``make rerun-failed`` runs) reads the controller's record of
the last run, ``<report dir>/last-run``: ``run.json`` names its inventory and
hosts, and ``<host>.json`` mirrors each host's report (written by
tasks/resilience/). It maps each host's failed roles to their playbook tags by
parsing play.yml and replays those tags on exactly the hosts where they
failed, through the inventory and make target of that run. Without a record
(a run that never reached its pre_tasks) it falls back to this machine's own
report.

The other modes only look at this machine's report, the newest one this
machine wrote in ``~/.cache/my-configuration/`` (``failures.json``, or
``failures.<host>.json`` after a multi-host run; honors a
``resilience_report_path`` set in group_vars, see
tasks/resilience/write-report.yml), and print the tag list or the -e
arguments that restore the original run's profile context, for:

    make configure TAGS="<tags>" ANSIBLE_EXTRA="<-e ... restore args>"

Exit codes:
    0 - tags printed on stdout (possibly empty when there is nothing to do);
        with --rerun, every rerun succeeded or there was nothing to rerun
    1 - a report cannot be parsed, play.yml cannot be read, or a rerun failed
        or never reached its host

Diagnostics always go to stderr; stdout carries only the requested values.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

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
# Extra-vars files that restore a run's selection context on rerun: one of
# a fixed name next to the failure report for a single host
# (write_extra_vars_file), one per distinct set of overrides and named
# after its content when several hosts are rerun (write_restore_files).
EXTRA_VARS_STEM = "rerun-extra-vars"
EXTRA_VARS_FILENAME = f"{EXTRA_VARS_STEM}.json"
# Prefix for the securely-created fallback file in the shared temp dir
# (see _write_extra_vars).
_FALLBACK_PREFIX = f"{EXTRA_VARS_STEM}-"
# The controller's record of the last run, next to the reports: run.json
# names its inventory and hosts, <host>.json mirrors each host's report, and
# a rerun keeps the restore files of that run there.
LAST_RUN_DIRNAME = "last-run"
LAST_RUN_RECORD = "run.json"
# The inventory `make push` runs; a rerun of such a run goes through push too.
FLEET_INVENTORY = REPO_ROOT / "inventory" / "hosts.yml"
# Tells the playbook that rerun() started a run: it then refreshes only its
# own hosts' mirrors and keeps the record of the run being rerun.
RERUN_SEQUENCE_ARG = "-e resilience_rerun_sequence=true"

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


def _write_fallback_extra_vars(restore: dict, keep: Tuple[Path, ...] = ()) -> Path:
    """Write the overrides into the shared temp dir, securely.

    The fallback is only used when the report-path-derived location is not
    shell-safe (e.g. spaces in resilience_report_path). The shared temp dir
    is world-writable, so the file is created atomically with mkstemp
    (O_EXCL, unpredictable name): another local user can neither pre-create
    path nor plant a symlink for Path.write_text to follow. Older fallback
    files are dropped, except those named in `keep`.
    """
    stale = [path for path in _fallback_extra_vars_paths() if path not in keep]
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

    return _extra_vars_arg(
        _write_extra_vars(restore, report_path.parent / EXTRA_VARS_FILENAME)
    )


def _write_extra_vars(restore: dict, path: Path, keep: Tuple[Path, ...] = ()) -> Path:
    """Write the overrides to `path`, or to the shared temp dir when `path`
    would not survive the shell; return the file written."""
    if not _shell_safe(path.resolve()):
        return _write_fallback_extra_vars(restore, keep)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(restore, indent=2, sort_keys=True), encoding="utf-8")
    return path


def _extra_vars_arg(path: Path) -> str:
    """`-e @<absolute path>`, for a file whose path is a single shell word."""
    resolved = path.resolve()
    assert _shell_safe(resolved), f"extra-vars path is not shell-safe: {resolved}"
    return f"-e @{resolved}"


def write_restore_files(restores: List[dict]) -> Dict[str, str]:
    """`-e @<file>` per distinct set of overrides, keyed by the set's JSON.

    A file is named after its content, so hosts that need the same overrides
    share it and, all else equal, one nested run. The files live with the
    record of the run being rerun, which the next run drops. When that
    location is not shell-safe, each set gets a file in the temp-dir
    fallback, and the files of this call are kept.
    """
    directory = report_dir() / LAST_RUN_DIRNAME
    args: Dict[str, str] = {}
    written: Tuple[Path, ...] = ()
    for restore in restores:
        key = json.dumps(restore, sort_keys=True)
        if key in args:
            continue
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
        name = f"{EXTRA_VARS_STEM}-{digest}.json"
        written += (_write_extra_vars(restore, directory / name, keep=written),)
        args[key] = _extra_vars_arg(written[-1])
    return args


def _warn_incomplete(report: dict) -> None:
    status = report.get("status")
    if status and status != "complete":
        print(
            f"note: the report status is '{status}' (the run did not reach its"
            " end-of-run report); the failures listed are those collected"
            " before the abort and may be partial",
            file=sys.stderr,
        )


def report_dir() -> Path:
    """Directory of the reports: the configured path's, else the default.

    The playbook keeps its record of the last run in `<report dir>/last-run`
    on the controller (tasks/resilience/init.yml and write-report.yml).
    """
    from_group_vars = report_path_from_group_vars()
    if from_group_vars is not None:
        return from_group_vars.parent
    return DEFAULT_REPORT.parent


def load_last_run() -> Optional[dict]:
    """The controller's record of the last run (inventory, hosts); None if none."""
    record = _read_report_quietly(report_dir() / LAST_RUN_DIRNAME / LAST_RUN_RECORD)
    if not isinstance(record, dict) or not isinstance(record.get("hosts"), list):
        return None
    return record


def _mirror_path(inventory_name: str) -> Path:
    return report_dir() / LAST_RUN_DIRNAME / f"{inventory_name}.json"


def _read_bytes(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _is_push_run(last_run: dict) -> bool:
    """True when the run went through the fleet inventory (`make push`)."""
    inventory = str(last_run.get("inventory") or "")
    return bool(inventory) and (REPO_ROOT / inventory).resolve() == FLEET_INVENTORY.resolve()


def _fallback_step(ansible_extra: str, playbook_path: Path) -> List[dict]:
    """This machine's step when no record of the last run exists."""
    report_path = default_report_path()
    report = load_report(report_path)
    if report is None:
        return []
    _warn_incomplete(report)
    tags = failed_role_tags(report, playbook_path)
    if not tags:
        return []
    extra = " ".join(filter(None, (write_extra_vars_file(report, report_path), ansible_extra)))
    return [
        {
            "hosts": ["localhost"],
            "tags": tags,
            "args": ["configure", f"TAGS={','.join(tags)}", f"ANSIBLE_EXTRA={extra}"],
        }
    ]


def _group_steps(plans: List[tuple]) -> List[dict]:
    """One nested run per distinct make variables; hosts with the same failed
    roles share a run."""
    groups: dict = {}
    for inventory_name, tags, make_vars in plans:
        group = groups.setdefault(tuple(make_vars), {"hosts": [], "tags": tags})
        group["hosts"].append(inventory_name)
    steps = []
    for make_vars, group in groups.items():
        # `make <target> INVENTORY=... LIMIT=... TAGS=...`, as on the ansible
        # command line.
        args = list(make_vars)
        limit = f"LIMIT={','.join(group['hosts'])}"
        args.insert(2 if args[1].startswith("INVENTORY=") else 1, limit)
        steps.append({"hosts": group["hosts"], "tags": group["tags"], "args": args})
    return steps


def _report_selected_elsewhere() -> bool:
    """True when $RESILIENCE_FAILURES_PATH points outside the directory the
    playbook keeps its record in.

    The playbook does not read that variable, so its record stays with
    `resilience_report_path` (or the default location) and can describe a
    run other than the one the selected report came from: the rerun then
    follows the selected report alone.
    """
    env = os.environ.get(ENV_REPORT_VAR)
    return bool(env) and Path(env).expanduser().parent != report_dir()


def rerun_plan(
    ansible_extra: str = "", playbook_path: Optional[Path] = None
) -> Tuple[List[dict], List[str]]:
    """What rerun() has to do: the nested runs, and the hosts they cannot cover."""
    playbook_path = playbook_path or REPO_ROOT / "play.yml"
    last_run = None if _report_selected_elsewhere() else load_last_run()
    if last_run is None:
        return _fallback_step(ansible_extra, playbook_path), []

    through_push = _is_push_run(last_run)
    group_vars = load_group_vars()
    failed: List[Tuple[str, List[str], dict]] = []
    problems: List[str] = []
    for inventory_name in last_run["hosts"]:
        report = load_report(_mirror_path(inventory_name))
        if report is None:
            problems.append(
                f"{inventory_name}: the last run left no report on the controller"
                " (unreachable, or never started), so its failures are unknown"
            )
            continue
        _warn_incomplete(report)
        tags = failed_role_tags(report, playbook_path)
        if tags:
            failed.append((inventory_name, tags, profile_restore_dict(report, group_vars)))

    # Every host gets the selection context of the failed run back (-e
    # profile=..., laptop=true, ...): without it the rerun would skip roles
    # that only a command-line override had selected.
    restore_args = write_restore_files([restore for _, _, restore in failed if restore])
    plans = []
    for inventory_name, tags, restore in failed:
        extra = ansible_extra
        if restore:
            arg = restore_args[json.dumps(restore, sort_keys=True)]
            extra = " ".join(filter(None, (arg, extra)))
        make_vars = [f"TAGS={','.join(tags)}"]
        if through_push:
            make_vars.insert(0, "push")
        else:
            make_vars[:0] = ["configure", f"INVENTORY={last_run.get('inventory', '')}"]
        make_vars.append(
            "ANSIBLE_EXTRA=" + RERUN_SEQUENCE_ARG + (f" {extra}" if extra else "")
        )
        plans.append((inventory_name, tags, make_vars))
    return _group_steps(plans), problems


def run_make(args: List[str]) -> int:
    """Run a nested make target; the terminal is inherited for its prompts."""
    return subprocess.call(["make", "--no-print-directory", *args], cwd=REPO_ROOT)


def rerun(ansible_extra: str = "", playbook_path: Optional[Path] = None) -> int:
    """Rerun the failed roles on the hosts where they failed; 0 when all went well."""
    steps, problems = rerun_plan(ansible_extra, playbook_path)
    for problem in problems:
        print(f"warning: {problem}", file=sys.stderr)
    if not steps:
        if not problems:
            print("Nothing to rerun: the last run recorded no failures (or left no report).")
            return 0
        print("Nothing was rerun.", file=sys.stderr)
        return 1

    failed = False
    not_reached: List[str] = []
    for step in steps:
        hosts, tags = step["hosts"], step["tags"]
        before = {host: _read_bytes(_mirror_path(host)) for host in hosts}
        print(f"Rerunning failed roles on {', '.join(hosts)}: {','.join(tags)}")
        if run_make(step["args"]) != 0:
            # The nested run reported its own failures.
            failed = True
            continue
        # A run whose --limit matches no host, or that cannot reach its host,
        # exits 0 without touching the mirror: the exit code alone proves nothing.
        not_reached += [
            host for host in hosts if _read_bytes(_mirror_path(host)) == before[host]
        ]
    if not_reached:
        print(
            "The rerun did not reach "
            + ", ".join(not_reached)
            + " (missing from the inventory, or unreachable); their failures"
            " are still on record.",
            file=sys.stderr,
        )
    return 1 if failed or not_reached or problems else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rerun_failed.py",
        description="Rerun the roles that failed in the last playbook run where they failed, or print what to rerun.",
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
    parser.add_argument(
        "--rerun",
        action="store_true",
        help="Rerun the failed roles on the hosts where they failed (what make rerun-failed runs)",
    )
    args = parser.parse_args(argv)
    if args.rerun:
        return rerun(os.environ.get("ANSIBLE_EXTRA", "").strip(), Path(args.playbook))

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
            " this command covers this machine only (`make rerun-failed`"
            " reruns every host of that run)",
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
