# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.windows

DECRYPTED = 0
ENCRYPTED = 1
PROTECTION_OFF = 0
PROTECTION_ON = 1
HRESULT_LOCKED_VOLUME = 0x80310000


def make_volume(
	drive: str, *, conversion_status: int = ENCRYPTED, protection_status: int = PROTECTION_ON, fail_on: str | None = None
) -> MagicMock:
	volume = MagicMock(DriveLetter=drive, DeviceID=f"id-{drive}")
	volume.GetConversionStatus.return_value = (conversion_status, 100, 0, 0, 0, 0)
	volume.GetProtectionStatus.return_value = (protection_status, 0)
	volume.DisableKeyProtectors.return_value = (0,)
	volume.EnableKeyProtectors.return_value = (0,)
	if fail_on:
		getattr(volume, fail_on).return_value = (HRESULT_LOCKED_VOLUME,)
		if fail_on in ("GetConversionStatus", "GetProtectionStatus"):
			getattr(volume, fail_on).return_value = (0, HRESULT_LOCKED_VOLUME)
	return volume


def test_suspend_disables_key_protectors_for_one_reboot_on_protected_encrypted_volumes() -> None:
	from opsiclientd.windows.bitlocker import change_protection

	protected = make_volume("C:")
	suspended = make_volume("D:", protection_status=PROTECTION_OFF)
	decrypted = make_volume("E:", conversion_status=DECRYPTED)

	failed = change_protection([protected, suspended, decrypted], suspend=True)

	assert failed == []
	protected.DisableKeyProtectors.assert_called_once_with(DisableCount=1)
	suspended.DisableKeyProtectors.assert_not_called()
	decrypted.DisableKeyProtectors.assert_not_called()


def test_resume_enables_key_protectors_only_on_unprotected_encrypted_volumes() -> None:
	from opsiclientd.windows.bitlocker import change_protection

	suspended = make_volume("C:", protection_status=PROTECTION_OFF)
	protected = make_volume("D:")
	decrypted = make_volume("E:", conversion_status=DECRYPTED, protection_status=PROTECTION_OFF)

	failed = change_protection([suspended, protected, decrypted], suspend=False)

	assert failed == []
	suspended.EnableKeyProtectors.assert_called_once_with()
	protected.EnableKeyProtectors.assert_not_called()
	decrypted.EnableKeyProtectors.assert_not_called()


@pytest.mark.parametrize("fail_on", ["GetConversionStatus", "GetProtectionStatus", "EnableKeyProtectors"])
def test_resume_continues_with_remaining_volumes_after_failure(fail_on: str) -> None:
	from opsiclientd.windows.bitlocker import change_protection

	broken = make_volume("C:", protection_status=PROTECTION_OFF, fail_on=fail_on)
	healthy = make_volume("D:", protection_status=PROTECTION_OFF)

	failed = change_protection([broken, healthy], suspend=False)

	assert failed == ["C:"]
	healthy.EnableKeyProtectors.assert_called_once_with()


def test_call_raises_with_hresult_of_failed_method() -> None:
	from opsiclientd.windows.bitlocker import BitLockerError, _call

	volume = make_volume("C:", fail_on="GetProtectionStatus")

	with pytest.raises(BitLockerError, match="GetProtectionStatus failed with HRESULT 0x80310000"):
		_call(volume, "GetProtectionStatus")


def test_failed_volume_without_drive_letter_is_reported_by_device_id() -> None:
	from opsiclientd.windows.bitlocker import change_protection

	volume = make_volume("", protection_status=PROTECTION_OFF, fail_on="EnableKeyProtectors")

	assert change_protection([volume], suspend=False) == ["id-"]
