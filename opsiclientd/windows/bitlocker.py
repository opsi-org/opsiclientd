# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Suspending and resuming BitLocker protection via the BitLocker WMI provider.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from opsi.logging import get_logger

logger = get_logger()

WMI_NAMESPACE = r"root\CIMV2\Security\MicrosoftVolumeEncryption"

# Values of the ConversionStatus and ProtectionStatus out parameters of Win32_EncryptableVolume
CONVERSION_STATUS_FULLY_DECRYPTED = 0
PROTECTION_STATUS_OFF = 0
PROTECTION_STATUS_ON = 1


class BitLockerError(RuntimeError):
	pass


def _call(volume: Any, method: str, **kwargs: Any) -> tuple[Any, ...]:
	"""
	Call a method of Win32_EncryptableVolume.

	The WMI methods report errors as HRESULT in the last element of the result (ReturnValue) instead of raising.
	"""
	result = tuple(getattr(volume, method)(**kwargs))
	return_value = result[-1]
	if return_value != 0:
		raise BitLockerError(f"{method} failed with HRESULT 0x{return_value & 0xFFFFFFFF:08X}")
	return result


def change_protection(volumes: Iterable[Any], *, suspend: bool) -> list[str]:
	"""
	Suspend or resume the protection of encrypted volumes.

	Every volume is handled on its own, so that a failure does not prevent the remaining volumes from being changed.
	Only protected volumes are suspended and only unprotected volumes are resumed.
	Suspended volumes are resumed on the next reboot at the latest.

	Parameters
	----------
	volumes : Iterable[Any]
		The Win32_EncryptableVolume objects.

	suspend : bool
		Suspend the protection for one reboot if True, resume the protection if False.

	Returns
	-------
	list[str] : The names of the volumes that could not be changed.
	"""
	failed = []
	for volume in volumes:
		name = volume.DriveLetter or volume.DeviceID
		try:
			if _call(volume, "GetConversionStatus", PrecisionFactor=0)[0] == CONVERSION_STATUS_FULLY_DECRYPTED:
				logger.debug("Volume %s is not encrypted", name)
				continue
			if _call(volume, "GetProtectionStatus")[0] != (PROTECTION_STATUS_ON if suspend else PROTECTION_STATUS_OFF):
				logger.debug("Volume %s is already %s", name, "suspended or unprotected" if suspend else "protected")
				continue
			if suspend:
				_call(volume, "DisableKeyProtectors", DisableCount=1)
				logger.notice("Suspended bitlocker protection of volume %s for one reboot", name)
			else:
				_call(volume, "EnableKeyProtectors")
				logger.notice("Resumed bitlocker protection of volume %s", name)
		except Exception as err:
			logger.error("Failed to %s bitlocker protection of volume %s: %s", "suspend" if suspend else "resume", name, err)
			failed.append(name)
	return failed


def _change_protection_on_system(*, suspend: bool) -> None:
	import pythoncom

	pythoncom.CoInitialize()
	try:
		import wmi  # ty: ignore[import-not-found]

		volumes = wmi.WMI(namespace=WMI_NAMESPACE).Win32_EncryptableVolume()
		failed = change_protection(volumes, suspend=suspend)
		# COM objects must be released before CoUninitialize
		del volumes
	finally:
		pythoncom.CoUninitialize()
	if failed:
		raise BitLockerError(f"Failed to {'suspend' if suspend else 'resume'} bitlocker protection of volumes: {', '.join(failed)}")


def suspend_bitlocker() -> None:
	"""Suspend the BitLocker protection of all protected volumes for one reboot."""
	_change_protection_on_system(suspend=True)


def resume_bitlocker() -> None:
	"""Resume the BitLocker protection of all suspended volumes."""
	_change_protection_on_system(suspend=False)
