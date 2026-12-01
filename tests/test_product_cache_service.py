# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
test_control_pipe
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import pytest
from opsi.logging import LOG_INFO, use_logging_config
from opsi.opsi.package import create_package_content_file
from opsi.opsi.service.model.object import (
	Config,
	ConfigState,
	Host,
	LocalbootProduct,
	OpsiDepotserver,
	Product,
	ProductOnClient,
	ProductOnDepot,
)

from opsiclientd.Config import Config as OpsiclientdConfig
from opsiclientd.nonfree.CacheService import CacheService, ProductCacheService
from opsiclientd.State import State
from opsiclientd.utils import DiskSpaceUsage, get_directory_size


def test_product_cache_completed_false_if_product_failed() -> None:
	cache_service = CacheService(opsiclientd=None)  # ty: ignore[invalid-argument-type]
	cache_service.initializeProductCacheService = MagicMock()
	cache_service._productCacheService = MagicMock()
	cache_service._productCacheService.getState.return_value = {"products": {"prod1": {"completed": 1234567890, "failure": "Cache failed"}}}

	service_client = MagicMock()
	service_client.service_is_opsiclientd.return_value = False
	service_client.productOnDepot_getObjects.return_value = [
		ProductOnDepot(
			depotId="depot1.opsi.test",
			productType="LocalbootProduct",
			productId="prod1",
			productVersion="1.0",
			packageVersion="1",
		)
	]

	with patch("opsiclientd.nonfree.CacheService.config.get", side_effect=lambda section, key=None, default=None: "depot1.opsi.test"):
		assert cache_service.productCacheCompleted(service_client, ["prod1"]) is False


