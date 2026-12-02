# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
test_authentication
"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any

import pytest
from opsi.exception import BackendAuthenticationError

from opsiclientd.webserver.application import authentication
from opsiclientd.webserver.application.authentication import PAMAuthentication

pytestmark = pytest.mark.posix


class FakePam:
	service: str | None = None

	def __init__(self) -> None:
		self.reason = ""
		self.code = 0

	def authenticate(self, username: str, password: str, service: str) -> bool:
		FakePam.service = service
		if username == "admin" and password == "secret":
			return True
		self.reason = "Authentication failure"
		self.code = 7
		return False


@pytest.fixture
def fake_pam(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setitem(sys.modules, "pam", SimpleNamespace(pam=FakePam))


def test_pam_authenticate(fake_pam: None) -> None:
	module = PAMAuthentication("my-service")
	module.authenticate("admin", "secret")
	assert FakePam.service == "my-service"
	with pytest.raises(BackendAuthenticationError, match="PAM authentication failed for user 'admin': Authentication failure"):
		module.authenticate("admin", "wrong")


@pytest.mark.parametrize(
	("distro_id", "pam_service"),
	[("sles", "sshd"), ("opensuse-leap", "sshd"), ("rocky", "system-auth"), ("rhel", "system-auth"), ("ubuntu", "common-auth")],
)
def test_pam_service_detection(monkeypatch: pytest.MonkeyPatch, distro_id: str, pam_service: str) -> None:
	monkeypatch.setattr("os.path.exists", lambda path: False)
	monkeypatch.setattr("distro.id", lambda: distro_id)
	assert PAMAuthentication()._pam_service == pam_service


def test_pam_service_opsi_auth(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr("os.path.exists", lambda path: path == "/etc/pam.d/opsi-auth")
	assert PAMAuthentication()._pam_service == "opsi-auth"


def test_pam_groups_and_admin(monkeypatch: pytest.MonkeyPatch) -> None:
	group_names = {10: "Users", 20: "OpsiAdmin"}

	def getgrgid(gid: int) -> Any:
		if gid not in group_names:
			raise KeyError(gid)
		return SimpleNamespace(gr_name=group_names[gid])

	monkeypatch.setattr("pwd.getpwnam", lambda username: SimpleNamespace(pw_gid=10))
	monkeypatch.setattr("os.getgrouplist", lambda username, gid: [10, 20, 30] if username == "admin" else [10])
	monkeypatch.setattr("grp.getgrgid", getgrgid)

	module = PAMAuthentication("service")
	assert module.get_groupnames("admin") == {"users", "opsiadmin"}
	assert module.user_is_admin("admin")
	assert not module.user_is_admin("user")


def test_get_authentication_module(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(authentication, "is_linux", lambda: True)
	monkeypatch.setattr(PAMAuthentication, "_detect_pam_service", staticmethod(lambda: "service"))
	module = authentication.get_authentication_module()
	assert isinstance(module, PAMAuthentication)

	monkeypatch.setattr(authentication, "is_linux", lambda: False)
	monkeypatch.setattr(authentication, "is_windows", lambda: False)
	assert authentication.get_authentication_module() is None
