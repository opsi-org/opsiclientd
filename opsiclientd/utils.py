# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
utils
"""

from __future__ import annotations

import os
import platform
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from opsi.logging import get_logger
from opsi.opsi.service.model.type import Architecture
from opsi.system.network import get_network_info
from opsi.system.session import get_display_sessions

from opsiclientd.Config import Config
from opsiclientd.SystemCheck import RUNNING_ON_WINDOWS

if os.name == "nt":
	import winreg

	import win32api
	import win32file
if TYPE_CHECKING:
	from opsiclientd.OpsiService import ServiceClient

config = Config()


logger = get_logger()


def get_include_exclude_product_ids(
	config_service: ServiceClient, includeProductGroupIds: list[str], excludeProductGroupIds: list[str]
) -> tuple[list[str], list[str]]:
	includeProductIds = []
	excludeProductIds = []

	logger.debug("Given includeProductGroupIds: '%s'", includeProductGroupIds)
	logger.debug("Given excludeProductGroupIds: '%s'", excludeProductGroupIds)

	if includeProductGroupIds:
		includeProductIds = [
			obj.objectId
			for obj in config_service.objectToGroup_getObjects(groupType="ProductGroup", groupId=includeProductGroupIds)  # ty: ignore[missing-attribute]
		]
		logger.debug("Only products ids %s will be regarded", includeProductIds)

	if excludeProductGroupIds:
		excludeProductIds = [
			obj.objectId
			for obj in config_service.objectToGroup_getObjects(groupType="ProductGroup", groupId=excludeProductGroupIds)  # ty: ignore[missing-attribute]
		]
		logger.debug("Product ids %s will be excluded", excludeProductIds)

	return includeProductIds, excludeProductIds


def lo_word(dword: int) -> str:
	return str(dword & 0x0000FFFF)


def hi_word(dword: int) -> str:
	return str(dword >> 16)


def read_fixed_file_info(data: bytes) -> str:
	# https://docs.microsoft.com/en-us/windows/win32/api/verrsrc/ns-verrsrc-vs_fixedfileinfo
	pos = data.find(b"\xbd\x04\xef\xfe")
	if pos < 0:
		raise ValueError("Failed to read VS_FIXEDFILEINFO")
	vms = struct.unpack("<I", data[pos + 8 : pos + 12])[0]
	vls = struct.unpack("<I", data[pos + 12 : pos + 16])[0]
	return ".".join([hi_word(vms), lo_word(vms), hi_word(vls), lo_word(vls)])


def get_version_from_mach_binary(filename: str | Path) -> str:
	from macholib import MachO

	machofile = MachO.MachO(str(filename))
	fpc_offset, fpc_size = 0, 0
	for _load_cmd, _cmd, _data in machofile.headers[0].commands:
		for data in _data:
			if data and hasattr(data, "sectname") and data.sectname:
				sectname = data.sectname.rstrip(b"\0")
				if sectname == b"fpc.resources":
					fpc_offset = data.offset
					fpc_size = data.size

	if fpc_offset > 0:
		with open(filename, "rb") as file:
			file.seek(fpc_offset)
			return read_fixed_file_info(file.read(fpc_size))

	raise ValueError(f"No version information embedded in '{filename}'")


def get_version_from_elf_binary(filename: str | Path) -> str:
	from elftools.elf.elffile import ELFFile

	with open(filename, "rb") as file:
		elffile = ELFFile(file)
		for section in elffile.iter_sections():
			if section.name == "fpc.resources":
				return read_fixed_file_info(section.data())

	raise ValueError(f"No version information embedded in '{filename}'")


def get_version_from_dos_binary(filename: str | Path) -> str:
	import pefile  # ty: ignore[import-not-found]

	try:
		pef = pefile.PE(str(filename))
		pef.close()
		fileinfo = pef.VS_FIXEDFILEINFO
		if isinstance(fileinfo, list):
			fileinfo = fileinfo[0]
		fvms = fileinfo.FileVersionMS
		fvls = fileinfo.FileVersionLS
		return ".".join([hi_word(fvms), lo_word(fvms), hi_word(fvls), lo_word(fvls)])

	except (AttributeError, pefile.PEFormatError):
		pass
	raise ValueError(f"No version information embedded in '{filename}'")


def get_architecture_from_dos_binary(filename: str | Path) -> list[Architecture]:
	"""Returns the architecture from the PE header of a Windows binary, an empty list if unknown."""
	machines = {0x014C: Architecture.X86, 0x8664: Architecture.X64, 0xAA64: Architecture.ARM64}
	with open(filename, "rb") as file:
		header = file.read(64)
		if len(header) < 64 or header[:2] != b"MZ":
			return []
		(pe_offset,) = struct.unpack_from("<I", header, 0x3C)
		file.seek(pe_offset)
		pe_header = file.read(6)
	if len(pe_header) < 6 or pe_header[:4] != b"PE\0\0":
		return []
	(machine,) = struct.unpack_from("<H", pe_header, 4)
	return [machines[machine]] if machine in machines else []


def get_architecture_from_elf_binary(filename: str | Path) -> list[Architecture]:
	"""Returns the architecture from the header of an ELF binary, an empty list if unknown."""
	machines = {3: Architecture.X86, 62: Architecture.X64, 183: Architecture.ARM64}
	with open(filename, "rb") as file:
		header = file.read(20)
	if len(header) < 20 or header[:4] != b"\x7fELF" or header[5] not in (1, 2):
		return []
	(machine,) = struct.unpack_from("<H" if header[5] == 1 else ">H", header, 18)
	return [machines[machine]] if machine in machines else []


def get_architecture_from_mach_binary(filename: str | Path) -> list[Architecture]:
	"""Returns the architectures of a Mach-O binary (several for universal binaries), an empty list if unknown."""
	cpu_types = {0x00000007: Architecture.X86, 0x01000007: Architecture.X64, 0x0100000C: Architecture.ARM64}
	with open(filename, "rb") as file:
		header = file.read(8)
		if len(header) < 8:
			return []
		if header[:4] in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"):
			cpu_type_list = [struct.unpack_from("<I", header, 4)[0]]
		elif header[:4] == b"\xca\xfe\xba\xbe":
			(count,) = struct.unpack_from(">I", header, 4)
			entries = file.read(20 * min(count, 16))
			cpu_type_list = [struct.unpack_from(">I", entries, 20 * idx)[0] for idx in range(len(entries) // 20)]
		else:
			return []
	return [cpu_types[cpu_type] for cpu_type in cpu_type_list if cpu_type in cpu_types]


def log_network_status() -> None:
	status_string = ""
	for interface in get_network_info().interfaces:
		status_string += (
			f"Interface {interface.name}, Address {interface.address}, Family {interface.family}, Netmask {interface.netmask}\n"
		)
	logger.info("Current network Status:\n%s", status_string)


@dataclass
class DiskSpaceUsage:
	capacity: int
	available: int
	used: int
	usage: float


def get_disk_space_usage(path: Path | str) -> DiskSpaceUsage:
	path = str(path)
	if os.name == "nt":
		if len(path) == 1:
			# Assuming a drive letter like "C"
			path = path + ":"

		(sect_per_cluster, bytes_per_sector, free_clusters, total_clusters) = win32file.GetDiskFreeSpace(path)
		capacity = total_clusters * sect_per_cluster * bytes_per_sector
		available = free_clusters * sect_per_cluster * bytes_per_sector
		return DiskSpaceUsage(
			capacity=capacity,
			available=available,
			used=capacity - available,
			usage=(capacity - available) / capacity,
		)

	res = os.statvfs(path)
	return DiskSpaceUsage(
		capacity=res.f_bsize * res.f_blocks,
		available=res.f_bsize * res.f_bavail,
		used=res.f_bsize * (res.f_blocks - res.f_bavail),
		usage=(res.f_blocks - res.f_bavail) / res.f_blocks,
	)


def get_directory_size(path: str | Path) -> int:
	if not isinstance(path, Path):
		path = Path(path)

	if not path.is_dir():
		raise ValueError(f"Path '{path}' is not a directory")

	total_size = 0
	for dirpath, _dirnames, filenames in os.walk(path):
		for filename in filenames:
			try:
				abs_file = os.path.join(dirpath, filename)
				total_size += os.path.getsize(abs_file)
			except (FileNotFoundError, PermissionError):
				# Skip files that can't be accessed
				pass
	return total_size


def truncate_log_data(data: str, max_size: int) -> str:
	"""
	Truncate `data` to not be longer than `max_size` chars, preferably at a line start.
	"""
	data_length = len(data)
	if data_length <= max_size:
		return data

	start = data.find("\n", data_length - max_size)
	if start == -1:
		start = data_length - max_size
	return data[start:].lstrip()


def get_mshotfix_package_name() -> str | None:
	if not RUNNING_ON_WINDOWS:
		return None

	arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
	releaseId = ""
	currentBuild = 0
	subKey = "SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion"
	try:
		currentBuild = int(get_registry_value(subKey, "CurrentBuild"))
	except Exception as reg_err:
		logger.error("Failed to read registry value %s %s: %s", subKey, "CurrentBuild", reg_err)
	try:
		releaseId = get_registry_value(subKey, "ReleaseID")
	except Exception as reg_err:
		logger.error("Failed to read registry value %s %s: %s", subKey, "ReleaseID", reg_err)

	productName = get_registry_value(subKey, "ProductName")
	if currentBuild >= 10000 and currentBuild < 20000:  # win10
		# Setting default to 1507-Build
		if not releaseId:
			releaseId = "1507"
		releasePackageName = f"mshotfix-win10-{releaseId}-{arch}-glb"
	elif currentBuild == 20348:
		releasePackageName = "mshotfix-win2022"
	elif currentBuild == 22000:
		releasePackageName = "mshotfix-win11-21h2"
	elif currentBuild in (22621, 22631):  # 22h2 and 22h2 with enablement package
		releasePackageName = "mshotfix-win11-22h2"
	elif currentBuild in (26100, 26200, 26300):  # 24h2, 25h2 and 26h2
		releasePackageName = "mshotfix-win11-24h2"
		if currentBuild == 26100 and "Windows Server 2025" in productName:
			releasePackageName = "mshotfix-win2025"
	elif currentBuild > 26300:
		logger.warning("Unknown windows build %s. Maybe update opsi-client-agent. Using fallback mshotfix-win11-24h2", currentBuild)
		releasePackageName = "mshotfix-win11-24h2"
	else:
		logger.warning("Unknown windows build %s. Using fallback mshotfix-win10-1507-x64-glb", currentBuild)
		releasePackageName = "mshotfix-win10-1507-x64-glb"

	if arch == "arm64" and "win11" in releasePackageName:
		releasePackageName += "-arm64"  # arm64 specific package for win11
	return releasePackageName


# TODO: move to opsi or opsi-script
def get_registry_value(sub_key: str, value_name: str, root=None, registry_view: Literal[32, 64] | None = None) -> str:
	if not RUNNING_ON_WINDOWS:
		raise RuntimeError("Can only access registry on Windows")
	if registry_view not in (None, 32, 64):
		raise ValueError("registry_view must be 32, 64 or None")

	root = root or winreg.HKEY_LOCAL_MACHINE
	registry_view = registry_view or (32 if platform.architecture()[0] == "32bit" else 64)

	flags = winreg.KEY_READ
	flags |= winreg.KEY_WOW64_32KEY if registry_view == 32 else winreg.KEY_WOW64_64KEY

	with winreg.OpenKeyEx(root, sub_key, 0, flags) as hkey:
		return winreg.QueryValueEx(hkey, value_name)[0]


def get_program_files_dir() -> str:
	return get_registry_value("Software\\Microsoft\\Windows\\CurrentVersion", "ProgramFilesDir", registry_view=64)


def get_user_session_ids(username: str) -> list[int]:
	"""
	Get the ids of all display sessions of a user.
	"""
	if not username:
		return []

	# A domain prefix is ignored
	username = username.split("\\")[-1].lower()
	return [
		int(session.id)
		for session in get_display_sessions(one_session_per_user=False, only_usable=False)
		if session.user and session.user.lower() == username
	]


def get_available_drive_letter(start: str = "c", end: str = "z") -> str:
	"""
	Get the first unused windows drive letter between `start` and `end` (inclusive).
	"""
	if not RUNNING_ON_WINDOWS:
		raise RuntimeError("Drive letters are only available on Windows")

	drive_letters_in_use = {drive[0].lower() for drive in win32api.GetLogicalDriveStrings().split("\0") if drive}
	for char_code in range(ord(start.lower()), ord(end.lower()) + 1):
		drive_letter = chr(char_code)
		if drive_letter not in drive_letters_in_use:
			logger.info("Available drive letter '%s' found", drive_letter)
			return drive_letter

	raise RuntimeError(f"No available drive letter between '{start}' and '{end}' found")


# TODO: move to opsi or opsi-script
def set_registry_value(sub_key: str, value_name: str, value: str | int, root=None, registry_view: Literal[32, 64] | None = None) -> None:
	if not RUNNING_ON_WINDOWS:
		raise RuntimeError("Can only access registry on Windows")
	if registry_view not in (None, 32, 64):
		raise ValueError("registry_view must be 32, 64 or None")

	root = root or winreg.HKEY_LOCAL_MACHINE
	registry_view = registry_view or (32 if platform.architecture()[0] == "32bit" else 64)

	flags = winreg.KEY_WRITE
	flags |= winreg.KEY_WOW64_32KEY if registry_view == 32 else winreg.KEY_WOW64_64KEY

	with winreg.CreateKeyEx(root, sub_key, 0, flags) as hkey:
		if isinstance(value, int):
			winreg.SetValueEx(
				hkey,
				value_name,
				0,
				winreg.REG_QWORD if value > 0xFFFFFFFF else winreg.REG_DWORD,
				value,
			)
		else:
			winreg.SetValueEx(hkey, value_name, 0, winreg.REG_SZ, value)
