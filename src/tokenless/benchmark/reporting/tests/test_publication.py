# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""Exercise report publication with real files and targeted replacement failures."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from reportgen.__main__ import main

SCRIPT = Path(__file__).resolve().parents[1] / "generate_report.py"
FIRST = "tokenless-report_zh.md"
SECOND = "comparison-report_zh.md"
OLD = b"prior report\r\n"


@pytest.fixture
def cli(tmp_path):
    source = tmp_path / "input.json"
    measurement = {"raw_tokens": 100, "compressed_tokens": 40, "savings_pct": 60.0}
    source.write_text(
        json.dumps({"canonical": {"response": measurement}, "stacking": {}, "rtk": {}}),
        encoding="utf-8",
    )
    return ["--l1", str(source), "--out", str(tmp_path)]


@pytest.mark.parametrize("existing", [False, True])
def test_invalid_second_destination_leaves_first_alone(tmp_path, cli, existing):
    first = tmp_path / FIRST
    if existing:
        first.write_bytes(OLD)
    (tmp_path / SECOND).mkdir()
    before = set(tmp_path.iterdir())
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *cli],
        timeout=10,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 2
    assert result.stderr and os.fsencode(tmp_path) not in result.stderr
    assert set(tmp_path.iterdir()) == before
    if existing:
        assert first.read_bytes() == OLD


def fail_publication(monkeypatch, second, *, fail_restore=False):
    replace = os.replace

    def inject(source, target):
        if target == second or (fail_restore and Path(source).name == FIRST):
            raise OSError("simulated replace error")
        replace(source, target)

    monkeypatch.setattr(os, "replace", inject)


@pytest.mark.parametrize("existing", [False, True])
def test_second_replace_error_undoes_first(tmp_path, cli, monkeypatch, existing):
    first, second = tmp_path / FIRST, tmp_path / SECOND
    if existing:
        first.write_bytes(OLD)
    second.write_bytes(b"prior comparison")
    before = set(tmp_path.iterdir())
    fail_publication(monkeypatch, second)
    assert main(cli) == 2
    assert set(tmp_path.iterdir()) == before
    if existing:
        assert first.read_bytes() == OLD
    assert second.read_bytes() == b"prior comparison"


def test_failed_restore_keeps_each_copy(tmp_path, cli, monkeypatch, capsys):
    first = tmp_path / FIRST

    def no_links(*args, **kwargs):
        raise OSError("hard links unavailable")

    monkeypatch.setattr(os, "link", no_links)
    fail_publication(monkeypatch, tmp_path / SECOND, fail_restore=True)
    for original in (OLD, b"second attempt"):
        first.write_bytes(original)
        assert main(cli) == 2
        error = capsys.readouterr().err
        assert ".report-recovery-" in error and str(tmp_path) not in error
    assert sorted(p.read_bytes() for p in tmp_path.glob(f".report-recovery-*/{FIRST}")) == [
        OLD,
        b"second attempt",
    ]


def test_other_writer_cannot_publish_between_replace_and_rollback(tmp_path, cli, monkeypatch):
    first, second = tmp_path / FIRST, tmp_path / SECOND
    first.write_bytes(OLD)
    replace = os.replace
    contender = []

    def fail_second(source, target):
        if target == second:
            other = subprocess.run(
                [sys.executable, str(SCRIPT), *cli], timeout=10, capture_output=True, check=False
            )
            contender.append(other.returncode)
            raise OSError("simulated second replace error")
        replace(source, target)

    monkeypatch.setattr(os, "replace", fail_second)
    assert main(cli) == 2
    assert contender == [2]
    assert first.read_bytes() == OLD
    assert not second.exists()


def test_existing_lock_name_is_never_overwritten(tmp_path, cli):
    path = tmp_path / ".reportgen.lock"
    path.write_bytes(b"unrelated")
    assert main(cli) == 2
    assert path.read_bytes() == b"unrelated"
    assert not (tmp_path / FIRST).exists()
    assert not (tmp_path / SECOND).exists()


def test_failed_publish_restores_the_link_itself(tmp_path, cli, monkeypatch):
    first = tmp_path / FIRST
    original = tmp_path / "original"
    original.write_bytes(OLD)
    try:
        first.symlink_to(original.name)
    except OSError as error:
        pytest.skip(f"symlinks unavailable: {error}")
    fail_publication(monkeypatch, tmp_path / SECOND)
    assert main(cli) == 2
    assert first.is_symlink() and first.readlink() == Path(original.name)
    assert original.read_bytes() == OLD


def test_writers_release_the_directory_for_reuse(tmp_path, cli):
    assert main(cli) == 0
    expected = {p: p.read_bytes() for p in tmp_path.iterdir()}
    assert set(expected) == {tmp_path / FIRST, tmp_path / SECOND, tmp_path / "input.json"}
    (tmp_path / FIRST).write_bytes(OLD)
    assert main(cli) == 0
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == expected
