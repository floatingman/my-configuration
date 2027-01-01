# MISTAKES.md

Review relevant entries before planning or editing code.
Add an entry after a confirmed mistake or user correction.
Keep entries short, specific, and project-related.
Merge repeated mistakes instead of creating duplicates.
Do not record transient tool failures or unverified guesses.

## Entry format

### [YYYY-MM-DD] [Short title]

**Mistake:** [What the agent did wrong]
**Root cause:** [Why the decision failed]
**Prevention:** [The rule to apply next time]
**Verification:** [How to confirm the mistake was avoided]

### [2026-09-06] Role-default dicts are replaced, not merged

**Mistake:** Put an optional key (`idle_timeout`) inside a role's
`defaults/main.yml` dict (`network_shares_config`) and referenced it from a
template, assuming defaults fill missing keys when `group_vars` overrides
the dict.
**Root cause:** Ansible variable precedence replaces the whole variable —
hash merging is off by default — so a `group_vars` dict with only some keys
hides the role-default siblings entirely.
**Prevention:** Keep optional scalars as separate flat prefixed variables
(`network_shares_idle_timeout`); reserve `<role>_config` dicts for keys a
host always sets together. If a dict must self-merge, do it with an explicit
`set_fact` + `combine()` before first use.
**Verification:** `make configure TAGS=<role>` renders templates without
"object of type 'dict' has no attribute" errors.

### [2026-10-19] Unguarded task touched an artifact check mode never created

**Mistake:** The vidsummarizer role ran an always-on `file` (mode) task on
the downloaded binary; in check mode the download is skipped, so on a
machine without the binary the mode task failed ("file ... is absent"),
the role was rescued, and the dry run exited 2 with a false failure
recorded in the resilience report.
**Root cause:** Tasks that operate on files produced by earlier tasks in
the same role must assume those files may not exist during check mode,
where producing tasks are skipped. `file` fails hard on an absent path,
and the role wrapper turns that into a reported failure.
**Prevention:** Guard artifact-follow-up tasks on real evidence the
artifact exists (a stat, or a `check_mode: false` probe's rc) and gate
producing tasks on their destination directory existing when a dry run
cannot create it. Then verify check mode on a machine both with and
without the artifact installed.
**Verification:** `--check --tags vidsummarizer` with the binary moved
aside and with the whole install dir missing: both exit 0, nothing
recorded in failures.json; the download still reports would-change when
its directory exists; real runs unchanged.

### [2026-10-19] get_url conditional GET keeps corrupt destination files

**Mistake:** The vidsummarizer role guarded its download with a version
probe but let `get_url` run without `force`; verification showed a
corrupted destination binary surviving the run (task reported ok).
**Root cause:** Without `checksum`/`force`, `get_url` sends a conditional
GET using the destination's mtime; a corrupt file written seconds earlier
is "newer" than the release asset, the server answers 304, and get_url
reports the file present without checking content.
**Prevention:** When a separate guard (version probe, stat check) is the
sole "already installed" authority, set `force: true` on the guarded
`get_url` so every guarded run performs a guaranteed full download. Keep
the guard itself responsible for idempotency.
**Verification:** Corrupt the installed binary, rerun the role: the
binary is replaced and `--version` succeeds; a clean rerun still skips
the download entirely.

**Later:** the shell role's hey tasks shipped the same pattern (copy from a
/tmp artifact that check mode never produces), confirmed on Arch and Fedora
hosts; guarded identically with a stat check on 2026-11-30.

### [2026-10-14] Recursive mode "2775" put setgid on Rust toolchain files

**Mistake:** The rust role set `mode: "2775"` with `recurse: true` on
`/opt/rust`, assuming the mode would only affect directories.
**Root cause:** `ansible.builtin.file` applies `mode` literally to every file
and directory when recursing. setgid on executables makes the kernel set
`AT_SECURE` at exec (egid `devtools` != rgid), so glibc refuses to expand
`$ORIGIN` in rustc's RUNPATH — every `cargo build`/`rustc` invocation fails
with `librustc_driver-*.so: cannot open shared object file` even though the
library exists (`ldd` misleadingly resolves it, because it never execs the
binary).
**Prevention:** Never recurse a mode containing setuid/setgid bits over a
tree with executables. Recurse ownership only; apply `2775` to directories
explicitly (`find` + `file` loop). File creation/replacement by group
members still works through the group-writable directories. The role also
carries an idempotent repair pass that strips setuid/setgid from regular
files, so rerunning the playbook heals hosts broken by the old mode.
**Verification:** `rustc --version` works as a non-root user after the role
runs; `find /opt/rust -type f -perm /6000` returns nothing; `find /opt/rust
-type d -perm /2000` still lists the directories.

