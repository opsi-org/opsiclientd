# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from opsiclientd.impersonation import NetworkImpersonation


@pytest.fixture
def win32(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
	modules = SimpleNamespace(
		win32api=MagicMock(),
		win32con=SimpleNamespace(LOGON32_PROVIDER_DEFAULT=0, STARTF_USESTDHANDLES=0x100, SW_NORMAL=1),
		win32event=SimpleNamespace(INFINITE=-1, WAIT_TIMEOUT=258, WaitForSingleObject=MagicMock(return_value=0)),
		win32process=MagicMock(STARTF_USESHOWWINDOW=1, CREATE_NEW_CONSOLE=16),
		win32security=MagicMock(LOGON32_LOGON_NEW_CREDENTIALS=9),
	)
	modules.win32api.GetComputerName.return_value = "client"
	modules.win32process.CreateProcessAsUser.return_value = ("process", "thread", 4711, 1)
	modules.win32process.GetExitCodeProcess.return_value = 3
	for name, module in vars(modules).items():
		monkeypatch.setitem(sys.modules, name, module)
	return modules


def test_username_required() -> None:
	with pytest.raises(ValueError, match="No username"):
		NetworkImpersonation(username="", password="secret")


@pytest.mark.parametrize(("username", "domain"), [("DOMAIN\\pcpatch", "DOMAIN"), ("pcpatch", "CLIENT"), ("domain\\pcpatch", "DOMAIN")])
def test_start_and_end(win32: SimpleNamespace, username: str, domain: str) -> None:
	token = MagicMock()
	win32.win32security.LogonUser.return_value = token
	impersonation = NetworkImpersonation(username=username, password="secret")

	impersonation.start()
	win32.win32security.LogonUser.assert_called_once_with("pcpatch", domain, "secret", 9, 0)
	win32.win32security.ImpersonateLoggedOnUser.assert_called_once_with(token)
	with pytest.raises(RuntimeError, match="already started"):
		impersonation.start()

	impersonation.end()
	impersonation.end()
	win32.win32security.RevertToSelf.assert_called_once_with()
	token.Close.assert_called_once_with()


def test_failed_impersonation_closes_token(win32: SimpleNamespace) -> None:
	token = MagicMock()
	win32.win32security.LogonUser.return_value = token
	win32.win32security.ImpersonateLoggedOnUser.side_effect = RuntimeError("failed")

	with pytest.raises(RuntimeError, match="failed"):
		NetworkImpersonation(username="pcpatch", password="secret").start()
	token.Close.assert_called_once_with()


def test_run_command(win32: SimpleNamespace) -> None:
	impersonation = NetworkImpersonation(username="pcpatch", password="secret")
	with pytest.raises(RuntimeError, match="not started"):
		impersonation.run_command("cmd")

	impersonation.start()
	assert impersonation.run_command("opsi-script.exe", desktop="Default", timeout=2, environment={"A": "b"}) == 3

	args = win32.win32process.CreateProcessAsUser.call_args.args
	assert args[2] == "opsi-script.exe"
	assert args[7] == {"A": "b"}
	assert args[9].lpDesktop == "winsta0\\default"
	win32.win32event.WaitForSingleObject.assert_called_once_with("process", 2000)
	win32.win32api.CloseHandle.assert_any_call("process")
	win32.win32api.CloseHandle.assert_any_call("thread")


def test_run_command_timeout(win32: SimpleNamespace) -> None:
	win32.win32event.WaitForSingleObject.return_value = win32.win32event.WAIT_TIMEOUT
	impersonation = NetworkImpersonation(username="pcpatch", password="secret")
	impersonation.start()

	with pytest.raises(TimeoutError):
		impersonation.run_command("opsi-script.exe", timeout=1)
	win32.win32process.TerminateProcess.assert_called_once_with("process", 1)
	win32.win32api.CloseHandle.assert_any_call("process")
