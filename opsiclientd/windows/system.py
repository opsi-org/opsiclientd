# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
opsiclientd.windows.system

Windows desktop and window handling.

This module is available as `System` for the rpc expressions executed by opsiclientd_rpc.
"""

import win32con
import win32gui
import win32process
import win32service
from opsi.logging import get_logger

logger = get_logger()


def get_active_desktop_name() -> str:
	desktop = win32service.OpenInputDesktop(0, True, win32con.MAXIMUM_ALLOWED)
	return str(win32service.GetUserObjectInformation(desktop, win32con.UOI_NAME))  # ty: ignore[invalid-argument-type]


def switch_desktop(name: str) -> None:
	desktop = win32service.OpenDesktop(str(name), 0, 0, win32con.MAXIMUM_ALLOWED)
	desktop.SwitchDesktop()


def get_process_window_handles(process_id: int) -> list[int]:
	process_id = int(process_id)
	logger.info("Getting window handles of process with id %s", process_id)
	window_handles: list[int] = []

	def callback(window_handle: int, handles: list[int]) -> bool:
		if win32process.GetWindowThreadProcessId(window_handle)[1] == process_id:
			logger.debug("Found window %s of process with id %s", window_handle, process_id)
			handles.append(window_handle)
		return True

	win32gui.EnumWindows(callback, window_handles)
	return window_handles


def close_process_windows(process_id: int) -> None:
	logger.info("Closing windows of process with id %s", process_id)
	for window_handle in get_process_window_handles(process_id):
		logger.debug("Sending WM_CLOSE message to window %s", window_handle)
		win32gui.SendMessage(window_handle, win32con.WM_CLOSE, 0, 0)
