# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

import os
import random
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from opsiclientd.nonfree import depot_source
from opsiclientd.nonfree.depot_source import DepotEntry, LocalDepotSource, WebDAVDepotSource, open_cifs_depot_source


@pytest.fixture
def depot(tmp_path: Path) -> Path:
	root = tmp_path / "depot"
	(root / "product" / "sub dir").mkdir(parents=True)
	(root / "product" / "file.bin").write_bytes(random.randbytes(100_000))
	(root / "product" / "sub dir" / "other.txt").write_text("other")
	return root


def test_local_content(depot: Path) -> None:
	source = LocalDepotSource(depot)
	if os.name != "nt":
		(depot / "product" / "link.bin").symlink_to(depot / "product" / "file.bin")
		(depot / "product" / "dir_link").symlink_to(depot / "product" / "sub dir")

	assert source.content() == [DepotEntry(name="product", type="dir")]
	entries = sorted(source.content("/product/"), key=lambda entry: entry.name)
	expected = [DepotEntry(name="file.bin", type="file", size=100_000), DepotEntry(name="sub dir", type="dir")]
	if os.name != "nt":
		# Links to files are not listed
		expected.insert(0, DepotEntry(name="dir_link", type="dir"))
	assert entries == expected
	with pytest.raises(FileNotFoundError):
		source.content("missing")


@pytest.mark.parametrize(
	("start_byte", "end_byte"),
	[(None, None), (0, None), (30_000, None), (None, 29_999), (10, 20), (99_999, None), (50_000, 200_000)],
)
def test_local_download(depot: Path, tmp_path: Path, start_byte: int | None, end_byte: int | None) -> None:
	source = LocalDepotSource(depot)
	destination = tmp_path / "downloaded"
	destination.write_bytes(b"existing")
	progress: list[int] = []

	source.download("product/file.bin", destination, start_byte=start_byte, end_byte=end_byte, progress_callback=progress.append)

	data = (depot / "product" / "file.bin").read_bytes()
	expected = data[(start_byte or 0) : None if end_byte is None else end_byte + 1]
	assert destination.read_bytes() == expected
	assert sum(progress) == len(expected)


def test_local_download_uses_speed_limiter(depot: Path, tmp_path: Path) -> None:
	source = LocalDepotSource(depot)
	source.speed_limiter.limit = MagicMock(return_value=10_000)  # type: ignore[method-assign]
	source.download("product/file.bin", tmp_path / "downloaded")
	# 64 KiB first, then the chunk size returned by the limiter
	assert [call.args[0] for call in source.speed_limiter.limit.call_args_list] == [65536, 10_000, 10_000, 10_000, 4_464]


def test_local_download_waits_for_continue_event(depot: Path, tmp_path: Path) -> None:
	source = LocalDepotSource(depot)
	continue_event = threading.Event()
	destination = tmp_path / "downloaded"
	thread = threading.Thread(target=source.download, args=("product/file.bin", destination), kwargs={"continue_event": continue_event})
	thread.start()
	time.sleep(1)
	assert thread.is_alive()
	assert destination.read_bytes() == b""
	continue_event.set()
	thread.join(10)
	assert not thread.is_alive()
	assert destination.read_bytes() == (depot / "product" / "file.bin").read_bytes()


def test_local_close() -> None:
	on_close = MagicMock()
	source = LocalDepotSource("/", on_close=on_close)
	source.close()
	source.close()
	on_close.assert_called_once_with()


def test_set_bandwidth() -> None:
	source = LocalDepotSource("/")
	source.set_bandwidth(max_bandwidth=1234, dynamic=True)
	assert source.speed_limiter._max_bandwidth == 1234
	assert source.speed_limiter._dynamic is True


