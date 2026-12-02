# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Access to network resources with the credentials of another user on Windows.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opsi.logging import get_logger

if TYPE_CHECKING:
	from collections.abc import Mapping

logger = get_logger()


class NetworkImpersonation:
	"""
	Impersonates a user with the logon type NEW_CREDENTIALS.

	The calling thread keeps its local identity but uses the given credentials for network connections.
	The win32 modules are imported when needed, so this module can be imported on any platform.
	"""

	def __init__(self, username: str, password: str) -> None:
		if not username:
			raise ValueError("No username given")
		self._domain = ""
		self._username = username
		if "\\" in username:
			self._domain = username.split("\\")[0]
			self._username = username.split("\\")[-1]
		self._password = password
		self._token: Any = None

	def start(self) -> None:
		import win32api
		import win32con
		import win32security

		if self._token is not None:
			raise RuntimeError("Impersonation already started")

		domain = (self._domain or win32api.GetComputerName()).upper()
		logger.debug("Logon user: '%s\\%s'", domain, self._username)
		self._token = win32security.LogonUser(
			self._username,
			domain,
			self._password,
			win32security.LOGON32_LOGON_NEW_CREDENTIALS,
			win32con.LOGON32_PROVIDER_DEFAULT,
		)
		try:
			win32security.ImpersonateLoggedOnUser(self._token)  # ty: ignore[invalid-argument-type]
		except Exception:
			self.end()
			raise
		logger.debug("User impersonated")

	def run_command(
		self, command: str, *, desktop: str = "default", timeout: float = 0, environment: Mapping[str, str] | None = None
	) -> int:
		"""
		Run a command on a desktop using the network credentials and wait for it to end.

		A timeout of 0 means to wait without limit.
		Returns the exit code of the command.
		"""
		import win32api
		import win32con
		import win32event
		import win32process

		if self._token is None:
			raise RuntimeError("Impersonation not started")

		if not desktop:
			desktop = "default"
		if "\\" not in desktop:
			desktop = f"winsta0\\{desktop}"

		startup_info = win32process.STARTUPINFO()
		startup_info.dwFlags = win32process.STARTF_USESHOWWINDOW | win32con.STARTF_USESTDHANDLES
		startup_info.wShowWindow = win32con.SW_NORMAL
		startup_info.lpDesktop = desktop.lower()

		logger.notice(
			"Running command '%s' on desktop '%s', using network credentials of user '%s'", command, startup_info.lpDesktop, self._username
		)
		creation_flags = win32process.CREATE_NEW_CONSOLE
		# The stubs do not allow None for the optional arguments
		process, thread, process_id, _ = win32process.CreateProcessAsUser(
			self._token,
			None,  # ty: ignore[invalid-argument-type]
			command,
			None,  # ty: ignore[invalid-argument-type]
			None,  # ty: ignore[invalid-argument-type]
			0,
			creation_flags,
			environment,
			None,  # ty: ignore[invalid-argument-type]
			startup_info,
		)
		try:
			logger.info("Process started, pid: %s, waiting for process ending (timeout: %s seconds)", process_id, timeout)
			wait_milliseconds = int(timeout * 1000) if timeout > 0 else win32event.INFINITE
			if win32event.WaitForSingleObject(process, wait_milliseconds) == win32event.WAIT_TIMEOUT:
				win32process.TerminateProcess(process, 1)
				raise TimeoutError(f"Timed out after {timeout} seconds while waiting for process {process_id}")

			exit_code = win32process.GetExitCodeProcess(process)
			logger.notice("Process %s ended with exit code %s", process_id, exit_code)
			return exit_code
		finally:
			win32api.CloseHandle(thread)
			win32api.CloseHandle(process)

	def end(self) -> None:
		"""
		End the impersonation of the calling thread.
		"""
		if self._token is None:
			return

		import win32security

		token, self._token = self._token, None
		try:
			win32security.RevertToSelf()
		except Exception as err:
			logger.debug("Failed to revert to self: %s", err)
		try:
			token.Close()
		except Exception as err:
			logger.debug("Failed to close user token: %s", err)