### [2026-11-30] hosts: all silently matched no hosts on `-i localhost` runs

**Mistake:** Changed the generated play to `hosts: all` while `make
configure`, `first-boot`, `profile-*`, the CI fresh-install workflow and the
teardown headers kept `-i localhost`. ansible-core's implicit localhost does
not match `all`, so every one of those runs printed "skipping: no hosts
matched" and exited 0: a silent no-op that looked green.
**Root cause:** Assumed the implicit localhost joins the `all` group; it does
not (ansible warns about it in --syntax-check output, which was missed). The
ad-hoc `-i localhost,` list matches `all` but connects over SSH, so it is not
a drop-in either.
**Prevention:** When a play's target pattern changes, smoke every inventory
path with `--list-hosts` and one real task run before trusting exit codes,
and grep all `-i` call sites (Makefile, CI, docs) for the same pattern.
Standalone local runs must target a real inventory host:
`inventory/localhost.yml`. Flag plumbing (LIMIT/--limit and friends) can only
be proven against a multi-host inventory: with one host, `--limit` is a no-op
and a dropped flag is invisible.
**Verification:** `ansible-playbook -i inventory/localhost.yml play.yml
--list-hosts` lists localhost; `make configure TAGS=shell ANSIBLE_EXTRA=--check`
runs tasks again (recap ok>0, rc 0).

### [2026-11-30] A handler wrapping a block cannot be notified

**Mistake:** Defined the gpu_drivers NVIDIA handler as a named `block:` holding
two handler tasks and notified it by that name. Its `when` also referenced a
variable the role never sets (`_drivers_to_install`).
**Root cause:** `notify` resolves against handler names and `listen` topics
only; a block contributes just its inner tasks, so the outer name matched
nothing and the handler had never run. ansible-core 2.22 turns a missing
handler into a run-aborting error (`ERROR_ON_MISSING_HANDLER`, default true).
The error prints after the skipping hosts and before the changed host's own
line, so the guilty host is the one missing from the output.
**Prevention:** One flat handler per step; several steps on one topic use
`listen:` and run in definition order. Check every handler `when` against what
the role's tasks actually set. After an ansible-core upgrade, audit `notify`
targets against handler names before a full run.
**Verification:** A check-mode probe that notifies the topic prints
`RUNNING HANDLER` for every step; a non-NVIDIA driver list skips both.

### [2026-11-30] Read-only probes and staging consumers break only in check mode

**Mistake:** Fixed the hey check-mode failure tag by tag (`TAGS=shell` green)
and treated dry runs as clean; the first full `make push ANSIBLE_EXTRA=--check`
then failed in seven roles (cursor-theme, kubernetes, golang, ai, editors,
pass_cli, plus the external asdf and binaries roles).
**Root cause:** Three habits that never matter in a real run. Probes written
as plain `command`/`uri` tasks are skipped in check mode, so the next task
asserts on an empty path, indexes `[0]` of an empty list, or reads `.content`
of a skipped dict. Consumers of a download or staging directory (`unarchive`,
`copy remote_src`, `file` mode) fail when the producing task was only
simulated. `unarchive` without `remote_src: true` reads the archive on the
controller, which only works while controller and target are one machine.
**Prevention:** Give every read-only probe `check_mode: false` (with
`changed_when: false`). After a download or directory-creating task, gate
consumers on `stat` evidence: `not (ansible_check_mode and not
<stat>.stat.exists)`. Use `remote_src: true` for anything downloaded on the
target. Prove dry-run safety with one full `--check` run over the fleet,
reading its resilience report; per-tag runs prove nothing.
**Verification:** `make push LIMIT=<hosts> ANSIBLE_EXTRA=--check` ends with
`rescued=0` for local roles, and `failures.<host>.json` names only the
external roles.

### [2026-11-30] Accepted a check-mode probe where every case printed `skipping`

