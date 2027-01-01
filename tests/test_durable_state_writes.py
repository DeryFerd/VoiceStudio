"""The error journal and GPU self-test result files are written atomically.

Both files publish via a temp file + `os.replace`, but the temp file had a
fixed, predictable name (`.tmp`, or `<result>.<pid>.tmp`) and the data was
never flushed before the rename. The rename can then reach the disk before the
data does, so a power loss leaves the published file empty or torn. Write
through `tempfile.mkstemp` in the target directory and flush data and
directory entry with `core.durable_io`, as `core.prefs` already does.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess

import pytest

from core import durable_io, error_journal, gpu_self_test


@pytest.fixture
def journal_path(monkeypatch, tmp_path):
    path = tmp_path / "journal.jsonl"
    monkeypatch.setattr(error_journal, "JOURNAL_PATH", str(path))
    error_journal._entries.clear()
    yield path
    error_journal._entries.clear()


def test_error_journal_uses_a_unique_temp_name_and_flushes(journal_path, monkeypatch):
    flushed: list[int] = []
    replaced: list[str] = []
    real_replace = os.replace

    monkeypatch.setattr(durable_io, "flush_fd", lambda fd: flushed.append(fd))

    def recording_replace(src, dst):
        replaced.append(str(src))
        return real_replace(src, dst)

    monkeypatch.setattr(error_journal.os, "replace", recording_replace)
    error_journal.record(ValueError("disk went away"))

    assert replaced, "persistence should have renamed a temp file into place"
    tmp = replaced[-1]
    assert tmp != str(journal_path) + ".tmp"
    assert os.path.dirname(tmp) == os.path.dirname(str(journal_path))
    assert flushed, "the temp file must be flushed before the rename"
    assert not os.path.exists(tmp)
    with open(journal_path, encoding="utf-8") as f:
        assert "disk went away" in f.read()


def test_error_journal_persists_under_a_relative_default_dir(tmp_path, monkeypatch):
    """The temp file lands next to JOURNAL_PATH even when that has no dirname."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(error_journal, "JOURNAL_PATH", "journal.jsonl")
    error_journal._entries.clear()
    try:
        error_journal.record(ValueError("relative path"))
        assert (tmp_path / "journal.jsonl").exists()
    finally:
        error_journal._entries.clear()


def test_gpu_self_test_result_uses_a_unique_temp_name_and_flushes(monkeypatch, tmp_path):
    result_path = tmp_path / "gpu_self_test.json"
    monkeypatch.setattr(gpu_self_test, "RESULT_PATH", str(result_path))
    flushed: list[int] = []
    replaced: list[str] = []
    real_replace = os.replace

    monkeypatch.setattr(durable_io, "flush_fd", lambda fd: flushed.append(fd))

    def recording_replace(src, dst):
        replaced.append(str(src))
        return real_replace(src, dst)

    monkeypatch.setattr(gpu_self_test.os, "replace", recording_replace)
    gpu_self_test._remember("build-key", "passed")

    assert replaced, "the result should have been renamed into place"
    tmp = replaced[-1]
    assert tmp != f"{result_path}.{os.getpid()}.tmp"
    assert os.path.dirname(tmp) == os.path.dirname(str(result_path))
    assert flushed, "the temp file must be flushed before the rename"
    assert json.loads(result_path.read_text(encoding="utf-8")) == {
        "key": "build-key",
        "status": "passed",
    }
    assert gpu_self_test._remembered_pass("build-key")


def test_gpu_self_test_remember_cleans_up_when_the_replace_fails(monkeypatch, tmp_path):
    result_path = tmp_path / "gpu_self_test.json"
    monkeypatch.setattr(gpu_self_test, "RESULT_PATH", str(result_path))
    monkeypatch.setattr(
        gpu_self_test.os, "replace", lambda src, dst: (_ for _ in ()).throw(OSError("locked"))
    )
    gpu_self_test._remember("build-key", "passed")
    # No temp file is left behind, and the failure never raises.
    assert list(tmp_path.iterdir()) == []


def test_error_journal_still_never_raises_when_the_replace_fails(journal_path, monkeypatch):
    monkeypatch.setattr(
        error_journal.os, "replace", lambda src, dst: (_ for _ in ()).throw(OSError("locked"))
    )
    entry = error_journal.record(ValueError("still recorded"))
    assert entry["error_class"] == "UNKNOWN"
    # No temp file left behind either.
    leftovers = [p for p in journal_path.parent.iterdir() if p.name != "journal.jsonl"]
    assert leftovers == []
