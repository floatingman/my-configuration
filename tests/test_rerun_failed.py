"""Unit tests for scripts/rerun_failed.py (failed-role tag derivation).

Uses synthetic failure reports against the REAL play.yml so the role->tag
mapping (including tag != role-name cases like ansible-role-packages ->
packages) is exercised.
"""

import json
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import rerun_failed  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
PLAY_YML = REPO_ROOT / "play.yml"


def _write_report(tmp_path, failures, **extra):
    report = tmp_path / "failures.json"
    report.write_text(
        json.dumps({"failure_count": len(failures), "failures": failures, **extra}),
        encoding="utf-8",
    )
    return report


def test_missing_report_yields_no_tags(tmp_path, capsys):
    assert rerun_failed.main(["--report", str(tmp_path / "nope.json"), "--tags-only"]) == 0
    assert capsys.readouterr().out.strip() == ""


def test_empty_failure_list_yields_no_tags(tmp_path):
    report = _write_report(tmp_path, [])
    assert rerun_failed.main(["--report", str(report), "--tags-only"]) == 0


def test_role_failures_map_to_playbook_tags(tmp_path, capsys):
    report = _write_report(
        tmp_path,
        [
            {"kind": "role", "role": "media", "error": "boom"},
            {"kind": "role", "role": "fonts", "error": "boom"},
        ],
    )
    assert rerun_failed.main(["--report", str(report), "--tags-only"]) == 0
    tags = capsys.readouterr().out.strip().split(",")
    assert "media" in tags
    assert "fonts" in tags  # nerd-fonts shares the fonts tag; both valid


def test_tag_differs_from_role_name(tmp_path, capsys):
    report = _write_report(
        tmp_path, [{"kind": "role", "role": "ansible-role-packages", "error": "x"}]
    )
    assert rerun_failed.main(["--report", str(report), "--tags-only"]) == 0
    assert capsys.readouterr().out.strip() == "packages"


def test_package_failures_map_to_owner_role_tag(tmp_path, capsys):
    report = _write_report(
        tmp_path,
        [
            {"kind": "package", "role": "base", "package": "ghost-pkg", "error": "x"},
            {"kind": "package", "role": "aur", "package": "ghost-bin", "error": "x"},
        ],
    )
    assert rerun_failed.main(["--report", str(report), "--tags-only"]) == 0
    assert capsys.readouterr().out.strip() == "base,aur"


def test_tags_are_deduplicated_and_ordered(tmp_path, capsys):
    report = _write_report(
        tmp_path,
        [
            {"kind": "role", "role": "aur", "error": "x"},
            {"kind": "package", "role": "base", "package": "a", "error": "x"},
            {"kind": "role", "role": "aur", "error": "y"},
        ],
    )
    assert rerun_failed.main(["--report", str(report), "--tags-only"]) == 0
    assert capsys.readouterr().out.strip() == "aur,base"


