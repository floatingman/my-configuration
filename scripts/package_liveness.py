#!/usr/bin/env python3
"""Package liveness checker for the playbook.

Verifies every package name the playbook can install on Arch against the
live official repos (archlinux.org JSON API) and the AUR (RPC v5), the same
failure classes this project hit repeatedly on fresh machines:

  * dead source URLs behind healthy packages (hey-bin, clion)
  * packages removed entirely (windsurf-next, kubecm*)
  * repo <-> AUR migrations (chezmoi/kind -> extra, xautolock -> AUR)
  * renamed packages (xorg-server-xwayland, gnu-netcat, p7zip)

Rules:
  * only code that can run on Arch is read: a task whose `when` excludes
    Arch (asserts another OS with `==` or `in`, or leaves Archlinux out
    with `!=` or `not in`) is skipped, and so is a task file whose every
    import site is skipped the same way
  * a name behind pacman/package that only exists in the AUR  -> MOVED
  * a name behind kewlfft.aur that only exists in the repos   -> MOVED
  * a name one task file installs through pacman AND the AUR (whichever
    source has it at run time) only has to exist somewhere, unless a
    task file or base.yml names one source for it
  * a name that exists nowhere                                -> DEAD
  * package GROUPS (e.g. gnome-extra) are allowlisted

Exit code 1 if anything is dead or misplaced. Intended for a scheduled CI
job (monthly) and manual runs: python3 scripts/package_liveness.py
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent

# Groups / meta-things the pacman API does not list as packages.
ALLOWED_GROUPS = {"gnome-extra"}

REPO_MODULES = ("ansible.builtin.package", "community.general.pacman")
AUR_MODULES = ("kewlfft.aur.aur",)

IMPORT_KEYS = ("import_tasks", "include_tasks",
               "ansible.builtin.import_tasks", "ansible.builtin.include_tasks")
BLOCK_KEYS = ("block", "rescue", "always")

# OS comparisons inside a `when`: another OS asserted with `==` or `in`,
# or Archlinux excluded with `!=` or `not in`, keep the guarded code
# off Arch.
_OS_COMPARISON = re.compile(r'(==|!=)\s*"(Archlinux|Debian|RedHat|Fedora)"')
_OS_MEMBERSHIP = re.compile(r'\b(in|not in)\s*\[([^\]]*)\]')
_OTHER_SYSTEMS = {"Debian", "RedHat", "Fedora"}


def flatten(name) -> list[str]:
    if isinstance(name, list):
        out = []
        for n in name:
            out.extend(flatten(n))
        return out
    if isinstance(name, str):
        return [name.strip()]
    return []


def _split(expr: str, sep: str) -> list[str]:
    """Split a `when` expression on `sep` (`" or "`, `" and "`) at the top
    level only: outside parentheses, brackets and quoted strings."""
    parts, start, depth, quoted = [], 0, 0, False
    for i, char in enumerate(expr):
        if char == '"':
            quoted = not quoted
        elif not quoted:
            if char in "([{":
                depth += 1
            elif char in ")]}":
                depth -= 1
            elif depth == 0 and expr.startswith(sep, i):
                parts.append(expr[start:i])
                start = i + len(sep)
    parts.append(expr[start:])
    return parts


def _conjunct_fails(conjunct: str) -> bool:
    """True when one comparison with no `and`, `or` or parentheses
    certainly fails on Arch: it asserts another system with `==` or `in`,
    or leaves Archlinux out with `!=` or `not in`. A negation we do not
    read (`not x`, `is not`) may hold on Arch, and so may a membership
    list with a member we cannot read."""
    if re.search(r"\bnot\b", re.sub(r"\bnot in\b", "in", conjunct)):
        return False
    for op, system in _OS_COMPARISON.findall(conjunct):
        if (op == "==" and system != "Archlinux") or (op == "!=" and system == "Archlinux"):
            return True
    for op, members in _OS_MEMBERSHIP.findall(conjunct):
        names = re.findall(r'"([^"]*)"', members)
        if re.sub(r'"[^"]*"|[\s,]', "", members):
            continue
        if (op == "in" and "Archlinux" not in names and _OTHER_SYSTEMS & set(names)) \
                or (op == "not in" and "Archlinux" in names):
            return True
    return False


def _fails_on_arch(expr: str) -> bool:
    """True when a `when` expression certainly fails on Arch: every `or`
    branch has an `and` conjunct that does (_conjunct_fails)."""
    for branch in _split(expr, " or "):
        for conjunct in _split(branch, " and "):
            conjunct = conjunct.strip()
            if conjunct.startswith("(") and conjunct.endswith(")"):
                failing = _fails_on_arch(conjunct[1:-1])
            else:
                failing = _conjunct_fails(conjunct)
            if failing:
                break
        else:
            return False
    return True


def runs_on_arch(conditions) -> bool:
    """False only when the AND-ed `when` conditions certainly keep the
    guarded code off Arch (a list form ANDs its items)."""
    if not isinstance(conditions, (list, tuple)):
        conditions = [conditions]
    flat = []
    for cond in conditions:
        flat.extend(cond if isinstance(cond, (list, tuple)) else [cond])
    return not any(_fails_on_arch(str(cond).replace("'", '"')) for cond in flat)


def iter_tasks(node, conditions=()):
    """Yield (task, `when` chain) for every task in `node`, outermost
    condition first, descending into block/rescue/always."""
    if isinstance(node, list):
        for item in node:
            yield from iter_tasks(item, conditions)
    elif isinstance(node, dict):
        chain = conditions + ((node["when"],) if "when" in node else ())
        if any(key in node for key in (*REPO_MODULES, *AUR_MODULES, *IMPORT_KEYS)):
            yield node, chain
        for key in BLOCK_KEYS:
            if key in node:
                yield from iter_tasks(node[key], chain)


def load_task_files(root: Path) -> dict[Path, list]:
    """Every role task file, parsed."""
    docs = {}
    for path in sorted((root / "roles").glob("*/tasks/**/*.yml")):
        try:
            docs[path] = yaml.safe_load(path.read_text()) or []
        except yaml.YAMLError:
            print(f"warn: unparseable {path}", file=sys.stderr)
            docs[path] = []
    return docs


def files_off_arch(docs: dict[Path, list]) -> set[Path]:
    """Task files no Arch host can reach: every import site sits under a
    `when` that excludes Arch, or inside such a file itself. A file with
    no import site (a role entry, or one pulled in dynamically) is never
    excluded, so an unresolved import fails loud instead of hiding names."""
    sites: dict[Path, list[tuple[Path, tuple]]] = {}
    for path, tasks in docs.items():
        for task, chain in iter_tasks(tasks):
            for key in IMPORT_KEYS:
                target = task.get(key)
                if not isinstance(target, str):
                    continue
                role_tasks = next(p for p in path.parents if p.name == "tasks")
                candidates = {path.parent / target, role_tasks / target} & docs.keys()
                if len(candidates) == 1:
                    sites.setdefault(candidates.pop(), []).append((path, chain))
    off: set[Path] = set()
    while True:
        more = {path for path, where in sites.items()
                if path not in off
                and all(site in off or not runs_on_arch(chain) for site, chain in where)}
        if not more:
            return off
        off |= more


def extract(root: Path) -> tuple[set[str], set[str], set[str]]:
    """Return (repo_names, aur_names, routed_names) referenced on Arch."""
    docs = load_task_files(root)
    off = files_off_arch(docs)
    repo_names: set[str] = set()
    aur_names: set[str] = set()
    routed_names: set[str] = set()

    for path, tasks in docs.items():
        if path in off:
            continue
        file_repo: set[str] = set()
        file_aur: set[str] = set()
        for task, chain in iter_tasks(tasks):
            if not runs_on_arch(chain):
                continue
            for mod in (*REPO_MODULES, *AUR_MODULES):
                args = task.get(mod)
                if not isinstance(args, dict) or args.get("state") == "absent":
                    continue  # removals reference dead names on purpose
                (file_repo if mod in REPO_MODULES else file_aur).update(flatten(args.get("name")))
        # Same name behind pacman and the AUR in one file: the role picks
        # the source at run time, so that file only needs the name to exist
        # somewhere. A task file that names one source keeps its own
        # requirement, whichever file the name is routed in.
        repo_names |= file_repo - file_aur
        aur_names |= file_aur - file_repo
        routed_names |= file_repo & file_aur

    base = yaml.safe_load((root / "group_vars/all/base.yml").read_text())
    repo_names |= set(base.get("base_packages", []))
    repo_names |= set(base.get("base_fonts", []))
    aur_names |= set(base.get("aur", {}).get("packages", []))
    aur_names |= set(base.get("aur_fonts", []))
    routed_names -= repo_names | aur_names

    def usable(n: str) -> bool:
        return bool(n) and "{{" not in n and "*" not in n and " " not in n

    return ({n for n in repo_names if usable(n)} - ALLOWED_GROUPS,
            {n for n in aur_names if usable(n)} - ALLOWED_GROUPS,
            {n for n in routed_names if usable(n)} - ALLOWED_GROUPS)


def fetch_json(url: str, tries: int = 4) -> object:
    import time

    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "my-configuration-liveness/1.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except OSError:
            if attempt == tries - 1:
                raise
            time.sleep(5 * (attempt + 1))
    raise AssertionError("unreachable")


ARCH_MIRROR = "https://geo.mirror.pkgbuild.com"


def fetch_raw(url: str) -> bytes:
    import time

    for attempt in range(5):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "my-configuration-liveness/1.0"})
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.read()
        except OSError:
            if attempt == 4:
                raise
            time.sleep(5 * (attempt + 1))
    raise AssertionError("unreachable")


def load_arch_repo_names() -> set[str]:
    """All package names in core/extra/multilib straight from the repo
    databases — three downloads instead of hundreds of API calls, immune
    to rate limiting. Repo .db files are zstd-compressed tars; tarfile
    handles that from Python 3.14 (pin CI to >=3.14)."""
    import io
    import tarfile

    names: set[str] = set()
    for repo in ("core", "extra", "multilib"):
        data = fetch_raw(f"{ARCH_MIRROR}/{repo}/os/x86_64/{repo}.db")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
            for member in tar:
                if member.name.endswith("/desc"):
                    text = tar.extractfile(member).read().decode()
                    for block in text.split("\n\n"):
                        if block.startswith("%NAME%"):
                            names.add(block.splitlines()[1].strip())
                            break
    return names


def aur_has(name: str) -> bool:
    url = "https://aur.archlinux.org/rpc/v5/info?" + urllib.parse.urlencode({"arg[]": name})
    return bool(fetch_json(url).get("results"))


def check(root: Path) -> int:
    from concurrent.futures import ThreadPoolExecutor

    repo_names, aur_names, routed_names = extract(root)
    print(f"checking {len(repo_names)} repo-side + {len(aur_names)} AUR-side"
          f" + {len(routed_names)} routed names")
    print("loading core/extra/multilib databases...")
    arch_repos = load_arch_repo_names()
    print(f"  {len(arch_repos)} package names in official repos")

    def probe(name: str) -> tuple[str, bool, bool]:
        return name, name in arch_repos, aur_has(name)

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = {n: (r, a) for n, r, a
                        in pool.map(probe, sorted(repo_names | aur_names | routed_names))}
    except OSError as exc:
        print(f"error querying package APIs: {exc}", file=sys.stderr)
        return 2

    problems = []
    for name in sorted(repo_names):
        in_repo, in_aur = statuses[name]
        if not in_repo and not in_aur:
            problems.append(f"DEAD  {name}: in no repo and not in AUR")
        elif not in_repo:
            problems.append(f"MOVED {name}: official-repo task, but package only exists in the AUR")

    for name in sorted(aur_names):
        in_repo, in_aur = statuses[name]
        if not in_repo and not in_aur:
            problems.append(f"DEAD  {name}: AUR task, package exists nowhere")
        elif not in_aur:
            problems.append(f"MOVED {name}: AUR task, but package now lives in official repos")

    for name in sorted(routed_names):
        in_repo, in_aur = statuses[name]
        if not in_repo and not in_aur:
            problems.append(f"DEAD  {name}: installed from whichever of repo or AUR has it, package exists nowhere")

    if problems:
        print("\n".join(problems))
        print(f"\n{len(problems)} problem(s) found")
        return 1
    print("all package names alive and correctly sourced")
    return 0


def selftest() -> int:
    import tempfile

    files = {
        "roles/ok/tasks/main.yml": """\