**Mistake:** Proved a fixed handler with three check-mode probe cases that all
printed `skipping`, and reported it green; the verbose rerun showed the
positive case was skipped by a false `when`.
**Root cause:** In check mode a passing task and a condition-false task look
identical, and `-e key=value` hands over a string, so the condition under test
never saw the list shape the role produces.
**Prevention:** A positive/negative probe pair must differ observably: rerun
with `-v` and confirm the positive case's skip reason is check mode while the
negative case's is the condition. Feed structured inputs as JSON
(`-e '{"k": [...]}'`).
**Verification:** `-v` shows `"skip_reason": "Conditional result was False"`
only for the negative case.

### [2026-11-30] Exported `ANSIBLE_ROLES_PATH` redirected `make install` to a scratch dir

**Mistake:** Tested patched copies of two external roles by exporting
`ANSIBLE_ROLES_PATH=<scratch>:...` in the shell, then later ran `make install`
in the same shell. It exited 0 and printed "installed successfully", but the
roles landed in the scratch dir and `~/.ansible/roles` kept the old code.
**Root cause:** `ANSIBLE_ROLES_PATH` overrides the roles path for every later
Ansible command in that shell, `ansible-galaxy install` writes into the first
`roles_path` entry, and its output never names the destination.
**Prevention:** Scope the override to the single command
(`ANSIBLE_ROLES_PATH=... make push ...`), never `export` it, and verify an
install by the installed content, not the exit code.
**Verification:** `ansible-config dump` lists `DEFAULT_ROLES_PATH(default)`
with no `env:` source before `make install`; afterwards
`~/.ansible/roles/<role>` contains the expected change.

### [2026-11-30] Rewrote a HOME lookup that a plain-Python reader depends on

**Mistake:** Treated every `lookup('env','HOME')` in variable examples as the
stale "controller home" form: the `resilience_report_path` example in the
`host_vars` templates became `ansible_facts['user_dir']` with a note that
`make rerun-failed` reads it.
**Root cause:** `scripts/rerun_failed.py` resolves that one variable outside
Ansible, from `group_vars` only, and expands just the HOME-lookup idiom. Any
other Jinja makes it fall back to the default report path, so the rerun can
read a different report than the run wrote.
**Prevention:** Before switching a lookup to facts, check who else reads the
variable (`git grep <name> -- scripts Makefile`). `resilience_report_path`
keeps the HOME lookup and lives in `group_vars`, not `host_vars`.
**Verification:** With the override in `group_vars/all/local.yml`,
`python3 -c "import sys; sys.path.insert(0, 'scripts'); import rerun_failed as
r; print(r.report_path_from_group_vars())"` prints the overridden path and no
"unsupported Jinja" note.

### [2026-12-01] Liveness checker guessed Arch scope from file names

**Mistake:** The Fedora series added Fedora-only package tasks and
`*-fedora.yml` task files without touching `scripts/package_liveness.py`.
The monthly job then reported 23 Fedora names as DEAD and flagged a
deliberately guarded `yay` fallback as MOVED, while
`kde/tasks/arch-debian.yml` (Arch + Debian) had been skipped as
Debian-only by its file name, leaving 11 Arch packages unchecked.
**Root cause:** The checker inferred "runs on Arch" from a naming
convention (`-debian.yml`) and one Debian-only condition form, so every
new OS or file name changed its scope silently.
**Prevention:** Keep Arch reachability derived from the `when` chain at
the task and at its import site (`runs_on_arch`). When adding a new
gating form, extend that function and add a selftest case; run
`python3 scripts/package_liveness.py --selftest` (no network) in the
same change that adds OS-gated package tasks.
**Verification:** `python3 scripts/package_liveness.py` reports "all
package names alive and correctly sourced", and `--selftest` covers a
Fedora-only task, a Fedora-only import chain, an Arch + Debian import
site, and a name installed from either pacman or the AUR.

### [2026-12-04] The controller was listed twice in the fleet inventory