def test_cache_product(tmp_path: Path) -> None:
	client_id = "client1.opsi.test"
	depot_id = "depot1.opsi.test"
	products: list[Product] = [
		LocalbootProduct(id="opsi-script", productVersion="1.0", packageVersion="1"),
		LocalbootProduct(id="prod1", productVersion="1.0", packageVersion="1"),
		LocalbootProduct(id="prod2", productVersion="1.0", packageVersion="1"),
		LocalbootProduct(id="prod3", productVersion="1.0", packageVersion="1"),
	]
	state_file = tmp_path / "state.json"
	product_ids_setup = []

	config = OpsiclientdConfig()
	config.set("global", "host_id", client_id)
	config.set("depot_server", "master_depot_id", depot_id)
	config.set("global", "state_file", str(state_file))

	state = State()
	state.start()

	storage_dir = tmp_path / "storage"
	temp_dir = storage_dir / "tmp"
	product_cache_dir = storage_dir / "depot"
	product_cache_target_size = 1_000_000_000
	product_cache_max_size = 1_000_000_000
	available_disk_space = 1_000_000_000
	min_free_disk_space = 100_000_000
	product_data_size = 100_000_000
	product_size = product_data_size

	server_path = tmp_path / "server"
	depot_path = server_path / "depot"
	depot_path.mkdir(parents=True)
	for product in products:
		product_path = depot_path / product.id
		product_path.mkdir(parents=True)
		for num in range(10):
			sub_dir = product_path
			if num % 2 == 0:
				sub_dir = product_path / "sub1"
			sub_dir.mkdir(exist_ok=True)
			data_file = sub_dir / f"{num}.bin"
			data_file.write_bytes(str(num).encode("ascii") * int(product_data_size / 10))
		package_content_file = create_package_content_file(product_path)
		product_size = product_data_size + package_content_file.stat().st_size
		assert get_directory_size(product_path) == product_size

	def mock_get_disk_space_usage(path: Path | str) -> DiskSpaceUsage:
		capacity = 100_000_000_000
		available = available_disk_space - get_directory_size(product_cache_dir)
		return DiskSpaceUsage(
			capacity=capacity,
			available=available,
			used=capacity - available,
			usage=(capacity - available) / capacity,
		)

	class MockService:
		updated_pocs: ClassVar[list[ProductOnClient]] = []

		# Mock the ServiceClient class
		def productOnClient_updateObjects(self, productOnClients: list[ProductOnClient]) -> None:
			self.updated_pocs.extend(productOnClients)

		def host_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[Host]:
			return [OpsiDepotserver(id=depot_id, depotRemoteUrl=f"file://{depot_path}")]

		def product_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[Product]:
			return products

		def productOnDepot_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ProductOnDepot]:
			return [
				ProductOnDepot(
					depotId=depot_id,
					productType=p.getType(),
					productId=p.id,
					productVersion=p.productVersion,
					packageVersion=p.packageVersion,
				)
				for p in products
			]

		def productOnClient_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ProductOnClient]:
			return [
				ProductOnClient(
					clientId=client_id,
					productType=p.getType(),
					productId=p.id,
					productVersion=p.productVersion,
					packageVersion=p.packageVersion,
					installationStatus="not_installed",
					actionRequest="setup",
				)
				for p in products
				if p.id in product_ids_setup
			]

		def config_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[Config]:
			return []

		def configState_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ConfigState]:
			return []

		def configState_getClientToDepotserver(
			self,
			depotIds: list[str] | None = None,
			clientIds: list[str] | None = None,
			masterOnly: bool = False,
			productIds: list[str] | None = None,
		) -> list[dict[str, str]]:
			return [
				{
					"clientId": client_id,
					"depotId": depot_id,
				}
			]

		def user_getCredentials(self, username: str | None = None, hostId: str | None = None) -> dict[str, str]:
			return {"password": "secret", "rsaPrivateKey": ""}

		def connected(self) -> bool:
			return True

	def _updateConfig(self: ProductCacheService) -> None:
		self._storage_dir = storage_dir
		self._temp_dir = temp_dir
		self._product_cache_dir = product_cache_dir
		self._product_cache_target_size = product_cache_target_size
		self._product_cache_max_size = product_cache_max_size
		self._min_free_disk_space = min_free_disk_space

	service_client = MockService()

	with (
		use_logging_config(stderr_level=LOG_INFO),
		patch("opsiclientd.nonfree.CacheService.get_disk_space_usage", mock_get_disk_space_usage),
		patch("opsiclientd.nonfree.CacheService.ProductCacheService._updateConfig", _updateConfig),
		patch("opsiclientd.nonfree.CacheService.ProductCacheService.service_client", service_client),
	):
		product_cache_service = ProductCacheService(opsiclientd=None)  # ty: ignore[invalid-argument-type]

		# Test opsi-script only
		service_client.updated_pocs.clear()
		product_ids_setup = [products[0].id]
		available_disk_space = product_cache_service._min_free_disk_space

		product_cache_service._cacheProducts()
		# Nothing to do
		assert len(product_cache_service.last_errors) == 0
		assert len(service_client.updated_pocs) == 0

		# Test with insufficient disk space
		service_client.updated_pocs.clear()
		product_ids_setup = [products[0].id, products[1].id]
		available_disk_space = product_cache_service._min_free_disk_space

		product_cache_service._cacheProducts()
		err_msg = (
			"Failed to free enough product cache space:\n"
			f"Needed products: {[products[0].id, products[1].id]}\n"
			f"Needed space: {(product_size / 1_000_000):0.2f} MB\n"
			"Deleteable products: []\n"
			"Deleteable space: 0.00 MB\n"
			"Current product cache size: 0.00 MB\n"
			f"Max product cache size: {(product_cache_max_size / 1_000_000):0.0f} MB ({products[0].id})"
		)
		assert len(product_cache_service.last_errors) == 1
		assert str(product_cache_service.last_errors[0]) == err_msg

		assert len(service_client.updated_pocs) == 2
		assert service_client.updated_pocs[0].productId == products[0].id
		assert service_client.updated_pocs[0].actionProgress == "caching"
		assert service_client.updated_pocs[1].productId == products[0].id
		expected_action_progress = f"Cache failure: {err_msg}"
		if len(expected_action_progress) > 250:
			expected_action_progress = f"{expected_action_progress[:249]}\u2026"
		assert service_client.updated_pocs[1].actionProgress == expected_action_progress

		# Test with enough disk space
		service_client.updated_pocs.clear()
		product_ids_setup = [products[0].id, products[1].id]
		available_disk_space = product_cache_service._min_free_disk_space + (product_size * 2)

		product_cache_service._cacheProducts()
		assert len(product_cache_service.last_errors) == 0

		assert len(service_client.updated_pocs) == 4
		assert service_client.updated_pocs[0].productId == products[0].id
		assert service_client.updated_pocs[0].actionProgress == "caching"
		assert service_client.updated_pocs[1].productId == products[0].id
		assert service_client.updated_pocs[1].actionProgress == "cached"
		assert service_client.updated_pocs[2].productId == products[1].id
		assert service_client.updated_pocs[2].actionProgress == "caching"
		assert service_client.updated_pocs[3].productId == products[1].id
		assert service_client.updated_pocs[3].actionProgress == "cached"

		for prod in product_ids_setup:
			depot_path_prod = depot_path / prod
			assert depot_path_prod.exists()
			prod_cache = product_cache_dir / prod
			assert prod_cache.exists()
			for dirpath, _dirnames, filenames in os.walk(depot_path_prod):
				for file in filenames:
					depot_file = Path(dirpath) / file
					cache_file = prod_cache / depot_file.relative_to(depot_path_prod)
					assert cache_file.read_bytes() == depot_file.read_bytes()

		# Now cache other products.
		# Product cache size is only sufficient for two products.
		# The product cached before must be removed from the cache.
		service_client.updated_pocs.clear()
		product_ids_setup = [products[2].id]  # opsi-script must be added automatically
		available_disk_space = product_cache_service._min_free_disk_space + (product_size * 2)

		product_cache_service._cacheProducts()
		assert len(product_cache_service.last_errors) == 0
		product_ids_in_cache = sorted(d.name for d in product_cache_dir.iterdir())
		assert product_ids_in_cache == sorted([products[0].id, products[2].id])

		# Test with enough disk space for three products
		# The product cached before must be kept in the cache.
		service_client.updated_pocs.clear()
		product_ids_setup = [products[1].id]
		available_disk_space = product_cache_service._min_free_disk_space + (product_size * 3)

		product_cache_service._cacheProducts()
		assert len(product_cache_service.last_errors) == 0
		product_ids_in_cache = sorted(d.name for d in product_cache_dir.iterdir())
		assert product_ids_in_cache == sorted([products[0].id, products[1].id, products[2].id])

		# Test with enough disk space for all products
		service_client.updated_pocs.clear()
		product_ids_setup = [p.id for p in products]
		available_disk_space = product_cache_service._min_free_disk_space + (product_size * len(products))

		product_cache_service._cacheProducts()
		assert len(product_cache_service.last_errors) == 0
		product_ids_in_cache = sorted(d.name for d in product_cache_dir.iterdir())
		assert product_ids_in_cache == sorted(product_ids_setup)

		# Test similar product cache dir
		service_client.updated_pocs.clear()
		product_ids_setup = [products[0].id, products[1].id]
		available_disk_space = product_cache_service._min_free_disk_space + (product_size * 10)  # Enough space for 10 products
		prod1_cache_dir = product_cache_dir / products[1].id
		similar_cache_dir = product_cache_dir / f"{products[1].id}--rfc156094"
		prod1_cache_dir.rename(similar_cache_dir)
		product_ids_in_cache = sorted(d.name for d in product_cache_dir.iterdir())
		assert similar_cache_dir.name in product_ids_in_cache

		renamed_called_with = ("", "")

		def mock_rename_product_cache_dir(product_id: str, new_product_id: str) -> None:
			nonlocal renamed_called_with
			renamed_called_with = (product_id, new_product_id)
			return ProductCacheService._rename_product_cache_dir(product_cache_service, product_id, new_product_id)

		with patch.object(product_cache_service, "_rename_product_cache_dir", mock_rename_product_cache_dir):
			product_cache_service._cacheProducts()
			assert len(product_cache_service.last_errors) == 0
			product_ids_in_cache = sorted(d.name for d in product_cache_dir.iterdir())
			# Must be renamed and reused
			assert renamed_called_with == (f"{products[1].id}--rfc156094", products[1].id)
			assert similar_cache_dir.name not in product_ids_in_cache

		# Test product_cache_target_size
		# The unneeded products cached before must be removed from the cache.
		service_client.updated_pocs.clear()
		product_ids_setup = [products[1].id]
		available_disk_space = product_cache_service._min_free_disk_space + (product_size * 10)  # Enough space for 10 products
		product_cache_target_size = product_size * 2
		product_cache_max_size = product_size * 10

		product_cache_service._cacheProducts()
		assert len(product_cache_service.last_errors) == 0

		product_cache_service.trimProductCache(needed_products=[products[0].id, products[1].id])
		product_ids_in_cache = sorted(d.name for d in product_cache_dir.iterdir())
		assert product_ids_in_cache == sorted([products[0].id, products[1].id])

		# Test product_cache_target_size overflow up to product_cache_max_size
		# The products needed for the current run must be cached even if the target size is exceeded.
		service_client.updated_pocs.clear()
		product_ids_setup = [p.id for p in products]
		available_disk_space = product_cache_service._min_free_disk_space + (product_size * 10)  # Enough space for 10 products
		product_cache_target_size = product_size * 2
		product_cache_max_size = product_size * len(products)

		product_cache_service._cacheProducts()
		assert len(product_cache_service.last_errors) == 0

		product_cache_service.trimProductCache(needed_products=product_ids_setup)
		product_ids_in_cache = sorted(d.name for d in product_cache_dir.iterdir())
		assert product_ids_in_cache == sorted(product_ids_setup)

		# Test product_cache_max_size with insufficient disk space
		# All products are needed and cannot be removed to stay below the max size.
		product_cache_service.clear_cache()
		service_client.updated_pocs.clear()
		product_ids_setup = [p.id for p in products]
		available_disk_space = product_cache_service._min_free_disk_space + (product_size * 10)  # Enough space for 10 products
		product_cache_target_size = product_size * 2
		product_cache_max_size = product_size * 2

		product_cache_service._cacheProducts()
		assert len(product_cache_service.last_errors) == 1
		err_msg = (
			"Failed to free enough product cache space:\n"
			f"Needed products: {product_ids_setup}\n"
			f"Needed space: {(product_size / 1_000_000):0.2f} MB\n"
			"Deleteable products: []\n"
			"Deleteable space: 0.00 MB\n"
			f"Current product cache size: {(product_size * 2 / 1_000_000):0.2f} MB\n"
			f"Max product cache size: {(product_cache_max_size / 1_000_000):0.0f} MB (prod2)"
		)
		assert str(product_cache_service.last_errors[0]) == err_msg

		# Test clear product cache
		product_cache_service.clear_cache()
		assert len(list(product_cache_dir.iterdir())) == 0
		assert product_cache_service._cache_dir_sizes == {}


