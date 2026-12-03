# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

import random
from pathlib import Path
from unittest.mock import patch

import pytest
from opsi.opsi.package import create_package_content_file

from opsiclientd.nonfree.depot_source import LocalDepotSource
from opsiclientd.nonfree.DepotSync import DepotToLocalDirectorySynchronizer, SynchronizationCancelled


@pytest.fixture
def depot(tmp_path: Path) -> Path:
	root = tmp_path / "depot"
	product = root / "product"
	(product / "sub").mkdir(parents=True)
	(product / "small.txt").write_text("small")
	(product / "sub" / "big.bin").write_bytes(random.randbytes(100_000))
	create_package_content_file(product)
	return root


def sync(depot: Path, cache: Path) -> LocalDepotSource:
	source = LocalDepotSource(depot)
	DepotToLocalDirectorySynchronizer(sourceDepot=source, destinationDirectory=str(cache), productIds=["product"]).synchronize()
	return source


def assert_synced(depot: Path, cache: Path) -> None:
	for relative_path in ("small.txt", "sub/big.bin", "product.files"):
		assert (cache / "product" / relative_path).read_bytes() == (depot / "product" / relative_path).read_bytes()


def test_sync_product(depot: Path, tmp_path: Path) -> None:
	cache = tmp_path / "cache"
	(cache / "product").mkdir(parents=True)
	(cache / "product" / "obsolete.txt").write_text("obsolete")

	sync(depot, cache)

	assert_synced(depot, cache)
	assert not (cache / "product" / "obsolete.txt").exists()


def test_sync_up_to_date_product_is_not_downloaded_again(depot: Path, tmp_path: Path) -> None:
	cache = tmp_path / "cache"
	sync(depot, cache)

	with patch.object(LocalDepotSource, "download", autospec=True, side_effect=LocalDepotSource.download) as download:
		sync(depot, cache)
	# Only the package content file
	assert [call.args[1] for call in download.call_args_list] == ["product/product.files"]
	assert_synced(depot, cache)


def test_sync_completes_partial_file(depot: Path, tmp_path: Path) -> None:
	cache = tmp_path / "cache"
	sync(depot, cache)
	big_file = cache / "product" / "sub" / "big.bin"
	big_file.write_bytes(big_file.read_bytes()[:30_000])

	with patch.object(LocalDepotSource, "download", autospec=True, side_effect=LocalDepotSource.download) as download:
		sync(depot, cache)

	assert_synced(depot, cache)
	partial_calls = [call for call in download.call_args_list if call.kwargs.get("start_byte") == 30_000]
	assert len(partial_calls) == 1
	assert partial_calls[0].args[1] == "product/sub/big.bin"
	assert not list(cache.rglob("*.opsi_sync_*"))


def test_sync_replaces_wrong_start_of_partial_file(depot: Path, tmp_path: Path) -> None:
	cache = tmp_path / "cache"
	sync(depot, cache)
	big_file = cache / "product" / "sub" / "big.bin"
	big_file.write_bytes(b"x" * 30_000)

	with patch.object(LocalDepotSource, "download", autospec=True, side_effect=LocalDepotSource.download) as download:
		sync(depot, cache)

	assert_synced(depot, cache)
	# End part first, then the start part after the checksum of the composed file did not match
	assert [
		(call.kwargs.get("start_byte"), call.kwargs.get("end_byte")) for call in download.call_args_list if call.args[1].endswith("big.bin")
	] == [
		(30_000, None),
		(None, 29_999),
	]
	assert not list(cache.rglob("*.opsi_sync_*"))


def test_sync_detects_checksum_mismatch(depot: Path, tmp_path: Path) -> None:
	(depot / "product" / "small.txt").write_text("changed")
	with pytest.raises(RuntimeError, match="MD5sum mismatch"):
		sync(depot, tmp_path / "cache")


def test_sync_all_products_of_depot(depot: Path, tmp_path: Path) -> None:
	cache = tmp_path / "cache"
	source = LocalDepotSource(depot)
	DepotToLocalDirectorySynchronizer(sourceDepot=source, destinationDirectory=str(cache)).synchronize()
	assert_synced(depot, cache)


def test_sync_can_be_cancelled_while_downloading_and_resumes_later(depot: Path, tmp_path: Path) -> None:
	cache = tmp_path / "cache"
	big_file = cache / "product" / "sub" / "big.bin"

	def should_cancel() -> bool:
		# The first callback of the download of the file
		return big_file.exists()

	synchronizer = DepotToLocalDirectorySynchronizer(
		sourceDepot=LocalDepotSource(depot), destinationDirectory=str(cache), productIds=["product"], should_cancel=should_cancel
	)
	with pytest.raises(SynchronizationCancelled):
		synchronizer.synchronize()

	partial_size = big_file.stat().st_size
	assert 0 < partial_size < 100_000
	with patch.object(LocalDepotSource, "download", autospec=True, side_effect=LocalDepotSource.download) as download:
		sync(depot, cache)
	assert_synced(depot, cache)
	assert [call.args[1] for call in download.call_args_list if call.kwargs.get("start_byte") == partial_size] == ["product/sub/big.bin"]


def test_sync_cancelled_while_completing_partial_file_keeps_the_file(depot: Path, tmp_path: Path) -> None:
	cache = tmp_path / "cache"
	sync(depot, cache)
	big_file = cache / "product" / "sub" / "big.bin"
	big_file.write_bytes(big_file.read_bytes()[:30_000])
	end_part = big_file.with_name("big.bin.opsi_sync_endpart")

	def should_cancel() -> bool:
		return end_part.exists()

	synchronizer = DepotToLocalDirectorySynchronizer(
		sourceDepot=LocalDepotSource(depot), destinationDirectory=str(cache), productIds=["product"], should_cancel=should_cancel
	)
	with pytest.raises(SynchronizationCancelled):
		synchronizer.synchronize()

	# The file is not downloaded from the start
	assert big_file.stat().st_size == 30_000