def test_webdav_content() -> None:
	client = MagicMock()
	client.webdav_content.return_value = [
		SimpleNamespace(name="product", type="dir", size=0),
		SimpleNamespace(name="file.bin", type="file", size=12),
	]
	source = WebDAVDepotSource(client, "/opsi_depot/")

	assert source.content("/some/path/") == [DepotEntry(name="product", type="dir"), DepotEntry(name="file.bin", type="file", size=12)]
	client.webdav_content.assert_called_with("/opsi_depot/some/path")
	source.content()
	client.webdav_content.assert_called_with("/opsi_depot")
	assert WebDAVDepotSource(client).content("x") and client.webdav_content.call_args.args == ("/x",)


def test_webdav_download() -> None:
	client = MagicMock()
	event = threading.Event()
	progress: list[int] = []

	def download_file(path: str, destination: str, **kwargs: Any) -> None:
		assert kwargs["throttle"] == source.speed_limiter.limit
		for position in (10, 30, 100):
			kwargs["progress_callback"](position, 100)

	client.download_file.side_effect = download_file
	source = WebDAVDepotSource(client, "/opsi_depot")
	source.download(
		"product/file.bin", "/tmp/destination", start_byte=5, end_byte=50, progress_callback=progress.append, continue_event=event
	)

	assert progress == [10, 20, 70]
	args, kwargs = client.download_file.call_args
	assert args == ("/opsi_depot/product/file.bin", "/tmp/destination")
	assert (kwargs["start_byte"], kwargs["end_byte"], kwargs["continue_event"]) == (5, 50, event)
	source.close()
	client.disconnect.assert_called_once_with()


def test_cifs_mount(tmp_path: Path) -> None:
	mount_point = tmp_path / "mnt"
	with patch.object(depot_source, "mount_network_share") as mount, patch.object(depot_source, "unmount_network_share") as unmount:
		source = open_cifs_depot_source("smb://server/share/sub/dir", "user", "password", mount_point=mount_point)
		mount.assert_called_once_with(url="smb://server/share/sub/dir", mount_point=mount_point, username="user", password="password")
		assert mount_point.is_dir()
		assert source._root == mount_point / "sub" / "dir"

		source.close()
		source.close()
		unmount.assert_called_once_with(mount_point)
	assert not mount_point.exists()


def test_cifs_mount_keeps_existing_mount_point(tmp_path: Path) -> None:
	with patch.object(depot_source, "mount_network_share"), patch.object(depot_source, "unmount_network_share"):
		open_cifs_depot_source("cifs://server/share", "user", "password", mount_point=tmp_path).close()
	assert tmp_path.is_dir()


def test_cifs_mount_failure_removes_mount_point(tmp_path: Path) -> None:
	mount_point = tmp_path / "mnt"
	with (
		patch.object(depot_source, "mount_network_share", side_effect=RuntimeError("mount failed")),
		pytest.raises(RuntimeError, match="mount failed"),
	):
		open_cifs_depot_source("smb://server/share", "user", "password", mount_point=mount_point)
	assert not mount_point.exists()


def test_cifs_temporary_mount_point() -> None:
	with patch.object(depot_source, "mount_network_share") as mount, patch.object(depot_source, "unmount_network_share"):
		source = open_cifs_depot_source("smb://server/share", "user", "password")
		mount_point = mount.call_args.kwargs["mount_point"]
		assert mount_point.name.startswith(".cifs-mount.")
		assert mount_point.is_dir()
		source.close()
	assert not mount_point.exists()


@pytest.mark.parametrize("url", ["https://server/share", "smb://server", "smb://server/"])
def test_cifs_bad_url(url: str) -> None:
	with pytest.raises(ValueError, match="Bad smb/cifs url"):
		open_cifs_depot_source(url, "user", "password")


@pytest.mark.skipif(os.name == "nt", reason="UNC paths are only available on Windows")
def test_cifs_without_mount_not_windows() -> None:
	with pytest.raises(ValueError, match="only be accessed without mounting on Windows"):
		open_cifs_depot_source("smb://server/share", "user", "password", mount=False)