def test_product_cache_service_keeps_running_and_retries_after_error(tmp_path: Path) -> None:
	def _updateConfig(self: ProductCacheService) -> None:
		self._storage_dir = tmp_path / "storage"
		self._temp_dir = self._storage_dir / "tmp"
		self._product_cache_dir = self._storage_dir / "depot"
		self._product_cache_target_size = 1_000_000
		self._product_cache_max_size = 1_000_000
		self._min_free_disk_space = 0

	init_calls = 0

	def mock_init_from_service(service_client: Any) -> None:
		nonlocal init_calls
		init_calls += 1
		if init_calls == 1:
			raise RuntimeError("Cannot sync config: [WinError 10051] Network is unreachable")

	with (
		patch("opsiclientd.nonfree.CacheService.ProductCacheService._updateConfig", _updateConfig),
		patch("opsiclientd.nonfree.CacheService.ProductCacheService.service_client", MagicMock()),
		patch("opsiclientd.nonfree.CacheService.init_from_service", mock_init_from_service),
		patch("opsiclientd.nonfree.CacheService.PRODUCT_CACHING_RETRY_INTERVAL", 0.01),
	):
		product_cache_service = ProductCacheService(opsiclientd=None)  # ty: ignore[invalid-argument-type]

		def mock_start_caching() -> None:
			product_cache_service._cache_products_requested = False
			product_cache_service.stop()

		with patch.object(product_cache_service, "start_caching_or_get_waiting_time", side_effect=mock_start_caching) as start_mock:
			product_cache_service._cache_products_requested = True
			product_cache_service.start()
			product_cache_service.join(timeout=10)

		assert not product_cache_service.is_alive()
		assert init_calls == 2
		start_mock.assert_called_once()


