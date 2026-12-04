# AGENTS.md

Guidance for AI coding agents working in this repository (any agent: Claude Code, Copilot, Cursor, Codex, …).

Ansible playbook that fully configures a Linux workstation — Arch Linux (primary), Debian (secondary), Fedora (tertiary): base system, GPU drivers, desktop environments (i3, Hyprland, GNOME, AwesomeWM, KDE), dev tools, applications. Runs against the machine it executes on (`ansible-playbook -i inventory/localhost.yml play.yml`) or, from one checkout, against a central gitignored inventory (`make push`; layout in the tables below). Windows machines are configured separately by the `windows/` subtree (WinGet Configuration, not Ansible); see **Windows subtree** below.

## Hard rules

1. **Never edit `play.yml` by hand.** It is generated from `profiles/` (header says so). Edit the profile, then `make generate-playbook`, and commit `play.yml` together with the profile change. CI fails on drift (`make check-sync`).
2. **`profiles/` is the single source of truth** for which roles run and under what conditions. Conditions are expressed as profile annotations, not hand-written `when:` clauses.
3. **Every role has a tag** matching the role name. `make configure TAGS=…` validates tags against `play.yml` before running and exits on unknown tags.
4. **In `play.yml` `when:` clauses, use only the pre-resolved facts** set by `pre_tasks`: `_is_arch`, `_has_display`, `_is_i3`, `_is_hyprland`, `_is_gnome`, `_is_awesomewm`, `_is_kde`, and the overlay flags `_overlay_*`. Never use raw `ansible_os_family`/`ansible_distribution` there — OS gating belongs in profile annotations (`os: archlinux` / `os: debian`).
5. **Every variable a role reads must have an entry in that role's `defaults/main.yml`.** Optional variables default to `null` (feature disabled), never omitted. Machine-specific variables must also appear as commented-out examples in **both** `group_vars/templates/desktop.yml` and `group_vars/templates/server.yml`.
6. **Never run the playbook as root.** Sudo is per-task `become: true`; the Makefile passes `--ask-become-pass`.
7. **Idempotency is required.** `command`/`shell` tasks need `creates:` or `changed_when:` guards. Running the playbook twice must be safe.
8. **No plaintext secrets.** Use environment variables or ansible-vault.
9. `ansible.cfg` sets `inject_facts_as_vars: false` — facts are only reachable as `ansible_facts['…']`; `ansible_user_dir` and friends are undefined. Target paths use `ansible_facts['user_dir']` (the play gathers facts). Controller paths use `lookup('env', 'HOME')`: lookups always execute on the controller, so an env lookup in target-executed code names the controller's home under `make push`.

## Commands

