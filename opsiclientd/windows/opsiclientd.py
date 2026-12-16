# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
opsiclientd.windows.opsiclientd
"""

from __future__ import annotations

import glob
import os
import random
import string
import sys
import threading
import time
import winreg
from enum import StrEnum
from typing import Any

import psutil
import pywintypes
import win32api
import win32con
import win32net
import win32netcon
import win32security
from opsi.logging import get_logger, secret_filter
from opsi.opsi.service.model.type import to_bool
from opsi.process import run_command, run_script
from opsi.system import power
from opsi.system.session import WindowsDisplaySessionProtocol, get_display_sessions, lock_session

from opsiclientd import config
from opsiclientd.Config import OPSI_SETUP_USER_NAME
from opsiclientd.ControlPipe import JSONRPC20Response, JSONRPCResponse
from opsiclientd.Opsiclientd import Opsiclientd
from opsiclientd.utils import get_registry_value, set_registry_value

if os.name != "nt":
	WindowsError = RuntimeError


logger = get_logger()


def _log_registry_key_recursively(root_key: Any, sub_key: str, *, max_depth: int = 0, depth: int = 0) -> None:
	import win32process

	access = winreg.KEY_READ  # ty: ignore[missing-attribute]
	if win32process.IsWow64Process():
		access |= winreg.KEY_WOW64_64KEY  # ty: ignore[missing-attribute]

	try:
		with winreg.OpenKeyEx(root_key, sub_key, 0, access) as key:  # ty: ignore[missing-attribute]
			logger.info("%sRegistry key: %s", "  " * depth, sub_key)

			for value_index in range(winreg.QueryInfoKey(key)[1]):  # ty: ignore[missing-attribute]
				value_name, value, value_type = winreg.EnumValue(key, value_index)  # ty: ignore[missing-attribute]
				logger.info("%sRegistry value: %s=%r (type=%s)", "  " * (depth + 1), value_name or "(Default)", value, value_type)

			for key_index in range(winreg.QueryInfoKey(key)[0]):  # ty: ignore[missing-attribute]
				child_key = f"{sub_key}\\{winreg.EnumKey(key, key_index)}"  # ty: ignore[missing-attribute]
				if max_depth == 0 or depth < max_depth:
					_log_registry_key_recursively(root_key, child_key, max_depth=max_depth, depth=depth + 1)
	except Exception as err:
		logger.info("%sFailed to read registry key %s: %s", "  " * depth, sub_key, err)


def opsiclientd_factory() -> OpsiclientdNT:
	windowsVersion = sys.getwindowsversion()  # ty: ignore[missing-attribute]
	if windowsVersion.major == 5:  # NT5: XP
		return OpsiclientdNT5()
	if windowsVersion.major >= 6:  # NT6: Vista / Windows7 and later
		return OpsiclientdNT6()
	raise RuntimeError(f"Windows version {windowsVersion} not supported")


class OpsiclientdNT(Opsiclientd):
	def __init__(self) -> None:
		Opsiclientd.__init__(self)
		self._ms_update_installer = None

	def sendSAS(self) -> None:
		logger.info("Sending SAS")
		from ctypes import windll  # ty: ignore[missing-module-member]

		windll.sas.SendSAS(0)

	def suspendBitlocker(self) -> None:
		logger.notice("Suspending bitlocker for one reboot if active")
		try:
			run_script(
				"foreach($v in Get-BitLockerVolume) {if ($v.EncryptionPercentage -gt 0) {$v | Suspend-BitLocker -RebootCount 1}}",
				interpreter="powershell",
				timeout=20,
			)
		except Exception as err:
			logger.exception("Failed to suspend bitlocker: %s", err)

	def resumeBitlocker(self) -> None:
		"""Resume BitLocker protection on encrypted volumes."""
		if sys.platform != "win32":
			return
		windowsVersion = sys.getwindowsversion()
		if not ((windowsVersion.major == 6 and windowsVersion.minor >= 4) or windowsVersion.major > 6):
			return
		logger.notice("Resuming bitlocker protection on encrypted volumes")
		try:
			run_script(
				"try { Get-BitLockerVolume -ErrorAction Stop | Where-Object { $_.EncryptionPercentage -gt 0 }"
				" | Resume-BitLocker -ErrorAction Stop } catch { Write-Error $_; exit 1 }",
				interpreter="powershell",
				timeout=20,
			)
		except Exception as err:
			logger.exception("Failed to resume bitlocker: %s", err)

	def rebootMachine(self, waitSeconds: int = 3) -> None:
		if sys.platform != "win32":
			return
		if config.get("global", "suspend_bitlocker_on_reboot"):
			windowsVersion = sys.getwindowsversion()
			if (windowsVersion.major == 6 and windowsVersion.minor >= 4) or windowsVersion.major > 6:  # Win10 and later
				self.suspendBitlocker()
		super().rebootMachine(waitSeconds)

	def clearRebootRequest(self) -> None:
		set_registry_value("SOFTWARE\\opsi.org\\winst", "RebootRequested", 0, registry_view=32)

	def clearShutdownRequest(self) -> None:
		set_registry_value("SOFTWARE\\opsi.org\\winst", "ShutdownRequested", 0, registry_view=32)

	def isRebootRequested(self) -> bool:
		try:
			rebootRequested = int(get_registry_value("SOFTWARE\\opsi.org\\winst", "RebootRequested", registry_view=32))
		except Exception as error:
			logger.warning("Failed to get RebootRequested from registry: %s", error)
			rebootRequested = 0

		logger.notice("Reboot request in Registry: %s", rebootRequested)
		if rebootRequested == 2:
			# Logout
			logger.info("Logout requested")
			self.clearRebootRequest()
			return False

		return to_bool(rebootRequested)

	def isShutdownRequested(self) -> bool:
		try:
			shutdownRequested = int(get_registry_value("SOFTWARE\\opsi.org\\winst", "ShutdownRequested", registry_view=32))
		except Exception as err:
			logger.info("Failed to get shutdownRequested from registry: %s", err)
			shutdownRequested = 0

		logger.notice("Shutdown request in Registry: %s", shutdownRequested)
		return to_bool(shutdownRequested)

	def isWindowsRebootPending(self) -> bool:
		if sys.platform != "win32":
			return False

		import winreg

		import win32process

		class CheckType(StrEnum):
			KEY_EXISTS = "key_exists"
			ANY_SUB_KEY_EXISTS = "any_sub_key_exists"
			VALUE_EXISTS = "value_exists"
			VALUE_NOT_ZERO = "value_not_zero"

		checks = (
			(
				r"SOFTWARE\Microsoft\Updates",
				"UpdateExeVolatile",
				CheckType.VALUE_NOT_ZERO,
			),
			(
				r"SYSTEM\CurrentControlSet\Control\Session Manager",
				"PendingFileRenameOperations",
				CheckType.VALUE_EXISTS,
			),
			(
				r"SYSTEM\CurrentControlSet\Control\Session Manager",
				"PendingFileRenameOperations2",
				CheckType.VALUE_EXISTS,
			),
			(
				r"SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired",
				None,
				CheckType.KEY_EXISTS,
			),
			(
				r"SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Services\Pending",
				None,
				CheckType.ANY_SUB_KEY_EXISTS,
			),
			(
				r"SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\PostRebootReporting",
				None,
				CheckType.KEY_EXISTS,
			),
			(
				r"SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce",
				"DVDRebootSignal",
				CheckType.VALUE_EXISTS,
			),
			(
				r"SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending",
				None,
				CheckType.KEY_EXISTS,
			),
			(
				r"SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootInProgress",
				None,
				CheckType.KEY_EXISTS,
			),
			(
				r"SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\PackagesPending",
				None,
				CheckType.KEY_EXISTS,
			),
			(
				r"SOFTWARE\Microsoft\ServerManager\CurrentRebootAttempts",
				None,
				CheckType.KEY_EXISTS,
			),
			(
				r"SYSTEM\CurrentControlSet\Services\Netlogon",
				"JoinDomain",
				CheckType.VALUE_EXISTS,
			),
			(
				r"SYSTEM\CurrentControlSet\Services\Netlogon",
				"AvoidSpnSet",
				CheckType.VALUE_EXISTS,
			),
		)

		is_windows_reboot_pending = False

		access = winreg.KEY_READ
		if win32process.IsWow64Process():
			access |= winreg.KEY_WOW64_64KEY

		for sub_key, value_name, check in checks:
			reboot_check_result = False
			key_exists = False
			value_exists = False
			any_sub_key_exists = False
			reg_value = None
			try:
				with winreg.OpenKeyEx(winreg.HKEY_LOCAL_MACHINE, sub_key, 0, access) as key:
					key_exists = True
					if check == CheckType.ANY_SUB_KEY_EXISTS:
						number_of_sub_keys = winreg.QueryInfoKey(key)[0]
						any_sub_key_exists = number_of_sub_keys > 0
					if value_name:
						reg_value, _value_type = winreg.QueryValueEx(key, value_name)
						value_exists = True
			except Exception:
				pass

			if check == CheckType.KEY_EXISTS:
				reboot_check_result = key_exists
			elif check == CheckType.VALUE_EXISTS:
				reboot_check_result = value_exists
			elif check == CheckType.VALUE_NOT_ZERO:
				reboot_check_result = reg_value != 0
			elif check == CheckType.ANY_SUB_KEY_EXISTS:
				reboot_check_result = any_sub_key_exists

			if reboot_check_result:
				is_windows_reboot_pending = True

			logger.info(
				"Reboot check %r - %r - %r: key_exists=%r, value_exists=%r, value=%r, result=%r",
				sub_key,
				value_name,
				check.value,
				key_exists,
				value_exists,
				reg_value,
				reboot_check_result,
			)
		return is_windows_reboot_pending

	def isWindowsInstallerBusy(self) -> bool:

		# since win11: ms_update_installer.isBusy is always False when TrustedInstaller is running, so we check the service instead
		trusted_installer_running = False
		for p in psutil.process_iter():
			try:
				if "trustedinstaller" in p.name().lower():
					trusted_installer_running = True
					break
			except (psutil.NoSuchProcess, psutil.AccessDenied):
				pass  # process terminated or access denied, ignore

		logger.info("TrustedInstaller process running: %s", trusted_installer_running)

		_log_registry_key_recursively(
			winreg.HKEY_LOCAL_MACHINE,  # ty: ignore[missing-attribute]
			r"SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing",
			max_depth=1,
		)
		_log_registry_key_recursively(
			winreg.HKEY_LOCAL_MACHINE,  # ty: ignore[missing-attribute]
			r"SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update",
			max_depth=1,
		)

		if not trusted_installer_running:
			return False

		key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\Interface"
		try:
			val = get_registry_value(key, "ServicingInProgress")
			logger.info("Registry value %s\\%s: %s", key, "ServicingInProgress", val)
			return bool(int(val))
		except Exception as err:
			logger.info("Failed to read registry value %s %s: %s", key, "ServicingInProgress", err)
		return False

	def loginUser(self, domain: str, username: str, password: str) -> bool:
		secret_filter.add_secrets(password)
		assert self._controlPipe
		for session in get_display_sessions():
			if session.windows_protocol == WindowsDisplaySessionProtocol.CONSOLE and session.user:
				desktop = self.getCurrentActiveDesktopName(session.id)
				if desktop and desktop.lower() != "winlogon":
					lock_session(session.id)
				break

		for seconds in range(20):
			cpc = self._controlPipe.credentialProviderConnected(login_capable=True)
			logger.debug("Login capable opsi credential provider connected: %s", cpc)
			if cpc:
				break
			if seconds > 3:
				self.sendSAS()
			time.sleep(1.0)
		if not self._controlPipe.credentialProviderConnected(login_capable=True):
			raise RuntimeError("No login capable opsi credential provider connected")

		logger.info("Login capable opsi credential provider connected, calling loginUser (domain=%r, username=%r)", domain, username)
		for response in self._controlPipe.executeRpc("loginUser", [domain, username, password], timeout=30):
			logger.debug("loginUser response: %r", response)
			if isinstance(response, (JSONRPCResponse, JSONRPC20Response)) and response.result:
				return True
			raise RuntimeError(f"opsi credential provider failed to login user '{username}': {getattr(response, 'error', '')}")
		return False

	def cleanup_opsi_setup_user(self, keep_sid: str | None = None) -> None:
		keep_profile = None
		modified = True
		while modified:
			modified = False
			# We need to start over iterating after key change
			with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList") as key:  # ty: ignore[missing-attribute]
				for idx in range(1024):
					try:
						profile_key = winreg.EnumKey(key, idx)  # ty: ignore[missing-attribute]
						logger.debug("Processing profile key %r", profile_key)
					except WindowsError as err:
						if err.errno == 22:  # ty: ignore[missing-attribute]
							logger.debug("No more subkeys")
							break
						logger.debug(err)

					sid = profile_key.replace(".bak", "")

					try:
						with winreg.OpenKey(key, profile_key) as subkey:  # ty: ignore[missing-attribute]
							profile_path = winreg.QueryValueEx(subkey, "ProfileImagePath")[0]  # ty: ignore[missing-attribute]
							if keep_sid and sid == keep_sid:
								keep_profile = profile_path
								continue
					except FileNotFoundError as err:
						logger.debug("Failed to read ProfileImagePath for SID %r: %s", sid, err)
						continue

					username = profile_path.split("\\")[-1].split(".")[0]
					if not username.startswith(OPSI_SETUP_USER_NAME):
						continue

					try:
						win32security.ConvertStringSidToSid(sid)
					except pywintypes.error:
						logger.debug("Not a valid SID %r", sid)
						continue

					try:
						win32api.RegUnLoadKey(win32con.HKEY_USERS, profile_key)  # ty: ignore[invalid-argument-type]
					except pywintypes.error as err:
						logger.debug(err)

					exists = False
					try:
						win32security.LookupAccountSid(None, win32security.ConvertStringSidToSid(sid))
						exists = True
					except pywintypes.error as err:
						logger.debug(err)

					if exists:
						logger.info("Deleting user %r, sid %r", username, sid)
						proc = run_script(
							f"Remove-LocalUser -SID (New-Object 'Security.Principal.SecurityIdentifier' \"{sid}\") -Verbose",
							interpreter="powershell",
							timeout=30,
							success_exit_codes=None,
						)
						out = proc.get_output_text()
						if proc.exit_code == 0:
							modified = True
						else:
							logger.warning("Failed to delete user %r (exitcode %d): %s", username, proc.exit_code, out)
							try:
								logger.info("Deleting user %r via windows api", username)
								win32net.NetUserDel(None, username)  # ty: ignore[invalid-argument-type]
							except Exception as err:
								logger.warning("Failed to delete user %r via windows api: %s", username, err)

					else:
						logger.info("User %r, sid %r does not exist, deleting key", username, sid)
						try:
							winreg.DeleteKey(key, profile_key)  # ty: ignore[missing-attribute]
							modified = True
						except OSError as err:
							logger.debug(err)

					try:
						winreg.DeleteKey(winreg.HKEY_USERS, sid)  # ty: ignore[missing-attribute]
					except OSError as err:
						logger.debug(err)
					if modified:
						# Restart iteration
						break

		# takeown parameter /d is localized 😠
		res = run_script("choice <nul 2>nul", success_exit_codes=None, interpreter="cmd")
		yes = res.get_output_text().strip().split(",")[0].lstrip("[").strip()
		for pdir in glob.glob(f"c:\\users\\{OPSI_SETUP_USER_NAME}*"):
			if keep_profile and keep_profile.lower() == pdir.lower():
				continue
			logger.info("Deleting user dir '%s'", pdir)
			for cmd, success_exit_codes in (
				(["takeown", "/a", "/d", yes, "/r", "/f", pdir], [0, 1]),
				(f'del "{pdir}" /f /s /q', [0]),
				(f'rd "{pdir}" /s /q', [0]),
			):
				logger.info("Executing: %s", cmd)
				func = run_script if isinstance(cmd, str) else run_command
				proc = func(cmd, success_exit_codes=None, timeout=60)
				out = proc.get_output_text()
				if proc.exit_code not in success_exit_codes:
					logger.warning("Command %s failed with exit code %s: %s", cmd, res.exit_code, out)
				else:
					logger.info("Command %s successful: %s", cmd, out)

	def createOpsiSetupUser(self, admin: bool = True, delete_existing: bool = False) -> dict[str, Any]:
		# https://bugs.python.org/file46988/issue.py
		if sys.platform != "win32":
			return {}

		password_chars = [random.choice(string.ascii_letters + string.digits) for i in range(9)] + ["/", "?", "9", "a", "Z"]
		random.shuffle(password_chars)

		user_info = {
			"name": OPSI_SETUP_USER_NAME,
			"full_name": "opsi setup user",
			"comment": "auto created by opsi",
			"password": "".join(password_chars),
			"priv": win32netcon.USER_PRIV_USER,
			"flags": win32netcon.UF_NORMAL_ACCOUNT | win32netcon.UF_SCRIPT | win32netcon.UF_DONT_EXPIRE_PASSWD,
		}

		# Test if user exists
		user_sid = None
		try:
			win32net.NetUserGetInfo(None, str(user_info["name"]), 1)
			user_sid = win32security.ConvertSidToStringSid(win32security.LookupAccountName(None, str(user_info["name"]))[0])
			logger.info("User '%s' exists, sid is '%s'", str(user_info["name"]), user_sid)
		except Exception as err:
			logger.info(err)

		self.cleanup_opsi_setup_user(keep_sid=None if delete_existing else user_sid)
		if delete_existing:
			user_sid = None

		# Hide user from login
		try:
			winreg.CreateKeyEx(
				winreg.HKEY_LOCAL_MACHINE,
				r"Software\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts",
				0,
				winreg.KEY_WOW64_64KEY | winreg.KEY_ALL_ACCESS,  # sysnative
			)
		except WindowsError:
			pass
		try:
			winreg.CreateKeyEx(
				winreg.HKEY_LOCAL_MACHINE,
				r"Software\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList",
				0,
				winreg.KEY_WOW64_64KEY | winreg.KEY_ALL_ACCESS,  # sysnative
			)
		except WindowsError:
			pass

		with winreg.OpenKey(
			winreg.HKEY_LOCAL_MACHINE,
			r"Software\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList",
			0,
			winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY,  # sysnative
		) as reg_key:
			winreg.SetValueEx(reg_key, str(user_info["name"]), 0, winreg.REG_DWORD, 0)

		if user_sid:
			logger.info("Updating password of user '%s'", str(user_info["name"]))
			user_info_update = win32net.NetUserGetInfo(None, str(user_info["name"]), 1)
			user_info_update["password"] = user_info["password"]
			win32net.NetUserSetInfo(None, str(user_info["name"]), 1, user_info_update)
		else:
			logger.info("Creating user '%s'", str(user_info["name"]))
			win32net.NetUserAdd(None, 1, user_info)

		user_sid = win32security.ConvertSidToStringSid(win32security.LookupAccountName(None, str(user_info["name"]))[0])
		run_command(["icacls", os.path.dirname(sys.argv[0]), "/grant:r", f"*{user_sid}:(OI)(CI)RX"], success_exit_codes=None)
		run_command(
			["icacls", os.path.dirname(config.get("global", "log_file")), "/grant:r", f"*{user_sid}:(OI)(CI)F"], success_exit_codes=None
		)
		run_command(
			["icacls", os.path.dirname(config.get("global", "tmp_dir")), "/grant:r", f"*{user_sid}:(OI)(CI)F"], success_exit_codes=None
		)

		local_admin_group_sid = win32security.ConvertStringSidToSid("S-1-5-32-544")
		local_admin_group_name = win32security.LookupAccountSid(None, local_admin_group_sid)[0]
		try:
			if admin:
				logger.info("Adding user '%s' to admin group", str(user_info["name"]))
				win32net.NetLocalGroupAddMembers(None, local_admin_group_name, 3, [{"domainandname": str(user_info["name"])}])
			else:
				logger.info("Removing user '%s' from admin group", str(user_info["name"]))
				win32net.NetLocalGroupDelMembers(None, local_admin_group_name, [str(user_info["name"])])
		except pywintypes.error as err:
			# 1377 - ERROR_MEMBER_NOT_IN_ALIAS
			#  The specified account name is not a member of the group.
			# 1378 # ERROR_MEMBER_IN_ALIAS
			#  The specified account name is already a member of the group.
			if err.winerror not in (1377, 1378):
				raise

		user_info_4 = win32net.NetUserGetInfo(None, str(user_info["name"]), 4)
		user_info_4["password"] = user_info["password"]
		return user_info_4


class OpsiclientdNT5(OpsiclientdNT):
	def __init__(self) -> None:
		OpsiclientdNT.__init__(self)

	def shutdownMachine(self, waitSeconds: int = 3) -> None:
		self._isShutdownTriggered = True
		set_registry_value("SOFTWARE\\opsi.org\\winst", "ShutdownRequested", 0, registry_view=32)

		# Running in thread to avoid failure of shutdown (device not ready)
		ShutdownThread().start()

	def rebootMachine(self, waitSeconds: int = 3) -> None:
		self._isRebootTriggered = True
		set_registry_value("SOFTWARE\\opsi.org\\winst", "RebootRequested", 0, registry_view=32)

		# Running in thread to avoid failure of reboot (device not ready)
		RebootThread().start()


class ShutdownThread(threading.Thread):
	def __init__(self) -> None:
		threading.Thread.__init__(self, name="ShutdownThread")

	def run(self) -> None:
		while True:
			try:
				power.shutdown(0)
				logger.notice("Shutdown initiated")
				break
			except Exception as err:
				# Device not ready?
				logger.info("Failed to initiate shutdown: %s", err)
				time.sleep(1)


class RebootThread(threading.Thread):
	def __init__(self) -> None:
		threading.Thread.__init__(self, name="RebootThread")

	def run(self) -> None:
		while True:
			try:
				power.reboot(0)
				logger.notice("Reboot initiated")
				break
			except Exception as err:
				# Device not ready?
				logger.info("Failed to initiate reboot: %s", err)
				time.sleep(1)


class OpsiclientdNT6(OpsiclientdNT):
	def __init__(self) -> None:
		OpsiclientdNT.__init__(self)
