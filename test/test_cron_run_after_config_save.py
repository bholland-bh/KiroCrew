"""A cron run whose launch a config save by another process refused runs once more.

The Linux launcher pins ``config.json`` to the object the spawn's pre-spawn pass saw and
refuses when another object holds the name by then. The gateway's own saves are admitted
on its publication record; a save by another process (``kirocrew config set`` in a
terminal) is not, so a cron run whose pass and pin straddle that save was refused and the
run was lost. These tests pin that ``sandbox.refused_by_config_save`` recognises the
pin's own refusal of that save and nothing else, and that the cron runners start such a
run over exactly once.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from cron_script_helpers import (  # noqa: F401 -- the autouse fixtures register by import
    _cron_caller_is_named,
    _crons_dir_tracks_patched_home,
)
from test_sandbox_launcher_program import launch, payload, refusal

from kiro_crew import sandbox, sandbox_launcher_program
from kiro_crew.config import write_provenance as wp
from kiro_crew.cron_script import run_command_sandboxed, run_script_sandboxed
from kiro_crew.sandbox_aliases import _referent_identity

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux namespace launcher only")


@pytest.fixture
def _home(_floor_monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    home = tmp_path / "crew"
    home.mkdir()
    _floor_monkeypatch.setenv("KIROCREW_HOME", str(home))
    published: dict = {}
    _floor_monkeypatch.setattr(wp, "_PUBLISHED", published)
    (home / "config.json").write_text(json.dumps({"agent": {}}), encoding="utf-8")
    yield home
    for run in published.values():
        for _replaced, _ident, fds in run:
            for fd in fds:
                os.close(fd)


def _foreign_save(sealed: Path) -> None:
    """One save of *sealed* by another process: the bytes staged beside it, then renamed."""
    staged = sealed.with_name(sealed.name + ".terminal")
    staged.write_text(json.dumps({"agent": {"reasoning_effort": "low"}}), encoding="utf-8")
    os.replace(staged, sealed)


def _pin_refusal(tmp_path: Path, sealed: Path, change) -> str:  # noqa: ANN001
    """The launcher's own refusal when *change* lands between the pass and the seal of *sealed*."""
    info = os.lstat(sealed)
    carried = [
        info.st_dev,
        info.st_ino,
        int(stat.S_ISLNK(info.st_mode)),
        *_referent_identity(str(sealed), info),
    ]
    # Held open so the file the change puts at the name cannot be handed the original's
    # freed inode number, which would match the pass's identity and never refuse.
    with open(sealed, "rb"):
        change(sealed)
        record, nonce, names = wp.launcher_record()
        plan = payload(
            readonly_dirs=[str(sealed)],
            required_mask_targets=[str(sealed)],
            mask_occupants={str(sealed): carried},
            published_file_record={"record": record, "nonce": nonce, "names": list(names)},
        )
        reason = refusal(sandbox_launcher_program.seal_readonly, launch(tmp_path, plan))
    assert reason is not None and "DIFFERENT object" in reason
    return reason


def _link_to_a_copy(sealed: Path) -> None:
    copy = sealed.with_name("config.copy.json")
    copy.write_bytes(sealed.read_bytes())
    sealed.unlink()
    sealed.symlink_to(copy)


def test_the_pins_refusal_of_a_foreign_save_is_a_config_save(tmp_path: Path, _home: Path) -> None:
    sealed = _home / "config.json"
    seen = sandbox.published_config_files()
    reason = _pin_refusal(tmp_path, sealed, _foreign_save)
    assert sandbox.refused_by_config_save(reason, seen)


def test_a_file_replaced_by_a_link_is_not_a_config_save(tmp_path: Path, _home: Path) -> None:
    """A changed kind of entry refuses as before, with no second launch."""
    sealed = _home / "config.json"
    seen = sandbox.published_config_files()
    reason = _pin_refusal(tmp_path, sealed, _link_to_a_copy)
    assert not sandbox.refused_by_config_save(reason, seen)


def test_the_refusal_line_without_a_change_since_is_not_a_config_save(
    tmp_path: Path, _home: Path
) -> None:
    """A started child can print the line; it counts only when the file really changed."""
    reason = _pin_refusal(tmp_path, _home / "config.json", _foreign_save)
    assert not sandbox.refused_by_config_save(reason, sandbox.published_config_files())


