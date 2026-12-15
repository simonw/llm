import sys
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from llm import cli


@pytest.fixture
def runner():
    return CliRunner()


def test_install_invokes_pip_subprocess(runner):
    # https://github.com/simonw/llm/issues/1811
    # pip must not be run in-process (runpy.run_module) because pip mutates
    # global interpreter state and is not thread-safe. The install command
    # should invoke [sys.executable, "-m", "pip", "install", ...] instead.
    with patch("llm.cli.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0)
        with pytest.raises(SystemExit) as excinfo:
            cli.install.callback(
                packages=("llm-foo",),
                upgrade=False,
                editable=None,
                force_reinstall=False,
                no_cache_dir=False,
                pre=False,
            )
        mock_run.assert_called_once_with(
            [sys.executable, "-m", "pip", "install", "llm-foo"], check=False
        )
        assert excinfo.value.code == 0


def test_install_flags_forwarded(runner):
    with patch("llm.cli.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0)
        with pytest.raises(SystemExit):
            cli.install.callback(
                packages=("llm-foo", "llm-bar"),
                upgrade=True,
                editable=".",
                force_reinstall=True,
                no_cache_dir=True,
                pre=True,
            )
    args = mock_run.call_args[0][0]
    assert args[:3] == [sys.executable, "-m", "pip"]
    assert args[3] == "install"
    assert "--upgrade" in args
    assert "--editable" in args and "." in args
    assert "--force-reinstall" in args
    assert "--no-cache-dir" in args
    assert "--pre" in args
    assert "llm-foo" in args and "llm-bar" in args


def test_install_exit_code_propagates(runner):
    # A failing pip should make llm exit non-zero, not return cleanly.
    with patch("llm.cli.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=2)
        with pytest.raises(SystemExit) as excinfo:
            cli.install.callback(
                packages=("llm-foo",),
                upgrade=False,
                editable=None,
                force_reinstall=False,
                no_cache_dir=False,
                pre=False,
            )
        assert excinfo.value.code == 2


def test_uninstall_invokes_pip_subprocess(runner):
    with patch("llm.cli.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0)
        with pytest.raises(SystemExit):
            cli.uninstall.callback(packages=("llm-foo",), yes=True)
    args = mock_run.call_args[0][0]
    assert args[:3] == [sys.executable, "-m", "pip"]
    assert args[3:] == ["uninstall", "llm-foo", "-y"]


def test_uninstall_asks_without_yes(runner):
    with patch("llm.cli.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0)
        with pytest.raises(SystemExit):
            cli.uninstall.callback(packages=("llm-foo",), yes=False)
    args = mock_run.call_args[0][0]
    assert args == [sys.executable, "-m", "pip", "uninstall", "llm-foo"]


def test_pip_not_run_in_process(runner):
    # Guard against a regression to runpy.run_module("pip"): importing runpy
    # in llm.cli would be a smell, and calling run_module must never happen.
    with patch("llm.cli.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0)
        with patch("runpy.run_module") as mock_run_module, pytest.raises(SystemExit):
            cli.install.callback(
                packages=("llm-foo",),
                upgrade=False,
                editable=None,
                force_reinstall=False,
                no_cache_dir=False,
                pre=False,
            )
        mock_run_module.assert_not_called()


def _install_exit_code(packages, code):
    with patch("llm.cli.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=code)
        with pytest.raises(SystemExit) as excinfo:
            cli.install.callback(
                packages=packages,
                upgrade=True,
                editable=None,
                force_reinstall=False,
                no_cache_dir=False,
                pre=False,
            )
    return excinfo.value.code


@pytest.mark.parametrize(
    "spec",
    [
        "llm",
        "LLM",
        " llm ",
        "llm[extra]",
        "llm==0.36",
        "llm>=0.20,<1",
        "llm @ https://example.com/llm-0.36-py3-none-any.whl",
    ],
)
def test_is_llm_requirement_matches_llm_itself(spec):
    assert cli._is_llm_requirement(spec) is True


@pytest.mark.parametrize("spec", ["llm-echo", "llm-cmd", "llm_echo", "sqlite-utils"])
def test_is_llm_requirement_ignores_other_packages(spec):
    assert cli._is_llm_requirement(spec) is False


def test_self_install_failure_suggests_running_pip_outside_llm(capsys):
    # Even in a child process, Windows refuses to replace a .pyd the running
    # llm has mapped (WinError 5), so a failed self-upgrade has to point at the
    # command that runs without llm loaded.
    assert _install_exit_code(("llm",), 1) == 1
    err = capsys.readouterr().err
    assert "pip exited with code 1 while changing llm itself" in err
    assert "python -m pip install --upgrade llm" in err


def test_self_uninstall_failure_suggests_running_pip_outside_llm(capsys):
    with patch("llm.cli.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=1)
        with pytest.raises(SystemExit):
            cli.uninstall.callback(packages=("llm",), yes=True)
    err = capsys.readouterr().err
    assert "python -m pip uninstall llm -y" in err


def test_failure_of_another_package_prints_no_hint(capsys):
    assert _install_exit_code(("llm-echo",), 1) == 1
    assert capsys.readouterr().err == ""


def test_successful_self_install_prints_no_hint(capsys):
    assert _install_exit_code(("llm",), 0) == 0
    assert capsys.readouterr().err == ""
