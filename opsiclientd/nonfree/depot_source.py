# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.

"""
Read access to a depot, either via WebDAV or a (mounted) network share.
"""

from __future__ import annotations

import posixpath
import re
import sys
import tempfile
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from opsi.crypt.secret import SecretAlphabet, generate_secret
from opsi.logging import get_logger, secret_filter
from opsi.system.network import mount_network_share, unmount_network_share

from opsiclientd.nonfree.speed_limiter import SpeedLimiter

if TYPE_CHECKING:
	from collections.abc import Callable
	from threading import Event

	from opsi.opsi.service.client import ServiceClient

logger = get_logger()

DEFAULT_CHUNK_SIZE = 64 * 1024


@dataclass(frozen=True)
class DepotEntry:
	name: str
	type: Literal["file", "dir"]
	size: int = 0


class DepotSource(ABC):
	"""
	Read access to the files of a depot.

	Paths are relative to the depot root and use `/` as separator.
	"""

	def __init__(self) -> None:
		self.speed_limiter = SpeedLimiter()

	def set_bandwidth(self, max_bandwidth: int = 0, dynamic: bool = False) -> None:
		"""
		Limit the download speed, `max_bandwidth` is in bytes per second.
		"""
		self.speed_limiter.set_bandwidth(max_bandwidth=max_bandwidth, dynamic=dynamic)

	@abstractmethod
	def content(self, path: str = "") -> list[DepotEntry]:
		"""
		List the entries of a directory (not recursive).
		"""

	@abstractmethod
	def download(
		self,
		source: str,
		destination: str | Path,
		*,
		start_byte: int | None = None,
		end_byte: int | None = None,
		progress_callback: Callable[[int], None] | None = None,
		continue_event: Event | None = None,
	) -> None:
		"""
		Download a file to the local file `destination`, an existing file is overwritten.

		`start_byte` and `end_byte` select the first and last (inclusive) byte to download.
		`progress_callback` is called with the number of bytes received since the last call.
		The transfer waits while `continue_event` is given and not set.
		"""

	def close(self) -> None:
		"""
		Release all resources.
		"""


class WebDAVDepotSource(DepotSource):
	def __init__(self, service_client: ServiceClient, base_path: str = "") -> None:
		super().__init__()
		self._client = service_client
		self._base_path = "/" + base_path.strip("/")

	def __str__(self) -> str:
		return f"<{self.__class__.__name__}({self._client.base_url}{self._base_path})>"

	def _path(self, path: str) -> str:
		return posixpath.join(self._base_path, path.strip("/")).rstrip("/") or "/"

	def content(self, path: str = "") -> list[DepotEntry]:
		return [
			DepotEntry(name=info.name, type="dir" if info.type == "dir" else "file", size=info.size)
			for info in self._client.webdav_content(self._path(path))
		]

	def download(
		self,
		source: str,
		destination: str | Path,
		*,
		start_byte: int | None = None,
		end_byte: int | None = None,
		progress_callback: Callable[[int], None] | None = None,
		continue_event: Event | None = None,
	) -> None:
		received = 0

		def on_progress(position: int, total: int) -> None:
			nonlocal received
			if progress_callback:
				progress_callback(position - received)
			received = position

		self._client.download_file(
			self._path(source),
			destination,
			start_byte=start_byte,
			end_byte=end_byte,
			chunk_size=DEFAULT_CHUNK_SIZE,
			progress_callback=on_progress,
			continue_event=continue_event,
			throttle=self.speed_limiter.limit,
		)

	def close(self) -> None:
		self._client.disconnect()