**Mistake:** `inventory/hosts.yml` carried the controller both as `localhost`
and under its own hostname, to get it into the `laptops` group. `make push`
configured it twice in parallel; six roles failed with symptoms that looked
unrelated (pacman "could not update package db", git "shallow file has
changed", a failed neovim build, a failed package install).
**Root cause:** Ansible treats two inventory names as two machines, so the
same tasks ran concurrently on one host and raced for pacman's database
lock, the same git clones and the same build tree. Nothing warns about it,
and the resilience report shows the two names as two hosts.
**Prevention:** One entry per machine; the controller is `localhost`. For a
group run that must include it, select both (`LIMIT=laptops,localhost`).
When diagnosing fleet failures, compare the inventory against the hosts'
kernel hostnames before reading individual role errors.
**Verification:** `make inventory-graph` shows this machine once, as
`localhost`, and each pacman refresh task leaves one line per run in
`/var/log/pacman.log`.

### [2026-12-04] A mount-point guard trusted the `mounts` fact with armed automounts

**Mistake:** `network_shares` skipped its mount-point task only for paths in
`ansible_facts['mounts']`. On a laptop whose automounts were armed the task
ran on every share instead and the role failed with "One or more items
failed".
**Root cause:** The fact collector drops every mount whose device is neither
a path nor `host:/export`, so an armed automount (device `systemd-1`) is
absent from the fact, which is also stale by role time in a long run. The
`file` module (and `stat`) on an automount point triggers the mount, then
tries to enforce local owner/mode on the remote export.
**Prevention:** Decide on mount state from a list taken at role time
(`findmnt --all --raw --output TARGET`), and never point `file` or `stat` at
a path that may be an armed automount point.
**Verification:** With automounts armed and idle, the role reports every
share as skipped for that task, `mnt-*.mount` stays inactive and the journal
shows no "Mounting mnt-*".

### [2026-12-04] A "dropped package" entry removed the package that provides it

**Mistake:** `syncthingtray-qt6` stayed in the `aur` role's list of names
dropped from the AUR after the official `syncthingtray` package began to
provide that name. Every run removed `syncthingtray` and a later role
reinstalled it, which surfaced as a failed install once two threads raced.
**Root cause:** `community.general.pacman` resolves a name that is neither
installed nor in the repos under that exact name through
`pacman --sync --print`, which follows `provides`.
**Prevention:** Keep `state: absent` cleanup lists to names that nothing
installs or provides. Before adding or keeping a name, run
`pacman --sync --print-format %n <name>`: a hit names a package to leave
alone.
**Verification:** A rerun leaves no `pacman --remove` line in
`/var/log/pacman.log` for a package another role installs.

### [2026-12-04] Per-host report names left rerun-failed on a stale report

**Mistake:** The fleet run made the resilience writer name the controller's
report `failures.<host>.json`, but `scripts/rerun_failed.py` went on reading
only `failures.json`. After a `make push` that rescued failures,
`make rerun-failed` answered from an older single-host run's report.
**Root cause:** Changed the artifact's file name in `tasks/resilience/`
without revisiting the plain-Python reader that resolves the same path
outside Ansible.
**Prevention:** When an artifact name gains a variant, grep its readers
(`git grep <name> -- scripts Makefile`) and give them the same rule. A
reader that picks "the latest" must also prove the file belongs to this
machine: shared home directories hold one report per machine. Prove it on
every path that resolves a report, the fallback to the default name included.
**Verification:** With an older clean `failures.json` next to a newer
`failures.<host>.json` that lists a failure, `make rerun-failed` reruns that
role; `tests/test_rerun_failed.py::TestNewestOwnReport` pins the rule.

### [2026-12-04] Handed over a command too long for one terminal line

**Mistake:** Gave a one-line `ansible ... -a '{json}'` command of about 220
columns for the user to paste. The terminal wrapped it, the paste carried
the wrap as a real newline inside the JSON, and the ad-hoc parser rejected
it ("Invalid control character"); nothing ran, twice.
**Root cause:** Relied on copy-paste fidelity for a line longer than the
terminal instead of testing the pasted form.
**Prevention:** Keep every line of a hand-over command under about 140
columns with backslash continuations and no shell-specific syntax, or put
the long line in a script and hand over its name. Test the exact text first,
as a no-op where possible.
**Verification:** The command runs when pasted from the transcript.

### [2026-12-04] A directory link into a tracked directory dropped host vars

**Mistake:** In a throwaway worktree, linked the checkout's
`inventory/host_vars` and `inventory/group_vars` with
`ln -sfn <src> inventory/host_vars`. Both are real tracked directories (they
hold the `*.example.yml` files), so each link landed inside as a stray entry
Ansible never loads. Every remote host then resolved the controller's
`group_vars/all/local.yml` values: outback showed `hostname: tracks` and this
machine's `network_shares_config`, one command away from being applied.
**Root cause:** Assumed `-n` replaces an existing path; it only avoids
dereferencing a symlink that points at a directory. Nothing would have
failed, because the wrong values are valid.
**Prevention:** Link the individual non-example `*.yml` files, and before any
run from a worktree diff `ansible-inventory -i inventory/hosts.yml --host
<host>` against the real checkout.
**Verification:** The two dumps are byte-identical and show the host's own
`hostname`.

### [2026-12-04] Handed over a manual step without asking why the role had not done it

**Mistake:** Outback kept asking for a sudo password, so a manual sudoers
command was prepared and handed over, with the reason recorded as "not run
yet".
**Root cause:** Did not read the wiring. The only task that writes the rule
lives in `base`, which `profiles/_base.yml` declared `os: archlinux`;
`sudo_without_password: true` was already set for every machine and never
reached Fedora.
**Prevention:** When a role-managed state is missing on a host, read that
role's profile entry and `when` chain for the host's OS before proposing a
manual step, and state the cause.
**Verification:** The answer names the role, its profile line and why it
skipped; a manual step is a stopgap with its replacement planned.

### [2026-12-04] A discarded draft stayed installed on the host

**Mistake:** During the SELinux investigation I applied role edits from the
working tree (a `network-shares-recheck` timer running the dispatcher script
every 30 s, plus an ad hoc policy module letting `init_t` execute it), then
later discarded those edits. The host kept the units and the module, the
refused unit raised ~400 setroubleshoot alerts in three hours, and the
installed dispatcher script was the stale draft, not the repo template.
**Root cause:** Treated a clean `git status` as evidence about the host. State
installed by an experiment survives the deletion of the edits that produced
it, and nothing in the tree removes drift it never managed.
**Prevention:** When an experiment installs host state from uncommitted role
edits, remove that state in the same session before discarding the edits
(units, priority-400 policy modules, local fcontext rules, staged files).
Inventory host drift against the tree (`systemctl list-unit-files`,
`semodule --list=full | awk '$1>=400'`) instead of trusting the worktree.
**Verification:** `systemctl list-unit-files` and the priority-400 module list
contain only what the tree installs; re-applying the owning role reports the
staged files unchanged, and the alert count for the removed signature stays 0.

### [2026-12-04] Root-caused a dispatcher script against the wrong SELinux domain

**Mistake:** Measured denials after running the NM dispatcher script under
`runcon` in `NetworkManager_dispatcher_t` and designed a workaround (the
recheck timer above) for permissions the real dispatch path never needed.
**Root cause:** Assumed the script's file label implies its domain. Fedora's
policy carries
`type_transition NetworkManager_dispatcher_t NetworkManager_dispatcher_script_t
→ NetworkManager_dispatcher_custom_t`: with the stock label, NetworkManager's
runs execute in the plugin domain, where `systemctl` and `umount` are already
allowed. The manual `runcon` reproduction also misleads: after a `setcon`, the
next exec requires `entrypoint`, so children behave unlike a real dispatch.
**Prevention:** Before designing around a domain, read the `type_transition`
rules from the loaded policy (setools against
`/etc/selinux/targeted/policy/policy.*`) or capture the `subj=` of a real
event with a temporary audit watch (`-F path=… -S execve`); never infer the
domain from the file label or a runcon reproduction.
**Verification:** A real NM dispatch shows the script's execve record with the
domain the analysis assumed, `exit=0`, no dispatcher failure line and no AVC.

### [2026-12-04] A zero count hid a rejected time filter

**Mistake:** A counting helper passed `ausearch -m avc -ts 'MM/DD/YYYY
HH:MM:SS'`, which this audit userspace rejects ("Invalid start time"), and
reported 0 denials per client variant; the resulting conclusion (which client
options trigger the sshd denial) was briefly trusted.
**Root cause:** The helper swallowed ausearch's error text and printed the
empty result as a count of zero.
**Prevention:** Time-window counts must surface the tool's own first line
(error or result); prefer `-ts recent` plus an awk window over record
timestamps instead of full date+time arguments. When correlating a trace with
an AVC, match the final component and the inode (`name=home`, `ino=256`), not
the absolute path: a dirfd walk opens `"home"` relative to `/`, which a grep
for `"/home"` never sees.
**Verification:** A helper run against a known denial returns its count.

### [2026-12-04] Trusted `showmount -e` as proof a mount would succeed

**Mistake:** Told the user to confirm a NAS export change with `showmount -e`
listing the new client range, then switched the laptop shares to the
Tailscale address on that evidence alone. The first real mount was refused
("access denied by server while mounting"); a push would have broken four
shares on every laptop, at home included.
**Root cause:** `showmount -e` prints the configured export list, not what
`mountd` accepts from this client. The Synology refused the request while
listing the range: its Tailscale package ran in userspace mode (the DSM 7
default), where mounts appear to come from localhost with an unprivileged
port; the mounts succeeded once TUN was enabled.
**Prevention:** Before changing a share's `src`, or calling a server-side
prerequisite done, mount the export read-only from the client over the new
address (`sudo mount -t nfs -o vers=3,ro <src> /mnt/x`) and unmount. Hand
that command over as the check, never `showmount`.
**Verification:** The read-only mount succeeds over the new address before
any `src` changes in a group_vars file.

### [2026-12-11] Recommended disabling Tailscale key expiry on laptops

**Mistake:** After every laptop share moved to a Tailscale address, told the
user to disable key expiry on the laptops so the shares could not break.
**Root cause:** Treated expiry as pure friction for the mounts and left the
case it protects against, a lost or stolen node, out of the tradeoff.
**Prevention:** Disable key expiry only on servers and NAS nodes that do
not travel. Keep it on laptops and make the date visible instead: with a
Tailscale-addressed share the role installs `tailscale-key-expiry.timer`,
which fails once the key is near expiry or Tailscale is logged out.
**Verification:** `tailscale status --json` lists a `KeyExpiry` for each
laptop and none for a NAS node; under the threshold `systemctl status
tailscale-key-expiry.service` prints the days left.

### [2026-12-14] A systemd timer executed a NetworkManager dispatcher script

**Mistake:** Pointed `network-shares-recheck.service` at
`/etc/NetworkManager/dispatcher.d/90-network-shares`, and on outback (Fedora,
SELinux enforcing) reported the recheck timer as installed after checking only
that the timer was enabled and active. The service had failed every 30 seconds
since: 1606 failed runs in one day, one denial each.
**Root cause:** A file under `dispatcher.d` is labeled
`NetworkManager_dispatcher_script_t`. NetworkManager may execute it, but
systemd (`init_t`) is denied `execute`, so the unit fails at EXEC with 203
before the script starts. `SELinuxContext=` cannot help: systemd is refused
the file first. The timer's state is not the service's result.
**Prevention:** A unit's `ExecStart` must be a file systemd's own domain may
execute; install the same template under `/usr/local/sbin` for the timer and
leave the `dispatcher.d` copy to NetworkManager. On an SELinux host verify
with `systemctl show <service> -p Result -p ExecMainStatus` and read the
unit's journal, never `is-active` on the timer alone.
**Verification:** On the enforcing host the service reports `Result=success`
and `ausearch -m avc -ts recent` shows no denial for it; the recheck still
disarms and re-arms the shares.

### [2026-12-16] sshd template hardcoded the Arch sftp-server path; SFTP dead on Debian hosts

**Mistake:** `roles/ssh/templates/sshd_config.j2` shipped `Subsystem sftp
/usr/lib/ssh/sftp-server` (the Arch path) to every host. Debian/Ubuntu keeps
the binary at `/usr/lib/openssh/sftp-server`, so sshd started fine but every
SFTP session (sftp, scp from OpenSSH 9.0+, GUI SFTP clients) failed with
"Connection closed" while plain ssh worked. Confirmed on media-vm (Ubuntu)
via `sudo sshd -T` and an sftp self-test; every other Debian host is
affected until the playbook next runs against it from a checkout containing
this commit.
**Root cause:** A distro-specific binary path inside an otherwise
cross-distro template, with no os_family guard on the push task — unlike
the package tasks in the same file, which branch on os_family.
**Prevention:** Keep distro-specific values out of shared templates. Use
`Subsystem sftp internal-sftp` (in-process, identical behavior on Arch and
Debian), or branch the line on `ansible_facts['os_family']`.
**Verification:** media-vm 2026-12-16: line 14 changed in template and live
file (candidate `sshd -t` passed before install), reload kept sessions,
`sftp localhost` pwd plus put/get round trip byte-identical, legacy and
SFTP-mode scp both exit 0; `make pytest` green on the rebased tree.
### [2026-12-16] Top-level sudo proved nothing about ansible become

**Mistake:** Planned to run `clouddrive-removal.yml` (become tasks) from the
agent shell after `sudo -n true` succeeded, and said the header command runs
here; the first `--check` failed every become task with
`sudo: The "no new privileges" flag is set`.
**Root cause:** The agent shell spawns programs inside a sandbox
(`NoNewPrivs: 1` plus a seccomp filter) that neutralizes setuid. `sudo`
typed as the direct command runs outside that sandbox, but the nested
`sudo` that ansible's become plugin launches is inside it and cannot
elevate, so a top-level `sudo -n true` says nothing about a become run.
**Prevention:** Before planning a privileged run from an agent shell, probe
the mechanism once with `ansible localhost -i inventory/localhost.yml -m
command -a 'id -u' -b`. On refusal, hand the run over to the user's own
terminal (lines under 140 columns) and verify locally with `--check` plus
`-e ansible_become_exe=<no-op shim>` so dry runs stay green without
privilege.
**Verification:** The ad-hoc become probe fails with the no-new-privileges
error while `sudo -n id -u` prints 0; with the shim the full `--check` exits
0, and the real run happens only in the user's terminal.

### [2026-12-16] A fixpoint probe must see past its own removal set

**Mistake:** The deb-layout directory probe only ignored the extracted
`.so` files, so on the first real run the parent directories still held
their candidate children, never qualified, and the teardown left
`/usr/lib/nautilus` and `/usr/lib/x86_64-linux-gnu{,/nautilus}` behind;
the header's "a second run reports changed=0" was false for that state.
**Root cause:** The probe ran before the removal task deleted the child
directories, so its view of "empty" lagged one pass behind the removal set.
**Prevention:** When a probe gates a removal loop over a tree, teach it to
ignore every entry the loop itself may remove (here by name: the extension
files and the candidate directory names), so a single run converges.
**Verification:** After the real run, a `--check` rerun reports
`changed=0`; with the fix one real run removes children and parents
together.

### [2026-12-17] A set_fact task cannot reference its own keys

**Mistake:** In `roles/editors/tasks/neovim.yml` I set
`editors_zig_release_bin: "{{ editors_zig_release_dir }}/zig"` inside the
same `set_fact` task that defines `editors_zig_release_dir`; ansible-core
renders every task argument before setting any, so the run fails with
"'editors_zig_release_dir' is undefined". The bug was invisible on the Arch
controller (`when` skipped the task) and to `--syntax-check`.
**Root cause:** Facts set in one task are readable only from later tasks;
intra-task references resolve against pre-task facts.
**Prevention:** Split chains of derived facts into one task per reference
depth, or repeat the source expression. Prove derived-fact rendering with a
small throwaway playbook over real facts, not with check mode: skipped
tasks never render their arguments.
**Verification:** The throwaway playbook fails before the fix and renders
all resolved values after it; `--check` on a non-Arch host shows the tasks
evaluating their conditions instead of failing.

### [2026-12-31] A role template overwrote a chezmoi-managed dotfile

**Mistake:** The dotfiles role rendered `~/.gitconfig` from
`templates/gitconfig.j2` with `force: true`, right after `chezmoi init
--apply` had written the same path from the dotfiles repo (which has carried
`dot_gitconfig` since 2026-04). Every run replaced the dotfiles version, so
an edit committed there (`[init] defaultBranch = main`) was reverted on the
next run.
**Root cause:** Added a template for a path without checking
`chezmoi managed`. Nothing failed: two tasks each reported a change, and
the second one silently won.
**Prevention:** Before a role writes under the user's home, run
`chezmoi managed` for that path. One owner per file: either it is a dotfile
(and the role renders nothing), or the role renders it and the dotfiles'
`.chezmoiignore` lists it (as `.tool-versions` is).
**Verification:** After a full run `chezmoi diff ~/.gitconfig` is empty and
`chezmoi cat ~/.gitconfig` equals the live file; `git config --global
--get init.defaultBranch` keeps the value committed in the dotfiles repo.
