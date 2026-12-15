# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from opsi.opsi.service.model.type import Architecture

from opsiclientd import utils


@pytest.fixture
def mocked_winreg(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
	hkey = object()
	open_key = MagicMock()
	open_key.return_value.__enter__.return_value = hkey
	winreg = SimpleNamespace(
		HKEY_LOCAL_MACHINE=1,
		KEY_READ=2,
		KEY_WOW64_32KEY=4,
		KEY_WOW64_64KEY=8,
		OpenKeyEx=open_key,
		QueryValueEx=MagicMock(return_value=("value", 1)),
	)
	monkeypatch.setattr(utils, "RUNNING_ON_WINDOWS", True)
	monkeypatch.setattr(utils, "winreg", winreg, raising=False)
	return winreg


@pytest.mark.parametrize(("registry_view", "view_flag"), [(32, 4), (64, 8)])
def test_get_registry_value_explicit_view(mocked_winreg: SimpleNamespace, registry_view: int, view_flag: int) -> None:
	assert utils.get_registry_value("sub-key", "name", registry_view=registry_view) == "value"  # ty: ignore[invalid-argument-type]
	mocked_winreg.OpenKeyEx.assert_called_once_with(1, "sub-key", 0, 2 | view_flag)


@pytest.mark.parametrize(("architecture", "view_flag"), [("32bit", 4), ("64bit", 8)])
def test_get_registry_value_native_view(
	monkeypatch: pytest.MonkeyPatch, mocked_winreg: SimpleNamespace, architecture: str, view_flag: int
) -> None:
	monkeypatch.setattr(utils.platform, "architecture", lambda: (architecture, ""))

	assert utils.get_registry_value("sub-key", "name") == "value"
	mocked_winreg.OpenKeyEx.assert_called_once_with(1, "sub-key", 0, 2 | view_flag)


def test_get_registry_value_invalid_view(mocked_winreg: SimpleNamespace) -> None:
	with pytest.raises(ValueError, match="registry_view must be 32, 64 or None"):
		utils.get_registry_value("sub-key", "name", registry_view=16)  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(
	("data", "max_size", "expected"),
	[
		("line1\nline2\nline3", 100, "line1\nline2\nline3"),
		("line1\nline2\nline3", 17, "line1\nline2\nline3"),
		# Truncated at the next line start
		("line1\nline2\nline3", 12, "line2\nline3"),
		("line1\nline2\nline3", 5, "line3"),
		# No line break in the remaining part
		("abcdefghij", 4, "ghij"),
		("", 4, ""),
	],
)
def test_truncate_log_data(data: str, max_size: int, expected: str) -> None:
	assert utils.truncate_log_data(data, max_size) == expected


def test_get_user_session_ids(monkeypatch: pytest.MonkeyPatch) -> None:
	sessions = [
		SimpleNamespace(id="1", user="Admin"),
		SimpleNamespace(id="2", user="opsisetupadmin"),
		SimpleNamespace(id="3", user=None),
		SimpleNamespace(id="4", user="OpsiSetupAdmin"),
	]
	monkeypatch.setattr(utils, "get_display_sessions", lambda **kwargs: sessions)
	assert utils.get_user_session_ids("opsisetupadmin") == [2, 4]
	assert utils.get_user_session_ids("DOMAIN\\opsisetupadmin") == [2, 4]
	assert utils.get_user_session_ids("") == []


def test_get_available_drive_letter(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(utils, "RUNNING_ON_WINDOWS", True)
	monkeypatch.setattr(utils, "win32api", SimpleNamespace(GetLogicalDriveStrings=lambda: "C:\\\0D:\\\0F:\\\0"), raising=False)
	assert utils.get_available_drive_letter() == "e"
	assert utils.get_available_drive_letter(start="F") == "g"
	with pytest.raises(RuntimeError):
		utils.get_available_drive_letter(start="c", end="d")


def test_get_available_drive_letter_not_windows(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(utils, "RUNNING_ON_WINDOWS", False)
	with pytest.raises(RuntimeError):
		utils.get_available_drive_letter()


@pytest.mark.parametrize(
	"machine, expected", [(0x014C, [Architecture.X86]), (0x8664, [Architecture.X64]), (0xAA64, [Architecture.ARM64]), (0x1234, [])]
)
def test_get_architecture_from_dos_binary(tmp_path: Path, machine: int, expected: list[Architecture]) -> None:
	header = bytearray(64)
	header[:2] = b"MZ"
	header[0x3C:0x40] = (64).to_bytes(4, "little")
	binary = tmp_path / "opsi-script.exe"
	binary.write_bytes(bytes(header) + b"PE\0\0" + machine.to_bytes(2, "little"))
	assert utils.get_architecture_from_dos_binary(binary) == expected


def test_get_architecture_from_dos_binary_no_pe(tmp_path: Path) -> None:
	binary = tmp_path / "opsi-script"
	binary.write_bytes(b"\x7fELF" + bytes(100))
	assert utils.get_architecture_from_dos_binary(binary) == []


@pytest.mark.parametrize("data, expected", [(1, [Architecture.X86]), (2, [Architecture.X86]), (3, [])])
def test_get_architecture_from_elf_binary_endianness_and_machine(tmp_path: Path, data: int, expected: list[Architecture]) -> None:
	# EI_DATA 1 = little endian: x86, 2 = big endian: machine 0x0003 is read as 3 (x86) as well
	header = bytearray(b"\x7fELF" + bytes(16))
	header[5] = data
	header[18:20] = (3).to_bytes(2, "little" if data == 1 else "big")
	binary = tmp_path / "opsi-script"
	binary.write_bytes(bytes(header))
	assert utils.get_architecture_from_elf_binary(binary) == expected


@pytest.mark.parametrize("machine, expected", [(62, [Architecture.X64]), (183, [Architecture.ARM64]), (40, [])])
def test_get_architecture_from_elf_binary(tmp_path: Path, machine: int, expected: list[Architecture]) -> None:
	header = bytearray(b"\x7fELF" + bytes(16))
	header[5] = 1
	header[18:20] = machine.to_bytes(2, "little")
	binary = tmp_path / "opsi-script"
	binary.write_bytes(bytes(header))
	assert utils.get_architecture_from_elf_binary(binary) == expected


def test_get_architecture_from_elf_binary_no_elf(tmp_path: Path) -> None:
	binary = tmp_path / "opsi-script.exe"
	binary.write_bytes(b"MZ" + bytes(100))
	assert utils.get_architecture_from_elf_binary(binary) == []


@pytest.mark.parametrize(
	"cpu_type, expected", [(0x01000007, [Architecture.X64]), (0x0100000C, [Architecture.ARM64]), (7, [Architecture.X86]), (18, [])]
)
def test_get_architecture_from_mach_binary(tmp_path: Path, cpu_type: int, expected: list[Architecture]) -> None:
	binary = tmp_path / "opsi-script"
	binary.write_bytes(b"\xcf\xfa\xed\xfe" + cpu_type.to_bytes(4, "little") + bytes(24))
	assert utils.get_architecture_from_mach_binary(binary) == expected


def test_get_architecture_from_mach_binary_universal(tmp_path: Path) -> None:
	entries = b"".join(cpu_type.to_bytes(4, "big") + bytes(16) for cpu_type in (0x01000007, 0x0100000C))
	binary = tmp_path / "opsi-script"
	binary.write_bytes(b"\xca\xfe\xba\xbe" + (2).to_bytes(4, "big") + entries)
	assert utils.get_architecture_from_mach_binary(binary) == [Architecture.X64, Architecture.ARM64]


def test_get_architecture_from_mach_binary_no_mach(tmp_path: Path) -> None:
	binary = tmp_path / "opsi-script"
	binary.write_bytes(b"\x7fELF" + bytes(100))
	assert utils.get_architecture_from_mach_binary(binary) == []