class LocalDepotSource(DepotSource):
	"""
	A depot in a local directory, for example a mounted network share.
	"""

	def __init__(self, root: str | Path, on_close: Callable[[], None] | None = None) -> None:
		super().__init__()
		self._root = Path(root)
		self._on_close = on_close

	def __str__(self) -> str:
		return f"<{self.__class__.__name__}({self._root})>"

	def _path(self, path: str) -> Path:
		return self._root / path.strip("/")

	def content(self, path: str = "") -> list[DepotEntry]:
		entries = []
		for entry in self._path(path).iterdir():
			try:
				if entry.is_symlink() and not entry.is_dir():
					continue
				if entry.is_dir():
					entries.append(DepotEntry(name=entry.name, type="dir"))
				elif entry.is_file():
					entries.append(DepotEntry(name=entry.name, type="file", size=entry.stat().st_size))
			except OSError as err:
				logger.error("Failed to get info of '%s': %s", entry, err)
		return entries

	def download(
		self,
		source: str,
		destination: str | Path,
		*,
		start_byte: int | None = None,
		end_byte: int | None = None,
		progress_callback: Callable[[int], None] | None = None,
		continue_event: Event | None = None,
	) -> None:
		source_path = self._path(source)
		start = start_byte or 0
		end = source_path.stat().st_size
		if end_byte is not None:
			end = min(end, end_byte + 1)
		remaining = max(end - start, 0)
		logger.info("Downloading '%s' to '%s' (size: %d)", source_path, destination, remaining)

		chunk_size = DEFAULT_CHUNK_SIZE
		with source_path.open("rb") as src, Path(destination).open("wb") as dst:
			src.seek(start)
			while remaining > 0:
				if continue_event is not None:
					while not continue_event.wait(0.5):
						logger.debug("Download paused")
				data = src.read(min(chunk_size, remaining))
				if not data:
					raise OSError(f"Unexpected end of file '{source_path}', {remaining} bytes missing")
				dst.write(data)
				remaining -= len(data)
				if progress_callback:
					progress_callback(len(data))
				chunk_size = max(1, self.speed_limiter.limit(len(data)))

	def close(self) -> None:
		on_close, self._on_close = self._on_close, None
		if on_close:
			on_close()


def open_cifs_depot_source(
	url: str, username: str, password: str, *, mount: bool = True, mount_point: str | Path | None = None
) -> LocalDepotSource:
	"""
	Open a depot on a smb/cifs share.

	With `mount` the share is mounted to `mount_point` (a temporary directory by default) until the source is closed.
	Without `mount` (Windows) the share is accessed via its UNC path, the caller has to take care of the credentials.
	"""
	match = re.search(r"^(?:smb|cifs)://([^/]+)/([^/]+)(/.*)?$", url, re.IGNORECASE)
	if not match:
		raise ValueError(f"Bad smb/cifs url: '{url}'")
	host, share, path = match.group(1), match.group(2), (match.group(3) or "").strip("/")

	if not mount:
		if sys.platform != "win32":
			raise ValueError("Network shares can only be accessed without mounting on Windows")
		return LocalDepotSource(Path(f"\\\\{host}\\{share}") / path)

	secret_filter.add_secrets(password)
	mount_dir = (
		Path(mount_point)
		if mount_point
		else Path(tempfile.gettempdir()) / f".cifs-mount.{generate_secret(5, alphabet=SecretAlphabet.ASCII_LETTERS)}"
	)
	mount_dir_created = not mount_dir.is_dir()
	mount_dir.mkdir(parents=True, exist_ok=True)

	def remove_mount_dir() -> None:
		if mount_dir_created:
			try:
				mount_dir.rmdir()
			except OSError as err:
				logger.warning("Failed to remove mount point '%s': %s", mount_dir, err)

	logger.info("Mounting '%s' to '%s'", url, mount_dir)
	try:
		mount_network_share(url=url, mount_point=mount_dir, username=username, password=password)
	except Exception:
		remove_mount_dir()
		raise

	def unmount() -> None:
		logger.info("Unmounting '%s'", mount_dir)
		try:
			unmount_network_share(mount_dir)
		finally:
			remove_mount_dir()

	return LocalDepotSource(mount_dir / path, on_close=unmount)