def test_unknown_role_is_skipped_with_note(tmp_path, capsys):
    report = _write_report(
        tmp_path,
        [
            {"kind": "role", "role": "removed-role", "error": "x"},
            {"kind": "role", "role": "media", "error": "y"},
        ],
    )
    assert rerun_failed.main(["--report", str(report), "--tags-only"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "media"
    assert "removed-role" in captured.err


def test_invalid_json_exits_nonzero(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        rerun_failed.main(["--report", str(bad), "--tags-only"])
    assert exc.value.code == 1


def test_human_mode_prints_summary_and_command(tmp_path, capsys):
    report = _write_report(
        tmp_path,
        [{"kind": "role", "role": "media", "task": "Install media", "error": "boom"}],
    )
    assert rerun_failed.main(["--report", str(report)]) == 0
    out = capsys.readouterr().out
    assert "media: boom" in out
    assert 'make configure TAGS="media"' in out
    assert "make rerun-failed" in out


def test_report_path_from_environment(tmp_path, monkeypatch, capsys):
    report = _write_report(tmp_path, [{"kind": "role", "role": "media", "error": "x"}])
    monkeypatch.setenv(rerun_failed.ENV_REPORT_VAR, str(report))
    assert rerun_failed.main(["--tags-only"]) == 0
    assert capsys.readouterr().out.strip() == "media"


def test_real_playbook_maps_roles_to_tags():
    """Sanity: the shipped play.yml maps every wrapped role to a tag."""
    mapping = rerun_failed.role_to_tags_map(PLAY_YML)
    assert mapping.get("base") == ["base"]
    assert mapping.get("ansible-role-packages") == ["packages"]
    assert "spell" in mapping


class TestReportPathResolution:
    """The reader must use the same report path the playbook writer uses."""

    def test_group_vars_override_is_used(self, tmp_path, monkeypatch, capsys):
        gv = tmp_path / "group_vars" / "all"
        gv.mkdir(parents=True)
        (gv / "base.yml").write_text(
            "resilience_report_path: "
            "\"{{ lookup('env','HOME') }}/.cache/alt/failures.json\"\n",
            encoding="utf-8",
        )
        report = tmp_path / "failures.json"
        report.write_text(
            json.dumps({"failures": [{"kind": "role", "role": "media", "error": "x"}]}),
            encoding="utf-8",
        )
        # Point HOME so the lookup idiom resolves to the temp report
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(rerun_failed, "GROUP_VARS_DIR", gv)
        monkeypatch.delenv(rerun_failed.ENV_REPORT_VAR, raising=False)
        assert rerun_failed.default_report_path() == (
            tmp_path / ".cache" / "alt" / "failures.json"
        )

    def test_local_group_vars_overrides_base(self, tmp_path, monkeypatch):
        gv = tmp_path / "group_vars" / "all"
        gv.mkdir(parents=True)
        (gv / "base.yml").write_text(
            'resilience_report_path: "/base/path.json"\n', encoding="utf-8"
        )
        (gv / "local.yml").write_text(
            'resilience_report_path: "/local/path.json"\n', encoding="utf-8"
        )
        monkeypatch.setattr(rerun_failed, "GROUP_VARS_DIR", gv)
        assert rerun_failed.default_report_path() == Path("/local/path.json")

    def test_env_var_beats_group_vars(self, tmp_path, monkeypatch):
        gv = tmp_path / "group_vars" / "all"
        gv.mkdir(parents=True)
        (gv / "base.yml").write_text(
            'resilience_report_path: "/base/path.json"\n', encoding="utf-8"
        )
        monkeypatch.setattr(rerun_failed, "GROUP_VARS_DIR", gv)
        monkeypatch.setenv(rerun_failed.ENV_REPORT_VAR, "/env/path.json")
        assert rerun_failed.default_report_path() == Path("/env/path.json")

    def test_unresolvable_jinja_falls_back_to_default(self, tmp_path, monkeypatch):
        gv = tmp_path / "group_vars" / "all"
        gv.mkdir(parents=True)
        (gv / "base.yml").write_text(
            'resilience_report_path: "{{ playbook_dir }}/x.json"\n', encoding="utf-8"
        )
        monkeypatch.setattr(rerun_failed, "GROUP_VARS_DIR", gv)
        monkeypatch.setattr(
            rerun_failed, "DEFAULT_REPORT", tmp_path / "cache" / "failures.json"
        )
        assert rerun_failed.default_report_path() == rerun_failed.DEFAULT_REPORT


def _own_report(directory, name, failures=(), mtime=0, **extra):
    path = directory / name
    path.write_text(
        json.dumps(
            {
                "status": "complete",
                "failure_count": len(failures),
                "failures": failures,
                **extra,
            }
        ),
        encoding="utf-8",
    )
    os.utime(path, (mtime, mtime))
    return path


def _read_then_remove(trigger, victim):
    """A report reader that removes `victim` after reading `trigger`."""
    real_read = rerun_failed._read_report_quietly

    def read(path):
        report = real_read(path)
        if path.name == trigger.name:
            victim.unlink()
        return report

    return read


@pytest.fixture
def report_dir(tmp_path, monkeypatch):
    """The default report location, cut off from the real machine."""
    monkeypatch.setattr(rerun_failed, "DEFAULT_REPORT", tmp_path / "cache" / "failures.json")
    monkeypatch.setattr(rerun_failed, "GROUP_VARS_DIR", tmp_path / "no-group-vars")
    monkeypatch.delenv(rerun_failed.ENV_REPORT_VAR, raising=False)
    monkeypatch.setattr(rerun_failed.socket, "gethostname", lambda: "tracks.lan")
    rerun_failed.DEFAULT_REPORT.parent.mkdir()
    return rerun_failed.DEFAULT_REPORT.parent


class TestNewestOwnReport:
    """After a multi-host run this machine's report is failures.<host>.json."""

    def test_newer_per_host_report_supersedes_older_single_host_one(
        self, report_dir, capsys
    ):
        _own_report(report_dir, "failures.json", mtime=100)
        newer = _own_report(
            report_dir,
            "failures.localhost.json",
            [{"kind": "role", "role": "media", "error": "x"}],
            mtime=200,
            hostname="tracks",
        )

        assert rerun_failed.default_report_path() == newer
        assert rerun_failed.main(["--tags-only"]) == 0
        captured = capsys.readouterr()
        assert captured.out.strip() == "media"
        assert "this command covers this machine only" in captured.err

    def test_newer_single_host_report_still_wins(self, report_dir):
        newer = _own_report(report_dir, "failures.json", mtime=300)
        _own_report(report_dir, "failures.localhost.json", mtime=200, hostname="tracks")

        assert rerun_failed.default_report_path() == newer

    def test_another_machines_newer_report_is_not_read(self, report_dir, capsys):
        """A shared home directory holds one report per machine."""
        own = _own_report(
            report_dir,
            "failures.json",
            [{"kind": "role", "role": "media", "error": "x"}],
            mtime=100,
        )
        _own_report(
            report_dir,
            "failures.media-vm.json",
            [{"kind": "role", "role": "base", "error": "x"}],
            mtime=300,
            hostname="media-vm",
        )

        assert rerun_failed.default_report_path() == own
        assert rerun_failed.main(["--tags-only"]) == 0
        assert capsys.readouterr().out.strip() == "media"

    def test_custom_inventory_name_is_recognised_by_hostname(self, report_dir, capsys):
        desk = _own_report(
            report_dir, "failures.desk.json", mtime=200, hostname="Tracks.LAN"
        )
        _own_report(report_dir, "failures.json", mtime=100)

        assert rerun_failed.default_report_path() == desk
        assert rerun_failed.main([]) == 0
        assert "this command covers this machine only" in capsys.readouterr().err

    def test_reports_without_hostname_are_judged_by_name(self, report_dir):
        """Older reports predate the hostname field: only known names count."""
        for name in (
            "failures.localhost.json",
            "failures.tracks.json",
            "failures.Tracks.json",
            "failures.tracks.lan.json",
        ):
            _own_report(report_dir, name, mtime=200)
            assert rerun_failed.default_report_path() == report_dir / name
            (report_dir / name).unlink()
        _own_report(report_dir, "failures.desk.json", mtime=200)
        _own_report(report_dir, "failures.json", mtime=100)

        assert rerun_failed.default_report_path() == report_dir / "failures.json"

    def test_no_own_report_falls_back_to_the_default_path(self, report_dir, capsys):
        _own_report(
            report_dir, "failures.media-vm.json", mtime=300, hostname="media-vm"
        )

        assert rerun_failed.default_report_path() == rerun_failed.DEFAULT_REPORT
        assert rerun_failed.main(["--tags-only"]) == 0
        captured = capsys.readouterr()
        assert captured.out == "\n"
        assert captured.err == ""

    def test_another_machines_default_report_is_not_read(self, report_dir, capsys):
        """With no report of its own, another machine's failures.json is ignored."""
        _own_report(
            report_dir,
            "failures.json",
            [{"kind": "role", "role": "base", "error": "x"}],
            mtime=300,
            hostname="media-vm",
        )

        assert rerun_failed.default_report_path() == report_dir / "failures.tracks.json"
        assert rerun_failed.main([]) == 0
        captured = capsys.readouterr()
        assert "base" not in captured.out
        assert "multi-host run" not in captured.err
        assert "No failure report" in captured.err

    def test_report_removed_before_its_mtime_is_read_is_skipped(
        self, report_dir, monkeypatch
    ):
        """A run starting meanwhile can remove a report mid-comparison."""
        own = _own_report(report_dir, "failures.tracks.json", mtime=200)
        doomed = _own_report(report_dir, "failures.localhost.json", mtime=300)
        monkeypatch.setattr(
            rerun_failed, "_read_report_quietly", _read_then_remove(doomed, doomed)
        )

        assert rerun_failed.default_report_path() == own

    def test_newest_report_removed_before_the_comparison_is_skipped(
        self, report_dir, monkeypatch
    ):
        """The newest report so far can be removed before a later comparison."""
        own = _own_report(report_dir, "failures.tracks.json", mtime=200)
        doomed = _own_report(report_dir, "failures.localhost.json", mtime=300)
        # Reading the older report, compared last, removes the newest one.
        monkeypatch.setattr(
            rerun_failed, "_read_report_quietly", _read_then_remove(own, doomed)
        )

        assert rerun_failed.default_report_path() == own


class TestProfileRestoreDict:
    """The rerun must restore the failed run's selection context."""

    def test_profile_keys_and_disable_flags(self):
        report = {
            "profile": "hyprland",
            "display_manager": "sddm",
            "desktop_environment": "hyprland",
            "disabled_roles": ["i3", "gnome"],
        }
        restore = rerun_failed.profile_restore_dict(report, group_vars={})
        assert restore["profile"] == "hyprland"
        assert restore["display_manager"] == "sddm"
        assert restore["desktop_environment"] == "hyprland"
        assert restore["disable_i3"] is True
        assert restore["disable_gnome"] is True

    def test_values_matching_group_vars_are_not_restored(self):
        """The rerun re-reads group_vars anyway; only CLI overrides come back."""
        report = {
            "profile": "hyprland",
            "display_manager": "sddm",
            "laptop": True,
            "user_environment": True,
            "bluetooth_disable": False,
        }
        restore = rerun_failed.profile_restore_dict(
            report,
            group_vars={
                "profile": "hyprland",
                "display_manager": "sddm",
                "laptop": True,
                "bluetooth": {"disable": False},
            },
        )
        assert restore == {}  # everything matches what the rerun reads anyway

    def test_overlay_selectors_are_restored_with_native_types(self):
        report = {"laptop": True, "user_environment": False, "bluetooth_disable": True}
        restore = rerun_failed.profile_restore_dict(report, group_vars={})
        assert restore["laptop"] is True
        assert restore["user_environment"] is False
        assert restore["bluetooth"] == {"disable": True}

    def test_bluetooth_restore_keeps_other_group_vars_keys(self):
        """The override merges over the machine's dict, not replaces it."""
        restore = rerun_failed.profile_restore_dict(
            {"bluetooth_disable": True},
            group_vars={"bluetooth": {"disable": False, "future_key": "keep"}},
        )
        assert restore["bluetooth"] == {"disable": True, "future_key": "keep"}

    def test_overlay_defaults_matching_effective_state_are_skipped(self):
        # user_environment defaults to true; a report recording true on a
        # host without a group_vars override needs no restore
        restore = rerun_failed.profile_restore_dict(
            {"user_environment": True, "laptop": False}, group_vars={}
        )
        assert restore == {}

    def test_empty_context_yields_no_args(self):
        assert rerun_failed.profile_restore_dict({}, group_vars={}) == {}
        assert (
            rerun_failed.profile_restore_dict(
                {
                    "profile": "",
                    "display_manager": "",
                    "disabled_roles": [],
                    "laptop": None,
                    "user_environment": None,
                    "bluetooth_disable": None,
                },
                group_vars={},
            )
            == {}
        )

    def test_write_extra_vars_mode_prints_file_argument(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(rerun_failed, "load_group_vars", lambda: {})
        report = _write_report(
            tmp_path,
            [{"kind": "role", "role": "media", "error": "x"}],
            profile="hyprland",
            display_manager="sddm",
            laptop=True,
        )
        assert rerun_failed.main(["--report", str(report), "--write-extra-vars"]) == 0
        out = capsys.readouterr().out.strip()
        assert out.startswith("-e @")
        assert out.endswith(rerun_failed.EXTRA_VARS_FILENAME)
        # the file exists and carries native types
        data = json.loads(Path(out.split("@", 1)[1]).read_text(encoding="utf-8"))
        assert data["profile"] == "hyprland"
        assert data["laptop"] is True

    def test_write_extra_vars_removes_stale_file_when_no_overrides(self, tmp_path):
        stale = tmp_path / rerun_failed.EXTRA_VARS_FILENAME
        stale.write_text('{"stale": true}', encoding="utf-8")
        report_path = _write_report(
            tmp_path, [{"kind": "role", "role": "media", "error": "x"}]
        )
        report = json.loads(report_path.read_text(encoding="utf-8"))
        arg = rerun_failed.write_extra_vars_file(report, report_path)
        assert arg == ""
        assert not stale.exists()

    def test_human_mode_shows_ansible_extra(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(rerun_failed, "load_group_vars", lambda: {})
        report = _write_report(
            tmp_path,
            [{"kind": "role", "role": "media", "error": "x"}],
            profile="hyprland",
        )
        assert rerun_failed.main(["--report", str(report)]) == 0
        out = capsys.readouterr().out
        assert 'TAGS="media" ANSIBLE_EXTRA="-e @' in out

    def test_incomplete_report_warns(self, tmp_path, capsys):
        report = _write_report(
            tmp_path,
            [{"kind": "role", "role": "media", "error": "x"}],
            status="in-progress",
        )
        assert rerun_failed.main(["--report", str(report), "--tags-only"]) == 0
        err = capsys.readouterr().err
        assert "in-progress" in err
        assert "may be partial" in err

    def test_extra_vars_argument_is_a_single_shell_word(self, tmp_path, monkeypatch):
        """The -e argument must survive unquoted $(ANSIBLE_EXTRA) expansion.

        Regression: inline JSON `{"a":1,"b":2}` is split by bash brace
        expansion when the Makefile expands ANSIBLE_EXTRA unquoted, so any
        multi-key restore crashed ansible-playbook with exit 2. A single
        `-e @/abs/path` word cannot be split, brace-expanded or globbed.
        """
        monkeypatch.setattr(rerun_failed, "load_group_vars", lambda: {})
        report_path = _write_report(
            tmp_path,
            [{"kind": "role", "role": "media", "error": "x"}],
            profile="i3",
            display_manager="lightdm",
            desktop_environment="i3",
            laptop=True,
        )
        report = json.loads(report_path.read_text(encoding="utf-8"))
        arg = rerun_failed.write_extra_vars_file(report, report_path)
        assert len(arg.split()) == 2  # exactly: -e @/abs/path
        path_word = arg.split()[1]
        assert "," not in path_word and "{" not in path_word
        assert path_word.startswith("@/")

    def test_extra_vars_argument_argv_shape_via_sh(self, tmp_path, monkeypatch):
        """The real executable argv: expand the argument through /bin/sh.

        Mirrors the configure recipe exactly (`$(ANSIBLE_EXTRA)` expanded
        unquoted into shell source) and asserts the two-word argv that
        ansible-playbook receives.
        """
        import subprocess

        monkeypatch.setattr(rerun_failed, "load_group_vars", lambda: {})
        report_path = _write_report(
            tmp_path,
            [{"kind": "role", "role": "media", "error": "x"}],
            profile="hyprland",
            laptop=True,
        )
        report = json.loads(report_path.read_text(encoding="utf-8"))
        arg = rerun_failed.write_extra_vars_file(report, report_path)
        argv = subprocess.run(
            ["/bin/sh", "-c", 'printf "%s\\n" ansible-playbook ' + arg],
            capture_output=True, text=True, check=True,
        ).stdout.splitlines()
        assert argv == ["ansible-playbook", "-e", arg.split()[1]]

    def test_report_path_with_spaces_falls_back_to_safe_location(self, tmp_path, monkeypatch):
        """A resilience_report_path containing spaces must not split the
        @file operand; the file is created securely (mkstemp: unpredictable
        name, no symlink exposure in the world-writable temp dir) in a
        space-free location, and stale fallbacks are cleaned up."""
        import tempfile as _tempfile

        monkeypatch.setattr(rerun_failed, "load_group_vars", lambda: {})
        spacey_dir = tmp_path / "run reports"
        spacey_dir.mkdir()
        report_path = spacey_dir / "failures.json"

        def _report_with(profile):
            report_path.write_text(
                json.dumps({"failures": [{"kind": "role", "role": "media", "error": "x"}],
                            "profile": profile}),
                encoding="utf-8",
            )
            return json.loads(report_path.read_text(encoding="utf-8"))

        arg = rerun_failed.write_extra_vars_file(_report_with("hyprland"), report_path)
        assert len(arg.split()) == 2
        path_word = arg.split()[1]
        assert " " not in path_word
        assert path_word.startswith("@")
        # secure fallback: unpredictable mkstemp name under the real temp dir
        fallback = Path(path_word[1:])
        assert fallback.parent == Path(_tempfile.gettempdir())
        assert rerun_failed._FALLBACK_PREFIX in fallback.name
        assert json.loads(fallback.read_text(encoding="utf-8"))["profile"] == "hyprland"

        # a second write keeps only the newest fallback file
        arg2 = rerun_failed.write_extra_vars_file(_report_with("i3"), report_path)
        assert not fallback.exists()
        assert json.loads(Path(arg2.split()[1][1:]).read_text(encoding="utf-8"))["profile"] == "i3"

        # no overrides -> the fallback is cleaned up entirely
        assert rerun_failed.write_extra_vars_file(
            {"failures": [{"kind": "role", "role": "media", "error": "x"}]}, report_path
        ) == ""
        assert not Path(arg2.split()[1][1:]).exists()


def _failed(role):
    return {"kind": "role", "role": role, "task": "some task", "error": "boom"}


def _mirror(directory, inventory_name, failures=(), **extra):
    """One host's mirrored report in the controller's last-run record."""
    return _own_report(directory, f"{inventory_name}.json", failures, **extra)


def _restored(ansible_extra):
    """The `-e @<file>` argument in a nested run's ANSIBLE_EXTRA, and the
    overrides that file holds."""
    (argument,) = re.findall(r"-e @\S+", ansible_extra)
    return argument, json.loads(Path(argument[4:]).read_text(encoding="utf-8"))


@pytest.fixture
def last_run(report_dir, monkeypatch):
    """The controller's record of a run, and a stand-in for the nested make.

    The stand-in does what the playbook does in a rerun: every host of the
    run gets a fresh, clean mirror. `calls` records each nested make run.
    """
    directory = report_dir / "last-run"
    directory.mkdir()
    calls = []

    def run_make(args):
        calls.append(args)
        limit = next((arg for arg in args if arg.startswith("LIMIT=")), "LIMIT=localhost")
        for inventory_name in limit[len("LIMIT=") :].split(","):
            _mirror(directory, inventory_name)
        return 0

    monkeypatch.delenv("ANSIBLE_EXTRA", raising=False)
    monkeypatch.setattr(rerun_failed, "run_make", run_make)
    return {"directory": directory, "calls": calls}


class TestFleetRerun:
    """`--rerun` replays each host's failed roles on that host."""

    FLEET = str(rerun_failed.FLEET_INVENTORY)
    SEQUENCE = f"ANSIBLE_EXTRA={rerun_failed.RERUN_SEQUENCE_ARG}"

    def test_hosts_that_failed_the_same_roles_share_one_push_run(self, last_run, capsys):
        _own_report(
            last_run["directory"],
            "run.json",
            inventory=self.FLEET,
            hosts=["localhost", "outback", "media-vm", "windcharger"],
        )
        _mirror(last_run["directory"], "localhost")
        _mirror(last_run["directory"], "outback", [_failed("network_shares")])
        _mirror(
            last_run["directory"],
            "media-vm",
            [_failed("network_shares"), _failed("base")],
        )
        _mirror(last_run["directory"], "windcharger", [_failed("network_shares")])

        assert rerun_failed.main(["--rerun"]) == 0

        assert last_run["calls"] == [
            ["push", "LIMIT=outback,windcharger", "TAGS=network_shares", self.SEQUENCE],
            ["push", "LIMIT=media-vm", "TAGS=network_shares,base", self.SEQUENCE],
        ]
        assert (
            "Rerunning failed roles on outback, windcharger: network_shares"
            in capsys.readouterr().out
        )

    def test_clean_run_reruns_nothing_and_exits_zero(self, last_run, capsys):
        _own_report(
            last_run["directory"],
            "run.json",
            inventory=self.FLEET,
            hosts=["localhost", "outback"],
        )
        _mirror(last_run["directory"], "localhost")
        _mirror(last_run["directory"], "outback")

        assert rerun_failed.main(["--rerun"]) == 0

        assert last_run["calls"] == []
        assert "Nothing to rerun" in capsys.readouterr().out

    def test_host_without_a_report_is_not_rerun_and_fails_the_command(
        self, last_run, capsys
    ):
        _own_report(
            last_run["directory"],
            "run.json",
            inventory=self.FLEET,
            hosts=["outback", "media-vm"],
        )
        _mirror(last_run["directory"], "media-vm", [_failed("network_shares")])

        assert rerun_failed.main(["--rerun"]) == 1

        assert last_run["calls"] == [
            ["push", "LIMIT=media-vm", "TAGS=network_shares", self.SEQUENCE]
        ]
        assert "warning: outback: the last run left no report" in capsys.readouterr().err

    def test_rerun_that_left_its_host_untouched_fails(self, last_run, monkeypatch, capsys):
        """`--limit` naming a host the inventory no longer knows exits 0 untouched."""
        _own_report(last_run["directory"], "run.json", inventory=self.FLEET, hosts=["ghost"])
        _mirror(last_run["directory"], "ghost", [_failed("network_shares")])
        monkeypatch.setattr(rerun_failed, "run_make", lambda args: 0)

        assert rerun_failed.main(["--rerun"]) == 1

        assert "did not reach ghost" in capsys.readouterr().err

    def test_failed_rerun_still_runs_the_other_hosts_and_exits_nonzero(
        self, last_run, monkeypatch
    ):
        _own_report(
            last_run["directory"],
            "run.json",
            inventory=self.FLEET,
            hosts=["outback", "media-vm"],
        )
        _mirror(last_run["directory"], "outback", [_failed("base")])
        _mirror(last_run["directory"], "media-vm", [_failed("network_shares")])

        def run_make(args):
            last_run["calls"].append(args)
            return int("LIMIT=outback" in args)

        monkeypatch.setattr(rerun_failed, "run_make", run_make)

        assert rerun_failed.main(["--rerun"]) == 1

        assert [call[1] for call in last_run["calls"]] == [
            "LIMIT=outback",
            "LIMIT=media-vm",
        ]

    def test_single_host_configure_run_is_replayed_with_its_selection_context(
        self, last_run, monkeypatch
    ):
        inventory = str(rerun_failed.REPO_ROOT / "inventory" / "localhost.yml")
        _own_report(last_run["directory"], "run.json", inventory=inventory, hosts=["localhost"])
        _mirror(
            last_run["directory"],
            "localhost",
            [_failed("media")],
            profile="kde",
            display_manager="sddm",
            desktop_environment="kde",
        )
        monkeypatch.setattr(rerun_failed, "load_group_vars", lambda: {})
        monkeypatch.setenv("ANSIBLE_EXTRA", "--check")

        assert rerun_failed.main(["--rerun"]) == 0

        (args,) = last_run["calls"]
        assert args[:4] == [
            "configure",
            f"INVENTORY={inventory}",
            "LIMIT=localhost",
            "TAGS=media",
        ]
        argument, context = _restored(args[4])
        assert context == {
            "profile": "kde",
            "display_manager": "sddm",
            "desktop_environment": "kde",
        }
        assert args[4] == f"{self.SEQUENCE} {argument} --check"

    def test_single_host_run_of_another_host_restores_its_selection_context(
        self, last_run, monkeypatch
    ):
        """The restore is not tied to the host name `localhost`."""
        monkeypatch.setattr(rerun_failed, "load_group_vars", lambda: {})
        _own_report(last_run["directory"], "run.json", inventory="custom.yml", hosts=["desk"])
        context = {"profile": "kde", "desktop_environment": "kde"}
        _mirror(last_run["directory"], "desk", [_failed("media")], **context)

        assert rerun_failed.main(["--rerun"]) == 0

        (args,) = last_run["calls"]
        assert args[:4] == ["configure", "INVENTORY=custom.yml", "LIMIT=desk", "TAGS=media"]
        argument, restored = _restored(args[4])
        assert restored == context
        assert args[4] == f"{self.SEQUENCE} {argument}"

    def test_fleet_rerun_restores_each_hosts_selection_context(self, last_run, monkeypatch):
        """An overlay switched on with `-e laptop=true` comes back, host by host."""
        monkeypatch.setattr(rerun_failed, "load_group_vars", lambda: {})
        _own_report(
            last_run["directory"],
            "run.json",
            inventory=self.FLEET,
            hosts=["outback", "media-vm", "windcharger"],
        )
        for host in ("outback", "media-vm"):
            _mirror(last_run["directory"], host, [_failed("laptop")], laptop=True)
        _mirror(last_run["directory"], "windcharger", [_failed("laptop")])

        assert rerun_failed.main(["--rerun"]) == 0

        (argument,) = {
            argument
            for call in last_run["calls"]
            for argument in re.findall(r"-e @\S+", call[-1])
        }
        assert json.loads(Path(argument[4:]).read_text(encoding="utf-8")) == {"laptop": True}
        assert last_run["calls"] == [
            ["push", "LIMIT=outback,media-vm", "TAGS=laptop", f"{self.SEQUENCE} {argument}"],
            ["push", "LIMIT=windcharger", "TAGS=laptop", self.SEQUENCE],
        ]

    def test_hosts_needing_different_overrides_keep_their_own_files(self, tmp_path, monkeypatch):
        """In the temp-dir fallback each set of overrides survives until its run."""
        monkeypatch.setattr(rerun_failed, "load_group_vars", lambda: {})
        # A machine's group_vars/all/local.yml may set resilience_report_path;
        # without this the record below resolves on the real report dir.
        monkeypatch.setattr(rerun_failed, "GROUP_VARS_DIR", tmp_path / "no-group-vars")
        spacey = tmp_path / "run reports"
        record = spacey / rerun_failed.LAST_RUN_DIRNAME
        record.mkdir(parents=True)
        monkeypatch.setattr(rerun_failed, "DEFAULT_REPORT", spacey / "failures.json")
        _own_report(record, "run.json", inventory=self.FLEET, hosts=["outback", "media-vm"])
        _mirror(record, "outback", [_failed("laptop")], laptop=True)
        _mirror(record, "media-vm", [_failed("laptop")], user_environment=False)
        files_at_run_time = []

        def run_make(args):
            files_at_run_time.append(
                [Path(path).is_file() for path in re.findall(r"-e @(\S+)", " ".join(args))]
            )
            _mirror(record, args[1][len("LIMIT=") :], {})
            return 0

        monkeypatch.setattr(rerun_failed, "run_make", run_make)
        try:
            assert rerun_failed.main(["--rerun"]) == 0
        finally:
            for path in rerun_failed._fallback_extra_vars_paths():
                path.unlink()

        assert files_at_run_time == [[True], [True]]

    def test_env_override_is_not_answered_from_another_runs_record(
        self, last_run, monkeypatch, tmp_path
    ):
        """$RESILIENCE_FAILURES_PATH selects the report to rerun."""
        _own_report(last_run["directory"], "run.json", inventory=self.FLEET, hosts=["outback"])
        _mirror(last_run["directory"], "outback", [_failed("network_shares")])
        selected = tmp_path / "elsewhere" / "failures.json"
        selected.parent.mkdir()
        _own_report(selected.parent, "failures.json", [_failed("media")])
        monkeypatch.setenv(rerun_failed.ENV_REPORT_VAR, str(selected))

        assert rerun_failed.main(["--rerun"]) == 0

        assert last_run["calls"] == [["configure", "TAGS=media", "ANSIBLE_EXTRA="]]

    def test_env_override_inside_the_record_directory_keeps_the_fleet_rerun(
        self, report_dir, last_run, monkeypatch
    ):
        """Naming the usual location explicitly does not select another run."""
        monkeypatch.setenv(rerun_failed.ENV_REPORT_VAR, str(report_dir / "failures.json"))
        _own_report(last_run["directory"], "run.json", inventory=self.FLEET, hosts=["outback"])
        _mirror(last_run["directory"], "outback", [_failed("network_shares")])

        assert rerun_failed.main(["--rerun"]) == 0

        assert last_run["calls"] == [
            ["push", "LIMIT=outback", "TAGS=network_shares", self.SEQUENCE]
        ]

    def test_ansible_extra_reaches_each_fleet_rerun(self, last_run, monkeypatch):
        monkeypatch.setenv("ANSIBLE_EXTRA", "--check")
        _own_report(last_run["directory"], "run.json", inventory=self.FLEET, hosts=["outback"])
        _mirror(last_run["directory"], "outback", [_failed("network_shares")])

        assert rerun_failed.main(["--rerun"]) == 0

        assert last_run["calls"] == [
            ["push", "LIMIT=outback", "TAGS=network_shares", f"{self.SEQUENCE} --check"]
        ]

    def test_multi_host_run_through_another_inventory_replays_that_inventory(self, last_run):
        _own_report(
            last_run["directory"], "run.json", inventory="custom.yml", hosts=["desk", "rack"]
        )
        _mirror(last_run["directory"], "desk", [_failed("media")])
        _mirror(last_run["directory"], "rack", [_failed("media")])

        assert rerun_failed.main(["--rerun"]) == 0

        assert last_run["calls"] == [
            ["configure", "INVENTORY=custom.yml", "LIMIT=desk,rack", "TAGS=media", self.SEQUENCE]
        ]

    def test_without_a_record_this_machine_is_rerun_as_before(self, last_run):
        """An empty record (older playbook, or a run that never reached its
        pre_tasks): this machine's own report drives a plain configure run."""
        _own_report(last_run["directory"].parent, "failures.json", [_failed("media")])

        assert rerun_failed.main(["--rerun"]) == 0

        assert last_run["calls"] == [["configure", "TAGS=media", "ANSIBLE_EXTRA="]]
