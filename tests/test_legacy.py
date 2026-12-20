"""Upgrading a clone from Harvey, Revora's old name, must never lose data.

Covers the file moves (revora/legacy.py), HARVEY_* settings, and the old
`harvey` command (the harvey/ package), including a clone that ran `git pull`
without reinstalling.
"""

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import harvey
import harvey.cli
import revora.legacy as legacy
from tests.test_dashboard_live_status import client, env  # noqa: F401  (fixtures)

ROOT = Path(__file__).resolve().parent.parent


def _harvey_install(root: Path, *, db=b"old db", local=b"product: old\n"):
    (root / "data").mkdir()
    (root / "data" / "harvey.db").write_bytes(db)
    (root / "data" / "harvey.log").write_text("log\n")
    (root / "harvey.local.yaml").write_bytes(local)


def _sellbird_install(root: Path, *, db=b"old db", local=b"product: old\n"):
    (root / "data").mkdir()
    (root / "data" / "sellbird.db").write_bytes(db)
    (root / "data" / "sellbird.log").write_text("log\n")
    (root / "sellbird.local.yaml").write_bytes(local)


# ── files ──


def test_moves_a_harvey_install_to_the_new_names(tmp_path):
    _harvey_install(tmp_path)
    (tmp_path / "data" / "harvey.db-wal").write_bytes(b"recent writes")

    notes = legacy.migrate_files(tmp_path)

    assert (tmp_path / "data" / "revora.db").read_bytes() == b"old db"
    assert (tmp_path / "data" / "revora.db-wal").read_bytes() == b"recent writes"
    assert (tmp_path / "data" / "revora.log").exists()
    assert (tmp_path / "revora.local.yaml").read_bytes() == b"product: old\n"
    assert not (tmp_path / "data" / "harvey.db").exists()
    assert "Moved data/harvey.db to data/revora.db." in notes


def test_nothing_to_do_says_nothing(tmp_path):
    assert legacy.migrate_files(tmp_path) == []


def test_moves_a_sellbird_install_to_revora_names(tmp_path):
    _sellbird_install(tmp_path)
    (tmp_path / "data" / "sellbird.db-wal").write_bytes(b"recent writes")

    notes = legacy.migrate_files(tmp_path)

    assert (tmp_path / "data" / "revora.db").read_bytes() == b"old db"
    assert (tmp_path / "data" / "revora.db-wal").read_bytes() == b"recent writes"
    assert (tmp_path / "data" / "revora.log").exists()
    assert (tmp_path / "revora.local.yaml").read_bytes() == b"product: old\n"
    assert not (tmp_path / "data" / "sellbird.db").exists()


def test_sellbird_files_are_not_overwritten_and_conflicts_are_reported(tmp_path):
    _sellbird_install(tmp_path, local=b"product: old\n")
    (tmp_path / "revora.local.yaml").write_text("product: new\n")

    notes = legacy.migrate_files(tmp_path)

    assert (tmp_path / "revora.local.yaml").read_text() == "product: new\n"
    assert (tmp_path / "sellbird.local.yaml").read_bytes() == b"product: old\n"
    assert any("Left sellbird.local.yaml alone" in note for note in notes)
    assert (tmp_path / "data" / "revora.db").exists()


def test_runs_once(tmp_path):
    _harvey_install(tmp_path)
    legacy.migrate_files(tmp_path)
    assert legacy.migrate_files(tmp_path) == []


def test_never_overwrites_a_file_under_the_new_name(tmp_path):
    _harvey_install(tmp_path)
    (tmp_path / "revora.local.yaml").write_text("product: new\n")

    notes = legacy.migrate_files(tmp_path)

    assert (tmp_path / "revora.local.yaml").read_text() == "product: new\n"
    assert (tmp_path / "harvey.local.yaml").read_bytes() == b"product: old\n"
    assert any("Left harvey.local.yaml alone" in n for n in notes)
    # The files without a conflict still move.
    assert (tmp_path / "data" / "revora.db").exists()


def test_waits_while_harvey_is_still_running(tmp_path, monkeypatch):
    _harvey_install(tmp_path)
    (tmp_path / "data" / "harvey.pid").write_text("4242")
    monkeypatch.setattr("revora.pidfile.pid_alive", lambda pid: pid == 4242)

    notes = legacy.migrate_files(tmp_path)

    assert notes == ["An older process is still running here (process 4242, "
                     "data/harvey.pid). Stop it, then run Revora again to move "
                     "its files."]
    assert (tmp_path / "data" / "harvey.db").exists()
    assert not (tmp_path / "data" / "revora.db").exists()


def test_clears_a_dead_harveys_pidfile(tmp_path, monkeypatch):
    _harvey_install(tmp_path)
    (tmp_path / "data" / "harvey.pid").write_text("4242")
    monkeypatch.setattr("revora.pidfile.pid_alive", lambda pid: False)

    legacy.migrate_files(tmp_path)

    assert not (tmp_path / "data" / "harvey.pid").exists()
    assert (tmp_path / "data" / "revora.db").exists()