- name: arch task
  ansible.builtin.package:
    name: [realpkg, '{{ templated }}']
- name: debian task
  ansible.builtin.package:
    name: debian-only-name
  when: ansible_facts['os_family'] != "Archlinux"
- name: fedora task, list-form when
  ansible.builtin.package:
    name: fedora-only-name
  when:
    - ansible_facts['os_family'] == 'RedHat'
    - ok_feature | default(false) | bool
- name: either-OS task stays checked
  ansible.builtin.package:
    name: either-os-name
  when: ansible_facts['os_family'] == "Archlinux" or ansible_facts['os_family'] == "RedHat"
- name: task offered to Fedora or Debian only is skipped
  ansible.builtin.package:
    name: fedora-or-debian-name
  when: ansible_facts['os_family'] == "RedHat" or ansible_facts['os_family'] == "Debian"
- name: task required on Fedora and optional elsewhere is skipped
  ansible.builtin.package:
    name: fedora-and-option-name
  when: ansible_facts['os_family'] == "RedHat" and (extra | default(false) or more)
- name: Fedora as an alternative inside a required group stays checked
  ansible.builtin.package:
    name: either-group-name
  when: (ansible_facts['os_family'] == "RedHat" or extra | default(false)) and enabled | default(false)
- name: list-form when whose Fedora side is an alternative stays checked
  ansible.builtin.package:
    name: list-or-name
  when:
    - ansible_facts['os_family'] == "RedHat" or extra | default(false)