@pytest.mark.windows
def test_pause_resume_product_caching_on_metered_net_connection() -> None:
	cache_service = ProductCacheService(opsiclientd=MagicMock())

	with patch.object(cache_service, "pause_caching") as pause_mock, patch.object(cache_service, "resume_caching") as resume_mock:
		# Test Case 1: Metered connection
		pause_mock.reset_mock()
		resume_mock.reset_mock()
		cache_service._on_network_status_change(connected=True, metered=True)
		pause_mock.assert_called_once()
		resume_mock.assert_not_called()

		# Test Case 2: Unmetered connection
		pause_mock.reset_mock()
		resume_mock.reset_mock()
		cache_service._on_network_status_change(connected=True, metered=False)
		resume_mock.assert_called_once()
		pause_mock.assert_not_called()

		# Test Case 3: Disconnected
		pause_mock.reset_mock()
		resume_mock.reset_mock()
		cache_service._on_network_status_change(connected=False, metered=False)
		pause_mock.assert_called_once()
		resume_mock.assert_not_called()


def test_cache_products_skips_products_missing_on_depot(tmp_path: Path) -> None:
	client_id = "client1.opsi.test"
	depot_id = "depot1.opsi.test"
	missing_product_ids = ["missing1", "missing2", "missing3"]

	config = OpsiclientdConfig()
	config.set("global", "host_id", client_id)
	config.set("depot_server", "master_depot_id", depot_id)
	config.set("global", "state_file", str(tmp_path / "state.json"))
	State().start()

	def _updateConfig(self: ProductCacheService) -> None:
		self._storage_dir = tmp_path / "storage"
		self._temp_dir = self._storage_dir / "tmp"
		self._product_cache_dir = self._storage_dir / "depot"
		self._product_cache_target_size = 1_000_000
		self._product_cache_max_size = 1_000_000
		self._min_free_disk_space = 0

	service_client = MagicMock()
	service_client.productOnClient_getObjects.return_value = [
		ProductOnClient(clientId=client_id, productType="LocalbootProduct", productId=product_id, actionRequest="setup")
		for product_id in [*missing_product_ids, "prod1"]
	]
	service_client.productOnDepot_getObjects.return_value = [
		ProductOnDepot(depotId=depot_id, productType="LocalbootProduct", productId=product_id, productVersion="1.0", packageVersion="1")
		for product_id in ("prod1", "opsi-script")
	]

	with (
		patch("opsiclientd.nonfree.CacheService.ProductCacheService._updateConfig", _updateConfig),
		patch("opsiclientd.nonfree.CacheService.ProductCacheService.service_client", service_client),
		patch("opsiclientd.nonfree.CacheService.ProductCacheService._cacheProduct") as cache_product_mock,
	):
		product_cache_service = ProductCacheService(opsiclientd=None)  # ty: ignore[invalid-argument-type]
		product_cache_service._cacheProducts()

	# The missing products are reported as failed, the other products are cached
	assert [call.args[0] for call in cache_product_mock.call_args_list] == ["prod1", "opsi-script"]
	assert product_cache_service.last_errors == []
	failed_product_ids = [
		poc.productId
		for call in service_client.productOnClient_updateObjects.call_args_list
		for poc in call.args[0]
		if poc.actionResult == "failed"
	]
	assert failed_product_ids == missing_product_ids