| Command                                 | Purpose                                                            |
| --------------------------------------- | ------------------------------------------------------------------ |
| `make setup`                            | One-shot fresh system: pipx + PATH + ansible + script deps          |
| `make bootstrap`                        | Install ansible via pipx (requires pipx), then inject script deps  |
| `make install`                          | `ansible-galaxy install` roles + collections from requirements.yml |
| `make configure`                        | Run the playbook (prompts for sudo password)                       |
| `make configure TAGS="rust,python"`     | Run only tagged roles (tags validated first)                       |
| `make push [LIMIT=host\|group] [TAGS=...]` | Configure the fleet through `inventory/hosts.yml` (localhost included) |
| `make run PLAYBOOK=<file> [LIMIT=...]`  | Run a standalone playbook against the fleet (teardowns, facts.yml) |
| `make rerun-failed`                     | Rerun the roles that failed in the last run, on the hosts where they failed (reads the controller's last-run record) |
| `make apply WHAT=nmtrust`             | Quick-apply named shortcuts (or raw tags) — no tag memorizing; bare `make apply` lists them |
| `make profile-i3`                       | Run one profile; see `make list-profiles`                          |
| `make test`                             | lint + syntax-check + validate-profiles + check-sync + pytest      |
| `make check-sync`                       | CI gate: `play.yml` vs `profiles/` drift                           |
| `make generate-playbook`                | Regenerate `play.yml` from profiles                                |
| `make validate-deps`                    | Role dependency graph check (cycles, missing roles)                |
| `make gpu-info`                         | Show detected GPUs via `lspci` (requires pciutils)                 |
| `make list-tags` / `make list-profiles` | Discovery                                                          |
| `VERBOSE=1 make configure`              | Non-silent output for troubleshooting                              |

Dispatcher CLI (`scripts/profile_dispatcher.py`, pure Python — needs pyyaml + jinja2, no Ansible). **Prefer the make targets**: they resolve the pipx-managed ansible-venv interpreter and provision deps (`make pip-deps`): `pipx inject` into the venv when it exists, otherwise distro packages (pacman `python-yaml python-jinja python-pytest` / apt `python3-yaml python3-jinja2 python3-pytest` / dnf `python3-pyyaml python3-jinja2 python3-pytest`) into system python3, which is then the scripts interpreter — machines running system-wide ansible work too. `make bootstrap`/`make setup` run `pip-deps` at the end, so fresh machines never hit the gap. A bare `python` is often not on PATH, and system `python3` lacks jinja2. CI pip-installs the deps, so direct invocation works there.

```bash
make validate-profiles                # validate all profiles + overlays (includes sync check)
make check-sync                       # drift check (CI gate)
make pytest                           # test suite
# Direct CLI (interpreter must have pyyaml+jinja2 — e.g. the pipx ansible venv):
python3 scripts/profile_dispatcher.py resolve-role-manifest --profile i3  # inspect resolved manifest
python3 scripts/profile_dispatcher.py list-profiles --format pretty
```

Tests: `make pytest` — pure Python, no Ansible; split by domain under `tests/`:
`test_generator.py` (PlaybookGenerator boundary: generate/sync*check/resolve/explain),
`test_cli.py` (subcommands via `main()`), `test_profiles.py` (profile/overlay loading, resolution),
`test_conditions.py` (condition translation + evaluators),
`test_golden.py` + `test_manifest_resolver.py` (PRD-176 golden wire matrix, 60 Arch/Debian cases + the 5 issue-#234 Fedora matrices — kde/gnome/headless defaults, kde+laptop, kde+gaming — resolver contract).
Tests import only the public API (`profile_dispatcher.__all__`) — never `*`-prefixed symbols.

## Architecture

```
Build time:   profiles/*.yml ──PlaybookGenerator──> play.yml   (make generate-playbook)

Run time:     play.yml (hosts: all: one run per inventory host) pre_tasks (tag: always)
                ├─ include tasks/resilience/init.yml (empty failure collector, drop stale report)
                └─ scripts/profile_dispatcher.py resolve-role-manifest
                     (task delegated to localhost: profiles/ and scripts/ exist
                      only on the controller; vars and facts resolve per host)
                     └─ set_fact: _is_arch, _is_fedora (emitted when any wired role constrains on fedora), _has_display, _is_<de>, _overlay_<role>
                          └─ each role (tasks: block/rescue wrapper around import_role):
                               block:  import_role <role> (static; tags + when from profile,
                                       inner task tags stay selectable, handlers register)
                               rescue: include tasks/resilience/record-role-failure.yml
                          └─ post_tasks: include tasks/resilience/failure-report.yml
                               (summary + ~/.cache/my-configuration/failures.json, or failures.<host>.json in multi-host runs, + non-zero exit)

A failing role is rescued, recorded, and skipped — the run continues; the
end-of-run report lists every failure. Every run mirrors each host's report
and its inventory and host list into `last-run/` on the controller, and
`make rerun-failed` re-runs the failed roles on the hosts where they failed.
`roles/resilient_packages` routes packages between pacman and the AUR (used
by `base_packages` and `aur.packages`).
```

- **Profiles** (`profiles/*.yml`): 6 profiles — headless, i3, hyprland, gnome, awesomewm, kde — all `extends: _base.yml`. Role annotations: `tags`, `os` (legacy scalar, or the Fedora-aware list form; values `archlinux`/`debian`/`fedora`; list form translates over pre-resolved facts — `[archlinux]` → `_is_arch`, `[debian]` → `not _is_arch and not _is_fedora`, `[fedora]` → `_is_fedora`, `[archlinux, debian]` → `not _is_fedora`, `[archlinux, debian, fedora]` → universal), `requires_display`, `config_check` (Jinja expression over host vars), `requires_config` (key/value match, e.g. `display_manager: lightdm`). Roles exclusive to one DE profile automatically get `_is_<de>` conditions; once a role carries any annotation condition, the auto DE gate is skipped in the merged `play.yml` (the merge fallback fires only for annotation-free roles), so annotated roles must carry the guards they need (e.g. `x` is `os: [archlinux, debian], requires_display: true`).
- **Fedora-specific wiring**: `framework12` (Framework Laptop 12 hardware guard, wired in `profiles/kde.yml` as `os: fedora` + `config_check: framework12_enabled | default(false) | bool`; end_hosts cleanly off-hardware or off-Fedora) and the `gaming` overlay (below). The `_is_fedora` pre_task fact is emitted into `play.yml` only when some wired profile/overlay role carries a `fedora` `os:` value — keep at least one such annotation or the generated conditions reference an undefined fact.
- **Overlays** (`profiles/overlays/*.yml`): optional role groups gated by host vars via `applies_when`:
  - `laptop.yml` — `laptop | default(false)` → roles: laptop, backlight
  - `bluetooth.yml` — `bluetooth is defined and not bluetooth.disable` → role: bluetooth (Arch only)
  - `user_environment.yml` — `user_environment | default(true)` → roles: shell, dotfiles, gnupg, ai (each further gated: `dotfiles_config is defined`, `ai_enabled | default(false)`)
  - `gaming.yml` — `gaming | default(false)` → role: gaming (Steam/Heroic/MangoHud/GameMode; the role self-gates to Fedora `os_family RedHat` and is a no-op on Arch/Debian)
    In `play.yml`, overlay roles are gated by the overlay-level fact: `when: _overlay_laptop` / `_overlay_bluetooth` / `_overlay_user_environment`. The manifest also computes per-role facts (`_overlay_shell`, `_overlay_ai`, …) which `pre_tasks` exposes.
- **`scripts/profile_dispatcher.py`** (~3.5k lines): profile resolver, `PlaybookGenerator` engine, condition translation (`ConditionTranslator` protocol), and CLI. No Ansible import. Tests in `tests/`. The `resolve-role-manifest --os-family` boundary aliases ansible's `RedHat` to `Fedora` (exact-match, case-sensitive): `play.yml`'s pre-task passes `ansible_facts['os_family']` verbatim, which is `RedHat` on Fedora hosts.
- **CI** (`.github/workflows/ci.yml`): `validate` job = Python 3.13 `pytest tests/` + profile `validate` + `sync-playbook --check` on push/PR to main; `lint` job = yamllint + ansible-lint; `windows-validate` job (windows-latest) = `winget configure validate` schema check of `windows/config.dsc.yaml`. No playbook run in CI.
- **Bump bot** (`.github/workflows/bump-versions.yml`): two cadences, one workflow — weekly Mondays, shell/tmux plugin pins in `roles/shell/defaults/main.yml` (`scripts/bump_plugin_versions.py`); monthly on the 1st, `base.yml` binary-download versions (`scripts/bump_base_versions.py`, manifest doubles as the exclusion list) **and** asdf plugin pins in `asdf_plugins` (`scripts/bump_asdf_versions.py`; gcloud unmanaged — no queryable upstream). Both open one combined pin-only PR — versions move only through review; the playbook never floats. `~/.tool-versions` is rendered from `asdf_plugins` by the dotfiles role; `base.yml` is the single asdf pin source — never hand-edit the chezmoi copy (removed from the dotfiles repo). Plugin clones are always version-pinned — never floating `HEAD`.
- **Package liveness** (`.github/workflows/package-liveness.yml`): monthly `scripts/package_liveness.py` run that checks every package name the playbook installs on Arch against the live repos and AUR. It derives "runs on Arch" from the `when` chain at each task and at the import site of each task file, so a change that adds OS-gated package tasks or moves a name between `base_packages` and `aur.packages` runs `python3 scripts/package_liveness.py --selftest` (no network) and then the full check.
- **`facts.yml`**: debug playbook that collects each host's `ansible_facts` on the controller: `/tmp/ansible_facts.json` for a single-host run, `/tmp/ansible_facts.<host>.json` otherwise. Nothing is written on the targets.
- **External roles**: git-based from `floatingman/*` (binaries, packages, asdf) + `kewlfft.aur` collection. Run `make install` after changing `requirements.yml`.

## Key host variables

| Variable                     | Meaning                                                               |
| ---------------------------- | --------------------------------------------------------------------- |
| `profile`                    | Profile to run (unset ⇒ manual mode driven by the vars below)         |
| `display_manager`            | `lightdm` \| `gdm` \| `sddm` \| `""`                                  |
| `desktop_environment`        | `i3` \| `hyprland` \| `gnome` \| `awesomewm` \| `kde` \| `""`         |
| `disable_i3` … `disable_kde` | Per-desktop opt-out flags (one per DE)                                |
| `laptop`, `bluetooth`        | Overlay toggles                                                       |
| `user_environment`           | Per-user personalization overlay; default `true`, set `false` to skip |
| `ai_enabled`                 | AI tooling (pi, forge, …), gated inside user_environment              |
| `dotfiles_config`            | Defined ⇒ dotfiles role runs                                          |
| `inventory/group_vars/<group>.yml` | Shared per-group variables for fleet runs (gitignored; `*.example.yml` templates tracked) |
| `inventory/host_vars/<host>.yml` | Per-host variables for fleet runs (gitignored; `*.example.yml` templates tracked) |

### group_vars layout

| File                                        | Status         | Content                                                           |
| ------------------------------------------- | -------------- | ----------------------------------------------------------------- |
| `group_vars/all/base.yml`                   | tracked        | Shared defaults for all machines                                  |
| `group_vars/all/local.yml`                  | **gitignored** | Machine-specific overrides (laptop, hostname, display_manager, …) |
| `group_vars/templates/{desktop,server}.yml` | tracked        | Starting-point templates for a new machine                        |
| `inventory/hosts.yml`                       | **gitignored** | Real fleet inventory (copy of `hosts.example.yml`)                |
| `inventory/group_vars/*.yml`                | **gitignored** | Shared per-group variables for fleet runs (e.g. `desktops`, `servers`) |
| `inventory/host_vars/*.yml`                 | **gitignored** | Per-host variables for fleet runs                                 |
| `inventory/**/*.example.yml`                | tracked        | Templates for the inventory files above                           |

## Conventions

- Role layout follows Ansible Galaxy structure: `tasks/`, `defaults/`, `vars/`, `handlers/`, `meta/`. YAML: 2-space indent, no tabs, `---` document start; enforced by `.yamllint` / `.ansible-lint`.
- Dev tools install **system-wide** (table below) and are exposed to all users via `/etc/profile.d/`. Per-user personalization (shell, dotfiles, gnupg, ai) is separate: the `user_environment` overlay, skippable via tag or `user_environment: false`.
- Package strategy: Homebrew = cross-distro dev/CLI tools (`homebrew_packages`); pacman/apt via `ansible-role-packages`; AUR via `kewlfft.aur` (Arch only); direct binaries via `ansible-role-binaries` (Debian). See HOMEBREW_MIGRATION.md.
- GPU drivers: auto-detected via `lspci` (`gpu_drivers_detection_mode: auto`; override with `gpu_drivers_type`; `gpu_drivers_nvidia_proprietary`, `gpu_drivers_hybrid_install_all` for hybrid). Arch only. Test with tags `gpu_detect` / `gpu_drivers`.
- Handlers live in `handlers/main.yml`, notified by name — not inline restarts.
- Prefer `template` over `copy` whenever variables are interpolated.

### System-wide tool paths

| Tool                            | Location                     | PATH via                      |
| ------------------------------- | ---------------------------- | ----------------------------- |
| asdf (languages, kubectl)       | `/opt/asdf`                  | `/etc/profile.d/asdf.sh`      |
| Linuxbrew (bat, fd, ripgrep, …) | `/home/linuxbrew/.linuxbrew` | `/etc/profile.d/linuxbrew.sh` |
| Rust/Cargo                      | `/opt/rust`                  | `/etc/profile.d/rust.sh`      |
| Go                              | `/usr/local/go`              | default PATH                  |
| Direct binaries                 | `/usr/local/bin`             | default PATH                  |

Grant a new user access: `sudo usermod -aG devtools,linuxbrew <username>`.

## Workflows

### Add a role

1. Create `roles/<name>/` (or add to `requirements.yml` + `make install` for a remote role).
2. Add the role to `profiles/_base.yml` (or the DE profile, or an overlay) with tag + annotations.
3. `make generate-playbook` — verify with `make check-sync`.
4. Satisfy rule 5 for every role variable.
5. Verify: `make pytest && make check-sync`; smoke-test on a VM with `make configure TAGS="<role>"`.

### Add / change a variable

Default in the role's `defaults/main.yml`; machine value in `group_vars/all/local.yml`; commented example in both `group_vars/templates/` files.

### Remove a retired role's machine artifacts

`bedrock-removal.yml` at the repo root is a standalone one-off teardown playbook for the removed `bedrock` role (not generated, not in `profiles/`, exempt from `check-sync`). Run it once per machine that ever had the role — per machine with the header's `ansible-playbook -i inventory/localhost.yml` command, or fleet-wide from the controller with `make run PLAYBOOK=bedrock-removal.yml [LIMIT=<host|group>]` — then delete the file; usage is in its header and `README.md` ("Removing the retired bedrock setup"). Future role removals can follow the same pattern instead of a teardown role. `clouddrive-removal.yml` does the same for the removed `clouddrive` role (README: "Removing the retired Synology Drive setup").

## Windows subtree

`windows/` configures Windows machines with **WinGet Configuration** (`winget configure`, documented schema 0.2), not Ansible. Deliberately engine-separate from everything above:

- `windows/config.dsc.yaml` is the desired state (packages from `winget`/`msstore` sources). Hand-edited: NOT generated from `profiles/`, NOT covered by `make check-sync` / `generate-playbook`.
- `windows/bootstrap.ps1` applies it (`-Test` = drift check, no changes). DSC resources are desired-state, so re-runs are no-ops.
- `windows/from-export.ps1` turns a `winget export` dump into manifest blocks; `-Diff` reports installed-vs-declared in both directions.
- CI validates the schema only (`windows-validate` job); nothing applies on runners.
- ansible-lint never sees this tree (it lints `play.yml` only); yamllint does sweep it, so keep repo YAML style (2-space indent, `---` start).
- UniGet stays the ad-hoc lane; anything meant to be reproducible must land in `config.dsc.yaml`. Account-bound/paid Store apps cannot install headless: they stay manual and get documented in `windows/README.md`.

## Docs

`README.md` (usage/overview — update for user-facing changes), `INSTALL.md`, `INSTALL_DUAL_BOOT.md`, `HOMEBREW_MIGRATION.md`, per-role `roles/*/README.md`, `windows/README.md` (Windows usage).

## Mistakes

Follow guidelines listed in @MISTAKES.md

## Memory Routing (cognee)

- remember → dataset_name: "repo:<this-repo>" (repo knowledge) or "global" (cross-cutting lessons)
- recall → datasets: "repo:<this-repo>,global"
- remember takes `data`, not `content`; datasets is a comma-separated string