# ── settings ──


def test_harvey_settings_fill_in_unset_revora_ones():
    env = {"HARVEY_HUMANIZER_SKILL": "/old/skill.md", "HARVEY_UID": "501",
           "REVORA_UID": "1000", "PATH": "/bin"}

    adopted = legacy.adopt_legacy_env(env)

    assert adopted == ["REVORA_HUMANIZER_SKILL"]
    assert env["REVORA_HUMANIZER_SKILL"] == "/old/skill.md"
    assert env["REVORA_UID"] == "1000"  # the new name always wins


def test_revora_settings_prefer_sellbird_over_harvey():
    env = {
        "HARVEY_UID": "501",
        "SELLBIRD_UID": "1000",
        "PATH": "/bin",
    }

    adopted = legacy.adopt_legacy_env(env)

    assert adopted == ["REVORA_UID"]
    assert env["REVORA_UID"] == "1000"


def test_harvey_setting_reaches_a_module_that_reads_it_at_import():
    code = "import revora.humanize as h; print(h.SKILL_PATH)"
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HARVEY_", "SELLBIRD_", "REVORA_"))}
    env["HARVEY_HUMANIZER_SKILL"] = "/old/skill.md"
    out = subprocess.run([sys.executable, "-c", code], env=env, cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout
    assert Path(out.strip()) == Path("/old/skill.md")  # Windows prints \old\skill.md


# ── the old command ──


def test_old_command_says_it_moved_then_runs_revora(monkeypatch, capsys):
    ran = []
    monkeypatch.setattr("revora.cli.main", lambda: ran.append(sys.argv[0]))
    monkeypatch.setattr(sys, "argv", ["harvey", "status"])

    harvey.cli.main()

    assert ran == ["revora"]
    assert "harvey command is now" in capsys.readouterr().err


def test_sellbird_command_says_it_moved_then_runs_revora(monkeypatch, capsys):
    from revora.compat import sellbird_main

    ran = []
    monkeypatch.setattr("revora.cli.main", lambda: ran.append(sys.argv[0]))
    monkeypatch.setattr(sys, "argv", ["sellbird", "status"])

    sellbird_main()

    assert ran == ["revora"]
    assert "sellbird command is now" in capsys.readouterr().err


def test_sellbird_submodules_alias_revora_modules():
    import revora.config
    import sellbird.config

    assert sellbird.config is revora.config


@pytest.mark.parametrize("module", ["harvey", "sellbird", "revora"])
def test_both_names_run_as_modules(module):
    result = subprocess.run([sys.executable, "-m", module, "--help"], cwd=ROOT,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "revora" in result.stdout
    assert ("command is now" in result.stderr) == (module != "revora")


def test_package_declares_both_commands():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert project["project"]["name"] == "revora"
    assert project["project"]["scripts"] == {
        "revora": "revora.cli:main",
        "sellbird": "revora.compat:sellbird_main",
        "harvey": "harvey.cli:main",
    }
    assert "harvey*" in project["tool"]["setuptools"]["packages"]["find"]["include"]


def test_old_files_stay_out_of_git():
    ignored = (ROOT / ".gitignore").read_text().splitlines()
    assert {
        "harvey.yaml", "harvey.local.yaml", "harvey.local.yaml.*", "sellbird.yaml",
        "sellbird.local.yaml", "sellbird.local.yaml.*", "sellbird.yaml.*", "data/", "*.db",
    } <= set(ignored)


# ── the dashboard says it once ──


def test_moving_files_leaves_the_dashboard_notice(tmp_path):
    _harvey_install(tmp_path)
    legacy.migrate_files(tmp_path)
    assert legacy.welcome_pending(tmp_path)
    legacy.dismiss_welcome(tmp_path)
    assert not legacy.welcome_pending(tmp_path)
    legacy.dismiss_welcome(tmp_path)  # twice is fine


def test_no_notice_when_nothing_moved(tmp_path):
    assert legacy.migrate_files(tmp_path) == []
    assert not legacy.welcome_pending(tmp_path)


def test_no_notice_when_every_file_was_left_alone(tmp_path):
    (tmp_path / "harvey.local.yaml").write_text("product: old\n")
    (tmp_path / "revora.local.yaml").write_text("product: new\n")
    legacy.migrate_files(tmp_path)
    assert not legacy.welcome_pending(tmp_path)


def test_the_dashboard_shows_the_notice_until_dismissed(client, tmp_path, monkeypatch):
    root = tmp_path / "install"
    root.mkdir()
    _harvey_install(root)
    legacy.migrate_files(root)
    monkeypatch.setattr(legacy, "PROJECT_ROOT", root)
    assert client.get("/api/rename-notice").json() == {"show": True}
    assert client.post("/api/rename-notice/dismiss").json()["success"]
    assert client.get("/api/rename-notice").json() == {"show": False}
