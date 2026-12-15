"""``python -m kirocrew_channel_slack`` runs the bundled Rust build when one ships."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from kirocrew_channel_slack import __main__ as launcher


def _binary(tmp_path: Path, mode: int = 0o755) -> Path:
    path = tmp_path / "kirocrew-channel-slack"
    path.write_bytes(b"#!/bin/sh\n")
    path.chmod(mode)
    return path


@pytest.mark.skipif(os.name != "posix", reason="the Rust build ships on POSIX wheels only")
class TestBundledBinary:
    def test_an_executable_bundled_build_is_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(launcher, "BUNDLED_BINARY", _binary(tmp_path))
        monkeypatch.delenv("CHANNEL_SLACK_PYTHON", raising=False)
        assert launcher.bundled_binary() == tmp_path / "kirocrew-channel-slack"

    def test_no_bundled_build_runs_python(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(launcher, "BUNDLED_BINARY", tmp_path / "absent")
        assert launcher.bundled_binary() is None

    def test_a_build_that_is_not_executable_runs_python(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(launcher, "BUNDLED_BINARY", _binary(tmp_path, 0o644))
        assert launcher.bundled_binary() is None

    def test_the_owner_can_ask_for_python(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(launcher, "BUNDLED_BINARY", _binary(tmp_path))
        monkeypatch.setenv("CHANNEL_SLACK_PYTHON", "1")
        assert launcher.bundled_binary() is None