def test_another_names_refusal_is_not_a_config_save(tmp_path: Path, _home: Path) -> None:
    other = _home / "denied_commands.json"
    other.write_text("{}", encoding="utf-8")
    seen = sandbox.published_config_files()
    reason = _pin_refusal(tmp_path, other, _foreign_save)
    with open(_home / "config.json", "rb"):
        _foreign_save(_home / "config.json")
        assert sandbox.published_config_files() != seen
        assert not sandbox.refused_by_config_save(reason, seen)


class _Launches:
    """``wrap_argv`` for the runners: a config save under the pin for the first *refused* calls.

    A refused call saves ``config.json`` from "another process" after the run took its
    snapshot, as a terminal ``config set`` landing in the window does, and returns a
    command that prints the launcher's own refusal and exits 1, as the launcher does
    before it runs anything. Every later call runs the command as given.
    """

    def __init__(self, tmp_path: Path, home: Path, refused: int) -> None:
        self.line = _pin_refusal(tmp_path, home / "config.json", _foreign_save)
        self.home = home
        self.refused = refused
        self.calls = 0

    def __call__(self, argv: list[str], **_kwargs: object) -> tuple[list[str], None]:
        self.calls += 1
        if self.calls > self.refused:
            return list(argv), None
        _foreign_save(self.home / "config.json")
        return [sys.executable, "-c", f"import sys; sys.exit({self.line!r})"], None


@pytest.fixture
def _script(_floor_monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    _floor_monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    crons = tmp_path / ".kirocrew" / "crons"
    crons.mkdir(parents=True)
    script = crons / "ping.py"
    script.write_text("def check(ctx):\n    return None\n", newline="\n", encoding="utf-8")
    return script


def _run_script(script: Path, tmp_path: Path) -> dict:
    # The config file the first launch met is held open for the run, so the saves cannot
    # hand a later file its inode number and make it read as unchanged.
    with (
        open(tmp_path / "crew" / "config.json", "rb"),
        patch("pathlib.Path.home", return_value=tmp_path),
    ):
        return run_script_sandboxed(f"{script}:check", "sj1", timeout=60)  # flake-ok: ceiling only


@pytest.mark.parametrize(
    ("refused", "launches", "status"),
    [(1, 2, "ok"), (2, 2, "error")],
    ids=["one-save-runs-again", "a-second-save-is-the-answer"],
)
def test_a_script_run_refused_by_a_config_save_runs_once_more(
    _floor_monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _home: Path,
    _script: Path,
    refused: int,
    launches: int,
    status: str,
) -> None:
    launcher = _Launches(tmp_path, _home, refused)
    _floor_monkeypatch.setattr("kiro_crew.cron_script.wrap_argv", launcher)

    result = _run_script(_script, tmp_path)

    assert launcher.calls == launches
    assert result["status"] == status, result
    assert "_config_save_refused" not in result


def test_a_refusal_with_no_config_save_does_not_run_again(
    _floor_monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _home: Path, _script: Path
) -> None:
    """The refusal line alone, with ``config.json`` unchanged, is the run's answer."""
    line = _pin_refusal(tmp_path, _home / "config.json", _foreign_save)
    calls: list[int] = []

    def _refuses(argv: list[str], **_kwargs: object) -> tuple[list[str], None]:
        calls.append(1)
        return [sys.executable, "-c", f"import sys; sys.exit({line!r})"], None

    _floor_monkeypatch.setattr("kiro_crew.cron_script.wrap_argv", _refuses)

    result = _run_script(_script, tmp_path)

    assert len(calls) == 1
    assert result["status"] == "error"


def test_a_command_run_refused_by_a_config_save_runs_once_more(
    _floor_monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _home: Path
) -> None:
    launcher = _Launches(tmp_path, _home, 1)
    _floor_monkeypatch.setattr("kiro_crew.cron_script.wrap_argv", launcher)
    # The shell probe launches through ``wrap_argv`` too; only the command's launch counts.
    _floor_monkeypatch.setattr(
        "kiro_crew.cron_script._resolve_command_shell", lambda: shutil.which("sh")
    )

    with open(_home / "config.json", "rb"):
        result = run_command_sandboxed(
            "echo ran", timeout=60, job_id="cj1"  # flake-ok: ceiling only
        )

    assert launcher.calls == 2
    assert result["status"] == "ok", result
    assert result["output"].strip() == "ran"
