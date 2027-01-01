"""The Windows VC++ Redistributable download must be private and verified.

The setup script downloads Microsoft's redistributable into a fixed name in the
shared temp directory and runs it with no integrity check. A local user who
plants a file at that path, or wins the race while the download is in flight,
gets their program run as the user who ran setup. The download now lands in a
private temporary directory, and the Authenticode signature of the downloaded
installer is checked (must be Valid and signed by Microsoft) before it runs.
"""
from __future__ import annotations

import ctypes
import importlib.util
import tempfile
import urllib.request
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


def load_setup():
    spec = importlib.util.spec_from_file_location(
        "setup_vcredist_verified", Path(__file__).parents[1] / "scripts" / "setup.py"
    )
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    return setup


@pytest.fixture
def windows_missing_vcredist(monkeypatch, tmp_path):
    setup = load_setup()
    monkeypatch.setattr(setup.sys, "platform", "win32")
    monkeypatch.delenv("OMNIVOICE_TORCH_VARIANT", raising=False)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    # First probe misses; the post-install probe succeeds.
    monkeypatch.setattr(ctypes, "WinDLL", Mock(side_effect=[OSError("missing"), object()]), raising=False)
    return setup, tmp_path


def test_download_lands_in_a_private_directory_and_verifies_signature(windows_missing_vcredist, monkeypatch):
    setup, tmp_path = windows_missing_vcredist
    download = Mock()
    process = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(urllib.request, "urlretrieve", download)
    monkeypatch.setattr(setup.subprocess, "run", process)
    monkeypatch.setattr(
        setup,
        "_powershell_authenticode",
        lambda path: ("Valid", "CN=Microsoft Corporation, O=Microsoft Corporation"),
    )

    setup._ensure_vcredist_windows()

    assert download.call_count == 1
    installer = download.call_args.args[1]
    assert installer != str(tmp_path / "vc_redist.x64.exe")
    assert Path(installer).parent.parent == tmp_path
    assert Path(installer).parent.name.startswith("voicestudio-vcredist-")
    assert process.call_count == 1
    assert process.call_args.args[0] == [installer, "/install", "/quiet", "/norestart"]
    # The private directory and the installer are gone after the run.
    assert not Path(installer).exists()
    assert not Path(installer).parent.exists()


def test_unverified_signature_refuses_to_run_the_installer(windows_missing_vcredist, monkeypatch, capsys):
    setup, _tmp_path = windows_missing_vcredist
    monkeypatch.setattr(urllib.request, "urlretrieve", Mock())
    process = Mock(side_effect=AssertionError("installer must not run"))
    monkeypatch.setattr(setup.subprocess, "run", process)
    monkeypatch.setattr(setup, "_powershell_authenticode", lambda path: ("NotSigned", ""))

    setup._ensure_vcredist_windows()

    process.assert_not_called()
    assert "signature" in capsys.readouterr().out.lower()


def test_signature_from_a_different_publisher_is_refused(windows_missing_vcredist, monkeypatch, capsys):
    setup, _tmp_path = windows_missing_vcredist
    monkeypatch.setattr(urllib.request, "urlretrieve", Mock())
    process = Mock(side_effect=AssertionError("installer must not run"))
    monkeypatch.setattr(setup.subprocess, "run", process)
    monkeypatch.setattr(
        setup, "_powershell_authenticode", lambda path: ("Valid", "CN=Someone Else, O=Evil Corp")
    )

    setup._ensure_vcredist_windows()

    process.assert_not_called()
    assert "signature" in capsys.readouterr().out.lower()


def test_missing_powershell_refuses_to_run_the_installer(windows_missing_vcredist, monkeypatch, capsys):
    setup, _tmp_path = windows_missing_vcredist
    monkeypatch.setattr(urllib.request, "urlretrieve", Mock())
    process = Mock(side_effect=AssertionError("installer must not run"))
    monkeypatch.setattr(setup.subprocess, "run", process)

    def no_powershell(path):
        raise OSError("powershell not found")

    monkeypatch.setattr(setup, "_powershell_authenticode", no_powershell)

    setup._ensure_vcredist_windows()

    process.assert_not_called()
    assert "signature" in capsys.readouterr().out.lower()


def test_a_download_failure_reports_and_cleans_up(windows_missing_vcredist, monkeypatch, capsys):
    setup, tmp_path = windows_missing_vcredist
    monkeypatch.setattr(
        urllib.request, "urlretrieve", Mock(side_effect=OSError("network down"))
    )
    setup._ensure_vcredist_windows()
    out = capsys.readouterr().out
    assert "auto-install failed" in out
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("voicestudio-vcredist-")]


def test_rocm_opt_in_still_refuses_without_downloading(windows_missing_vcredist, monkeypatch):
    setup, _tmp_path = windows_missing_vcredist
    monkeypatch.setenv("OMNIVOICE_TORCH_VARIANT", "rocm")
    download = Mock(side_effect=AssertionError("no download for ROCm"))
    monkeypatch.setattr(urllib.request, "urlretrieve", download)
    with pytest.raises(RuntimeError, match="manually"):
        setup._ensure_vcredist_windows()
    download.assert_not_called()


def test_powershell_signature_probe_parses_status_and_subject(windows_missing_vcredist, monkeypatch):
    setup, _tmp_path = windows_missing_vcredist
    installer = "C:/tmp/x/vc_redist.x64.exe"
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return CompletedProcess(
            args=cmd,
            returncode=0,
            stdout="Valid\nCN=Microsoft Corporation, O=Microsoft Corporation\n",
            stderr="",
        )

    monkeypatch.setattr(setup.subprocess, "run", fake_run)
    monkeypatch.setattr(setup.shutil, "which", lambda name: "powershell.exe")
    status, subject = setup._powershell_authenticode(installer)
    assert status == "Valid"
    assert "Microsoft Corporation" in subject
    assert calls[0][1]["env"]["VS_VCREDIST_INSTALLER"] == installer
    assert "Get-AuthenticodeSignature" in " ".join(calls[0][0])
