# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest

from opsiclientd.Opsiclientd import Opsiclientd


@pytest.mark.parametrize(("windows", "enabled", "resume"), [(True, True, True), (True, False, False), (False, True, False)])
def test_startup_resumes_bitlocker_only_when_configured_on_windows(windows: bool, enabled: bool, resume: bool) -> None:
	ocd = Opsiclientd()
	with (
		patch("opsiclientd.Opsiclientd.ensure_not_already_running"),
		patch("opsiclientd.Opsiclientd.RUNNING_ON_WINDOWS", windows),
		patch("opsiclientd.Opsiclientd.config") as config,
		patch("opsiclientd.Opsiclientd.state") as state,
		patch.object(ocd, "resumeBitlocker") as resume_bitlocker,
	):
		config.get.return_value = enabled
		state.start.side_effect = KeyboardInterrupt
		startup = Mock()
		startup.attach_mock(config.readConfigFile, "read_config")
		startup.attach_mock(resume_bitlocker, "resume_bitlocker")
		with pytest.raises(KeyboardInterrupt):
			ocd._run()
		assert startup.mock_calls == [call.read_config()] + ([call.resume_bitlocker()] if resume else [])
		if resume:
			config.get.assert_called_once_with("global", "suspend_bitlocker_on_reboot")


@pytest.mark.windows
@pytest.mark.parametrize(("major", "minor", "supported"), [(10, 0, True), (6, 4, True), (6, 3, False)])
def test_resume_bitlocker_runs_only_on_supported_windows(major: int, minor: int, supported: bool) -> None:
	from opsiclientd.windows.opsiclientd import OpsiclientdNT

	ocd = OpsiclientdNT()
	with (
		patch("opsiclientd.windows.opsiclientd.sys.getwindowsversion", return_value=SimpleNamespace(major=major, minor=minor)),
		patch("opsiclientd.windows.opsiclientd.run_script") as run_script,
	):
		ocd.resumeBitlocker()
		if supported:
			run_script.assert_called_once_with(
				"try { Get-BitLockerVolume -ErrorAction Stop | Where-Object { $_.EncryptionPercentage -gt 0 }"
				" | Resume-BitLocker -ErrorAction Stop } catch { Write-Error $_; exit 1 }",
				interpreter="powershell",
				timeout=20,
			)
		else:
			run_script.assert_not_called()


@pytest.mark.windows
def test_resume_bitlocker_logs_command_failure_without_raising() -> None:
	from opsiclientd.windows.opsiclientd import OpsiclientdNT

	ocd = OpsiclientdNT()
	error = RuntimeError("resume failed")
	with (
		patch("opsiclientd.windows.opsiclientd.sys.getwindowsversion", return_value=SimpleNamespace(major=10, minor=0)),
		patch("opsiclientd.windows.opsiclientd.run_script", side_effect=error),
		patch("opsiclientd.windows.opsiclientd.logger") as logger,
	):
		ocd.resumeBitlocker()
		logger.exception.assert_called_once_with("Failed to resume bitlocker: %s", error)