- name: negated non-Arch gate stays checked
  ansible.builtin.package:
    name: negated-gate-name
  when: not (ansible_facts['os_family'] == "RedHat" or ansible_facts['os_family'] == "Debian")
- name: task offered to a list of other systems is skipped
  ansible.builtin.package:
    name: fedora-list-name
  when: ansible_facts['os_family'] in ["RedHat", "Debian"]
- name: task denied to a list that holds Arch is skipped
  ansible.builtin.package:
    name: not-in-arch-name
  when: ansible_facts['os_family'] not in ["Archlinux", "Debian"]
- name: task denied to a list without Arch stays checked
  ansible.builtin.package:
    name: not-in-others-name
  when: ansible_facts['os_family'] not in ["RedHat", "Debian"]
- name: task gated on a list with an unreadable member stays checked
  ansible.builtin.package:
    name: unreadable-list-name
  when: ansible_facts['os_family'] in ["RedHat", other_systems]
- name: arch-guarded task stays checked
  ansible.builtin.package:
    name: arch-guarded-name
  when: ansible_facts['os_family'] == "Archlinux"
- name: fedora block
  when: ansible_facts['distribution'] == "Fedora"
  block:
    - name: fedora task in a block
      ansible.builtin.package:
        name: fedora-block-name
- name: unguarded block
  block:
    - name: arch task in a block
      ansible.builtin.package:
        name: arch-block-name
