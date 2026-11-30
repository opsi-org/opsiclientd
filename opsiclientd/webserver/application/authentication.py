# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
webserver.application.authentication

Authentication of users by the operating system.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod

from opsi.exception import BackendAuthenticationError
from opsi.logging import get_logger
from opsi.system.info import is_linux, is_windows

__all__ = ("AuthenticationModule", "NTAuthentication", "PAMAuthentication", "get_authentication_module")

logger = get_logger()

# Group used to identify members with administrative rights
OPSI_ADMIN_GROUP = "opsiadmin"
# SID of the local group "Administrators"
WINDOWS_ADMIN_GROUP_SID = "S-1-5-32-544"


class AuthenticationModule(ABC):
	@abstractmethod
	def authenticate(self, username: str, password: str) -> None:
		"""
		Authenticate a user.

		:raises BackendAuthenticationError: If authentication fails.
		"""

	@abstractmethod
	def get_groupnames(self, username: str) -> set[str]:
		"""
		Get the (lower case) names of the groups the user is a member of.
		"""

	def get_admin_groupname(self) -> str:
		return OPSI_ADMIN_GROUP

	def user_is_admin(self, username: str) -> bool:
		return self.get_admin_groupname() in self.get_groupnames(username)


class PAMAuthentication(AuthenticationModule):
	"""
	Authentication by PAM (Pluggable Authentication Modules).
	The uid running this code needs access to /etc/shadow if the os uses traditional unix authentication mechanisms.
	"""

	def __init__(self, pam_service: str | None = None) -> None:
		self._pam_service = pam_service or self._detect_pam_service()

	@staticmethod
	def _detect_pam_service() -> str:
		if os.path.exists("/etc/pam.d/opsi-auth"):
			# Prefering our own - if present.
			return "opsi-auth"

		import distro

		distro_id = distro.id()
		if distro_id == "sles" or distro_id.startswith(("opensuse", "suse")):
			return "sshd"
		if distro_id in ("centos", "rhel", "rocky", "almalinux"):
			return "system-auth"
		return "common-auth"

	def authenticate(self, username: str, password: str) -> None:
		import pam

		logger.trace("Attempting PAM authentication as user %s (service=%s)...", username, self._pam_service)
		try:
			auth = pam.pam()
			if not auth.authenticate(username, password, service=self._pam_service):
				logger.trace("PAM authentication failed: %s (code %s)", auth.reason, auth.code)
				raise RuntimeError(auth.reason)

			logger.trace("PAM authentication successful.")
		except Exception as err:
			raise BackendAuthenticationError(f"PAM authentication failed for user '{username}': {err}") from err

	def get_groupnames(self, username: str) -> set[str]:
		import grp
		import pwd

		logger.debug("Getting groups of user %s", username)
		primary_gid = pwd.getpwnam(username).pw_gid
		groups = set()
		for gid in os.getgrouplist(username, primary_gid):
			try:
				groups.add(grp.getgrgid(gid).gr_name)
			except KeyError as err:
				logger.warning(err)
		logger.debug("User %s is member of groups: %s", username, groups)
		return {group.lower() for group in groups}


class NTAuthentication(AuthenticationModule):
	"""
	Authentication by Windows login on the current machine.
	"""

	def __init__(self, admin_group_sid: str = WINDOWS_ADMIN_GROUP_SID) -> None:
		import win32security

		self._admin_groupname = OPSI_ADMIN_GROUP
		try:
			self._admin_groupname = win32security.LookupAccountSid(None, win32security.ConvertStringSidToSid(admin_group_sid))[0]
		except Exception as err:
			logger.error("Failed to lookup group with sid '%s': %s", admin_group_sid, err)

	def get_admin_groupname(self) -> str:
		return self._admin_groupname.lower()

	def authenticate(self, username: str, password: str) -> None:
		import win32security

		try:
			win32security.LogonUser(
				username,
				"None",
				password,
				win32security.LOGON32_LOGON_NETWORK,
				win32security.LOGON32_PROVIDER_DEFAULT,
			)
		except Exception as err:
			raise BackendAuthenticationError(f"Win32security authentication failed for user '{username}': {err}") from err

	def get_groupnames(self, username: str) -> set[str]:
		import win32net
		import win32security

		groupnames = set()
		group_resume = 0
		while True:
			(groups, _total, group_resume) = win32net.NetLocalGroupEnum(None, 0, group_resume)
			for groupname in (group["name"] for group in groups):
				user_resume = 0
				while True:
					(users, _total, user_resume) = win32net.NetLocalGroupGetMembers(None, groupname, 0, user_resume)
					for sid in (user["sid"] for user in users):
						(group_username, _domain, _type) = win32security.LookupAccountSid(None, sid)
						if group_username.lower() == username.lower():
							groupnames.add(groupname)
							logger.debug("User %s is member of group %s", username, groupname)
					if user_resume == 0:
						break
			if group_resume == 0:
				break

		return {groupname.lower() for groupname in groupnames}


def get_authentication_module() -> AuthenticationModule | None:
	"""
	Get the authentication module for the current platform, None if authentication by the os is not supported.
	"""
	if is_linux():
		return PAMAuthentication()
	if is_windows():
		return NTAuthentication()
	return None
