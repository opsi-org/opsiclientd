# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
opsiclientd.windows.system

Windows desktop handling.

The functions are used by the rpc expressions executed by opsiclientd_rpc (see opsiclientdrpc.py).
"""

import win32con
import win32service


def get_active_desktop_name() -> str:
	desktop = win32service.OpenInputDesktop(0, True, win32con.MAXIMUM_ALLOWED)
	return str(win32service.GetUserObjectInformation(desktop, win32con.UOI_NAME))  # ty: ignore[invalid-argument-type]


def switch_desktop(name: str) -> None:
	desktop = win32service.OpenDesktop(str(name), 0, 0, win32con.MAXIMUM_ALLOWED)
	desktop.SwitchDesktop()