- name: install routed-pkg from the repos when a repo has it
  community.general.pacman:
    name: routed-pkg
  when: "'routed-pkg' in repo_names"
- name: install routed-pkg from the AUR otherwise
  kewlfft.aur.aur:
    name: routed-pkg
  when: "'routed-pkg' not in repo_names"
- name: install shared-pkg from the repos when a repo has it
  community.general.pacman:
    name: shared-pkg
  when: "'shared-pkg' in repo_names"
- name: install shared-pkg from the AUR otherwise
  kewlfft.aur.aur:
    name: shared-pkg
  when: "'shared-pkg' not in repo_names"
- name: install fallback-pkg from the repos when a repo has it
  community.general.pacman:
    name: fallback-pkg
  when: "'fallback-pkg' in repo_names"
- name: install fallback-pkg from the AUR otherwise
  kewlfft.aur.aur:
    name: fallback-pkg
  when: "'fallback-pkg' not in repo_names"
- name: aur task
  kewlfft.aur.aur:
    name: aur-only-pkg
- name: removal task
  ansible.builtin.package:
    name: removed-dead-name
    state: absent
- name: Pull in Fedora-only tasks
  ansible.builtin.import_tasks: fedora-only.yml
  when: ansible_facts['os_family'] == "RedHat"
- name: Pull in tasks shared by Arch and Debian
  ansible.builtin.import_tasks: shared.yml
  when: ansible_facts['os_family'] in ["Archlinux", "Debian"]
- name: Pull in unconditional tasks
  ansible.builtin.import_tasks: always.yml
- name: Pull in Debian-only tasks
  ansible.builtin.import_tasks: apt-names.yml
  when: ansible_facts['os_family'] == "Debian"
""",
        "roles/ok/tasks/fedora-only.yml": """\
- name: fedora file task
  ansible.builtin.package:
    name: fedora-file-name
- name: Pull in nested tasks
  ansible.builtin.import_tasks: nested.yml
""",
        "roles/ok/tasks/nested.yml": """\
- name: nested under a Fedora-only file
  ansible.builtin.package:
    name: fedora-nested-name
""",
        "roles/ok/tasks/shared.yml": """\
- name: shared file task
  ansible.builtin.package:
    name: shared-file-name
""",
        "roles/ok/tasks/always.yml": """\
- name: unconditional file task
  ansible.builtin.package:
    name: unconditional-file-name
- name: install shared-pkg from the repos only
  ansible.builtin.package:
    name: shared-pkg
- name: install fallback-pkg from the AUR only
  kewlfft.aur.aur:
    name: fallback-pkg
""",
        "roles/ok/tasks/apt-names.yml": """\
- name: apt file task
  ansible.builtin.package:
    name: apt-file-name
""",
        "group_vars/all/base.yml": """\
base_packages: [basepkg, gnome-extra]
base_fonts: []
aur:
  packages: [aurpkg]
aur_fonts: []
""",
    }
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        for rel, text in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        repo, aur, routed = extract(root)
        assert repo == {"realpkg", "either-os-name", "arch-guarded-name", "arch-block-name",
                        "either-group-name", "list-or-name", "negated-gate-name",
                        "not-in-others-name", "unreadable-list-name",
                        "shared-file-name", "unconditional-file-name", "basepkg",
                        "shared-pkg"}, repo
        assert aur == {"aur-only-pkg", "aurpkg", "fallback-pkg"}, aur
        assert routed == {"routed-pkg"}, routed
        print("selftest ok")
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--selftest", action="store_true",
                    help="run extractor selftest without network")
    args = ap.parse_args()
    return selftest() if args.selftest else check(Path(args.root))


if __name__ == "__main__":
    sys.exit(main())
